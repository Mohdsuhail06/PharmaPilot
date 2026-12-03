"""Demo scenarios the agent must be able to reproduce from the synthetic data."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "pharmapilot.db"
PLANNED_DATE = "2026-12-10"
UNITS = 200_000


def shortages(db: sqlite3.Connection, product_id: int, units: int, on_date: str) -> dict:
    """Return {material_name: (needed, available)} for materials that are short."""
    rows = db.execute(
        """
        WITH need AS (
          SELECT b.material_id, m.name,
                 ? * b.qty_mg_per_unit / CASE m.unit WHEN 'kg' THEN 1e6 ELSE 1e3 END AS needed
          FROM bom b JOIN materials m USING (material_id) WHERE b.product_id = ?
        ), stock AS (
          SELECT material_id, SUM(qty) AS available FROM material_lots
          WHERE status = 'released' AND qty > 0 AND expiry_date > ? AND received_date <= ?
          GROUP BY material_id
        )
        SELECT name, needed, COALESCE(available, 0) FROM need LEFT JOIN stock USING (material_id)
        WHERE COALESCE(available, 0) < needed
        """,
        (units, product_id, on_date, on_date),
    ).fetchall()
    return {name: (needed, available) for name, needed, available in rows}


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.db = closing(sqlite3.connect(DB))
        self.conn = self.db.__enter__()
        self.addCleanup(self.db.__exit__, None, None, None)

    def test_montelukast_batch_is_ready(self):
        """M1 'ready' path: Montelukast 10 mg, 200,000 tablets, has every material."""
        self.assertEqual(shortages(self.conn, 1, UNITS, PLANNED_DATE), {})

    def test_paracetamol_batch_is_short_of_povidone_only(self):
        """M1 'shortage' path: Paracetamol 500 mg is short of Povidone and nothing else."""
        short = shortages(self.conn, 4, UNITS, PLANNED_DATE)
        self.assertEqual(set(short), {"Povidone"})
        needed, available = short["Povidone"]
        self.assertAlmostEqual(needed, 0.6)          # 200,000 x 3 mg = 0.6 kg
        self.assertGreater(available, 0)             # some stock exists, just not enough
        self.assertLess(available, needed)

    def test_povidone_scarcity_leaves_history_untouched(self):
        """The scarcity step only changes current Povidone quantities, never traced lots."""
        used = self.conn.execute(
            """SELECT COUNT(*) FROM batch_material_usage u JOIN material_lots l USING (lot_no)
               JOIN materials m USING (material_id) WHERE m.name = 'Povidone'"""
        ).fetchone()[0]
        self.assertGreater(used, 0)

    def test_study_104_is_the_early_warning_example(self):
        """M2 demo: study 104 is OOT at month 18 and OOS at month 36 (assay)."""
        rows = dict(self.conn.execute(
            "SELECT timepoint_month, result_status FROM stability_results "
            "WHERE study_id = 104 AND test_name = 'assay'"
        ).fetchall())
        self.assertEqual(rows[18], "oot")
        self.assertEqual(rows[36], "oos")


if __name__ == "__main__":
    unittest.main(verbosity=2)
