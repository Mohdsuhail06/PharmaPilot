"""Verify evaluator precedence using an isolated synthetic factory DB."""

import csv
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pharmapilot_agent.evaluate import evaluate_lab_file


class EvaluateTests(unittest.TestCase):
    def test_all_statuses_precedence_and_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db_path = root / "factory.db"
            with closing(sqlite3.connect(db_path)) as db:
                db.executescript("""
                    CREATE TABLE products(product_id, name);
                    CREATE TABLE production_batches(batch_no, product_id);
                    CREATE TABLE stability_studies(study_id, batch_no);
                    CREATE TABLE specifications(product_id, test_name, limit_min, limit_max);
                    CREATE TABLE stability_results(study_id, test_name, timepoint_month, result_value);
                    CREATE TABLE hplc_runs(hplc_run_id, test_name, sst_rsd_pct, sst_plates,
                                           sst_asymmetry, sst_pass);
                    INSERT INTO products VALUES (1, 'Demo');
                    INSERT INTO production_batches VALUES ('B1', 1);
                    INSERT INTO stability_studies VALUES (1, 'B1');
                    INSERT INTO specifications VALUES (1, 'assay', 94, 105), (1, 'water', NULL, 4);
                    INSERT INTO stability_results VALUES (1, 'assay', 0, 100), (1, 'water', 0, 1);
                    INSERT INTO hplc_runs VALUES (1, 'assay', 1, 2000, 1, 1), (2, 'assay', 3, 2000, 1, 0);
                """)
            path = root / "results.csv"
            cases = [
                (1, 3, "assay", 95, 1), (1, 3, "assay", "", 1), (1, 3, "assay", 95, 1),
                (99, 3, "assay", 95, 1), (1, 4, "mystery", 90, 1),
                (1, 4, "hardness", 90, None), (1, 6, "assay", 88, 2),
                (1, 9, "assay", 93, None), (1, 10, "assay", 93, 99),
                (1, 12, "assay", 93, 1), (1, 0, "assay", 95, 1),
                (1, 12, "water", 3, None),
            ]
            with path.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["study", "month", "date", "test", "value", "unit", "run_id"])
                for study, month, test, value, run in cases:
                    writer.writerow([study, month, "2026-11-25", test, value, "%", run])
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
                result = evaluate_lab_file(db, str(path))

            rows = result["findings"]
            self.assertEqual([row["status"] for row in rows], [
                "oot", "missing_value", "duplicate", "unknown_study", "unknown_test",
                "unknown_test", "sst_failed", "sst_unknown", "sst_unknown", "oos", "pass", "pass",
            ])
            self.assertEqual(rows[0]["baseline"], 100)
            self.assertEqual(rows[0]["batch_no"], "B1")
            self.assertIsNone(rows[10]["baseline"])
            self.assertEqual(rows[8]["detail"], "run not found")
            self.assertEqual(result["rows_read"], len(cases))
            self.assertEqual(result["summary"]["sst_unknown"], 2)
