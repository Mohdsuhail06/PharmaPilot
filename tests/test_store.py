"""Verify the approval lifecycle against isolated app databases."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pharmapilot_agent import store


class StoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.conn = store.connect(self.root / "app.db")
        self.addCleanup(self.conn.close)
        self.run_id = store.start_run(self.conn, "Check inventory", "ui")
        self.payload = {
            "material_id": 1, "material_name": "Demo", "quantity": 0.5,
            "unit": "kg", "supplier_id": None, "supplier_name": None, "reason": "Shortage",
        }

    def propose(self, payload=None):
        return store.propose_action(self.conn, self.run_id, "purchase_order", "Demo",
                                    self.payload if payload is None else payload, "Short", ["fixture"])

    def approve(self, action):
        return store.decide_action(self.conn, action, "approve", "reviewer", "procurement")

    def test_run_trace_and_payload_validation(self):
        store.log_step(self.conn, self.run_id, "tool", "stock", {"id": 1}, {"short": True}, 2)
        store.finish_run(self.conn, self.run_id, "done", "Short", {"input_tokens": 2}, 0.02)
        for payload in ({**self.payload, "quantity": True}, {**self.payload, "quantity": float("inf")},
                        {**self.payload, "extra": 1}, {}):
            with self.assertRaises(ValueError):
                self.propose(payload)
        self.propose()
        trace = store.get_run(self.conn, self.run_id)
        self.assertEqual(trace["usage"], {"input_tokens": 2})
        self.assertEqual(trace["steps"][0]["output"], {"short": True})
        self.assertEqual(trace["actions"][0]["evidence"], ["fixture"])
        self.assertEqual(store.list_runs(self.conn)[0]["id"], self.run_id)

    def test_role_gate_and_exactly_once_claim_across_connections(self):
        action = self.propose()
        self.assertTrue(store.execute_action(self.conn, action)["already_handled"])
        with self.assertRaises(PermissionError):
            store.decide_action(self.conn, action, "approve", "other", "qc_supervisor")
        self.approve(action)
        self.assertEqual(store.execute_action(self.conn, action)["status"], "executed")
        with closing(store.connect(self.root / "app.db")) as second:
            self.assertTrue(store.execute_action(second, action)["already_handled"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)

    def test_rejection_never_executes(self):
        action = self.propose()
        store.decide_action(self.conn, action, "reject", "admin-user", "admin", "Demo")
        with self.assertRaises(ValueError):
            self.approve(action)
        self.assertTrue(store.execute_action(self.conn, action)["already_handled"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)

    def test_email_queue_failure_preserves_order(self):
        action = self.propose()
        self.approve(action)
        self.conn.execute("DROP TABLE outbox")
        result = store.execute_action(self.conn, action)
        self.assertEqual(result["status"], "executed")
        self.assertEqual(result["execution_result"]["record"], "ok")
        self.assertTrue(result["execution_result"]["email"].startswith("failed:"))
        self.assertEqual(self.conn.execute("SELECT status FROM purchase_orders").fetchone()[0], "ISSUED")

    def test_custom_executor_failure_is_recorded(self):
        action = self.propose()
        self.approve(action)

        def fail(conn, row):
            raise RuntimeError("executor failure")

        result = store.execute_action(self.conn, action, {"purchase_order": fail})
        self.assertEqual(result["status"], "failed")
        self.assertIn("executor failure", result["execution_result"]["error"])
        self.assertTrue(store.execute_action(self.conn, action)["already_handled"])

    def test_file_hash_registers_same_content_once(self):
        one, two = self.root / "one.csv", self.root / "two.csv"
        one.write_text("content", encoding="utf-8")
        two.write_bytes(one.read_bytes())
        first = store.register_file(self.conn, one)
        second = store.register_file(self.conn, two)
        self.assertTrue(first["is_new"])
        self.assertFalse(second["is_new"])
        self.assertEqual(first["file_id"], second["file_id"])
        self.assertEqual(store.file_path_for(self.conn, first["file_id"]), str(one.resolve()))
        store.mark_file_processed(self.conn, first["file_id"], self.run_id)
        self.assertTrue(store.is_file_processed(self.conn, second["file_id"]))

    def test_default_alert_and_review_executors(self):
        actions = [
            ("qa_alert", "qa_manager",
             {"study_id": 1, "test_name": "assay", "finding": "OOT", "value": None,
              "limit": "demo", "email_to": "qc@pharmapilot.local", "subject": "QC", "body": "Review"}),
            ("hplc_retest", "qc_supervisor",
             {"hplc_run_id": None, "study_id": 1, "test_name": "assay", "reason": "Missing run"}),
            ("data_correction", "qc_supervisor", {"file": "lab.csv", "row": 7, "issue": "Missing value"}),
            ("formulation_review", "rnd_lead",
             {"product_id": 1, "material_id": 1, "proposed_pct": 2.5,
              "evidence_status": "none", "summary": "Review"}),
        ]
        for kind, role, payload in actions:
            with self.subTest(kind=kind):
                action = store.propose_action(self.conn, self.run_id, kind, "Review", payload, "Demo", [])
                store.decide_action(self.conn, action, "approve", "reviewer", role)
                result = store.execute_action(self.conn, action)
                self.assertEqual(result["status"], "executed")
                outbox = self.conn.execute("SELECT to_addr,status FROM outbox WHERE action_id=?",
                                           (action,)).fetchone()
                recipient = "qc@pharmapilot.local" if kind == "qa_alert" else f"{role}@pharmapilot.local"
                self.assertEqual(tuple(outbox), (recipient, "queued"))
                self.assertIn("queued", result["execution_result"].values())