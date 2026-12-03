"""Export deterministic synthetic lab files and expected row classifications."""

import argparse
import csv
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_DATE = date(2026, 11, 25)
FIELDS = ("study_id", "batch_no", "timepoint_month", "pull_date", "test_name",
          "result_value", "unit", "hplc_run_id", "analyst_code")
HUMAN_HEADER = ("Study ID", "Batch", "Time point (months)", "Pull date", "Test",
                "Result", "Unit", "HPLC run", "Analyst")
CSV_HEADER = ("study", "batch", "month", "date", "test", "value", "unit", "run_id", "analyst")
HUMAN_TEST = {
    "assay": "Assay", "dissolution_20min": "Dissolution 20 min",
    "content_uniformity_av": "Content Uniformity (AV)", "water": "Water",
    "hardness": "Hardness", "impurity_b": "Impurity B", "impurity_c": "Impurity C",
    "impurity_g": "Impurity G", "impurity_d_plus_e": "Impurity D+E",
    "impurity_f": "Impurity F", "impurity_other": "Other impurity",
    "total_impurities": "Total impurities",
}
RESULT_QUERY = """
    SELECT r.study_id, s.batch_no, r.timepoint_month, r.pull_date, r.test_name,
           r.result_value, r.unit, r.hplc_run_id, r.analyst_code, r.result_status
    FROM stability_results AS r
    JOIN stability_studies AS s USING (study_id)
"""


def collect_records(db: sqlite3.Connection) -> tuple[list[dict], list[dict], list[dict]]:
    """Select the demonstration rows and inject only the contracted anomalies."""
    selected = []
    for study, month, expected in ((104, 18, "oot"), (212, 36, "oos")):
        rows = db.execute(
            RESULT_QUERY + " WHERE r.study_id=? AND r.timepoint_month=? ORDER BY r.test_name",
            (study, month),
        ).fetchall()
        if {r["test_name"] for r in rows} != HUMAN_TEST.keys() or len(rows) != len(HUMAN_TEST):
            raise ValueError(f"Expected 12 distinct tests for study {study}, month {month}")
        if not any(r["test_name"] == "assay" and r["result_status"] == expected for r in rows):
            raise ValueError(f"Expected assay {expected} for study {study}, month {month}")
        selected.extend(map(dict, rows))

    normal = db.execute(RESULT_QUERY + """
        WHERE r.study_id NOT IN (104, 212) AND r.timepoint_month=0
        AND r.study_id IN (
            SELECT study_id FROM stability_results
            WHERE study_id NOT IN (104, 212) AND timepoint_month=0
            GROUP BY study_id HAVING COUNT(*)=12 AND SUM(result_status='pass')=12
            ORDER BY study_id LIMIT 4
        )
        ORDER BY r.study_id, r.test_name
    """).fetchall()
    if len(normal) != 48:
        raise ValueError("Expected four normal studies with complete time-zero panels")
    normal = list(map(dict, normal))
    selected.extend(normal[:25])
    # Pick an omitted test, so this missing measurement is also unique.
    selected.append({**normal[25], "result_value": None, "result_status": "missing_value"})
    clean = normal[36:48]

    failed = db.execute("""
        SELECT hplc_run_id FROM hplc_runs WHERE sst_pass=0
        ORDER BY (test_name='assay') DESC, hplc_run_id LIMIT 1
    """).fetchone()
    if failed is None:
        raise ValueError("No failed HPLC run in the demo database")
    first, second, third = [row for row in normal if row["test_name"] == "assay"][:3]
    csv_date = REFERENCE_DATE.isoformat()
    lab2 = [
        {**first, "pull_date": csv_date},
        {**first, "pull_date": csv_date, "result_status": "duplicate"},
        {**second, "pull_date": csv_date, "hplc_run_id": failed["hplc_run_id"],
         "result_status": "sst_failed"},
        {**third, "pull_date": csv_date, "hplc_run_id": None, "result_status": "sst_unknown"},
    ]
    return selected, lab2, clean


def write_xlsx(path: Path, records: list[dict]) -> None:
    """Write a merged title, row-three headers, and three date representations."""
    book = Workbook()
    sheet = book.active
    sheet.merge_cells("A1:I1")
    sheet["A1"] = "Stability results - LAB export"
    for column, value in enumerate(HUMAN_HEADER, 1):
        sheet.cell(3, column, value)
    fixed_time = datetime.combine(REFERENCE_DATE, datetime.min.time(), timezone.utc)
    book.properties.created = fixed_time
    for index, record in enumerate(records, 4):
        values = [record[field] for field in FIELDS]
        day = date.fromisoformat(record["pull_date"])
        values[3] = (day, day.strftime("%d/%m/%Y"), day.isoformat())[(index - 4) % 3]
        values[4] = HUMAN_TEST[record["test_name"]]
        for column, value in enumerate(values, 1):
            sheet.cell(index, column, value)
    try:
        book.save(path)
    finally:
        book.close()


def write_csv(path: Path, records: list[dict]) -> None:
    """Write the alternate lab's comma-delimited export."""
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(CSV_HEADER)
        writer.writerows([record[field] for field in FIELDS] for record in records)


def generate(db_path: Path, output: Path) -> None:
    """Read the fixture database and export examples with a matching answer key."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        selected, lab2, clean = collect_records(db)
    output.mkdir(parents=True, exist_ok=True)
    expected = []
    examples = (
        ("2026-11-25_stability_export.xlsx", selected, 4, write_xlsx),
        ("2026-11-25_hplc_lab2.csv", lab2, 2, write_csv),
        ("clean_example.csv", clean, 2, write_csv),
    )
    for name, records, start, writer in examples:
        writer(output / name, records)
        for line, record in enumerate(records, start):
            expected.append({
                "file": name, "row": line, "study_id": record["study_id"],
                "month": record["timepoint_month"], "test": record["test_name"],
                "expect": record["result_status"],
            })
    (output / "EXPECTED.json").write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    """Parse the database and output paths."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "pharmapilot.db")
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "inbox")
    args = parser.parse_args()
    generate(args.db, args.out)


if __name__ == "__main__":
    main()
