"""Test the scheduler with an in-process fake agent."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from jobs.run_daily import run_daily
from pharmapilot_agent import store


class DailyTests(unittest.TestCase):
    def test_skips_identical_content_and_retries_failed_run(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            inbox = root / "inbox"
            inbox.mkdir()
            (inbox / "a.csv").write_bytes(b"prefix")
            (inbox / "b.xlsx").write_bytes(b"second")
            (inbox / "~$ignored.xlsx").write_bytes(b"ignored")
            (inbox / "EXPECTED.json").write_bytes(b"ignored")
            app = root / "app.db"
            factory = root / "factory.db"
            calls = []

            def agent(**args):
                calls.append(args)
                if len(calls) == 1:
                    raise RuntimeError("temporary failure")
                with closing(store.connect(app)) as conn:
                    return {"run_id": store.start_run(conn, args["goal"], args["source"], args["file_id"])}

            first = run_daily(inbox, app, factory, agent)
            self.assertEqual(first[0], {"file": "a.csv", "error": "temporary failure"})
            self.assertEqual(first[1]["file"], "b.xlsx")
            self.assertEqual(calls[1]["source"], "daily")
            self.assertIn("b.xlsx", calls[1]["goal"])
            (inbox / "c.csv").write_bytes(b"second")
            second = run_daily(inbox, app, factory, agent)
            self.assertEqual(second[1:], [
                {"file": "b.xlsx", "skipped": "already processed"},
                {"file": "c.csv", "skipped": "already processed"},
            ])
            self.assertEqual(calls[0]["file_id"], calls[2]["file_id"])
            self.assertEqual(len(calls), 3)

    def test_no_run_id_stays_retryable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "lab.csv").write_bytes(b"data")
            app = root / "app.db"
            report = run_daily(root, app, root / "factory.db", lambda **args: {})
            self.assertIn("run_id", report[0]["error"])
            with closing(store.connect(app)) as conn:
                self.assertFalse(store.is_file_processed(conn, 1))
