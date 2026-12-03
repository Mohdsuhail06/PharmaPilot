"""Tests for the lab reader using temporary synthetic inputs."""

import csv
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from unittest import TestCase
from openpyxl import Workbook
from openpyxl.utils.datetime import to_excel

from pharmapilot_tools.files import read_lab_file

HUMAN_HEADER = [
    "Study ID", "Batch", "Time point (months)", "Pull date", "Test",
    "Result", "Unit", "HPLC run", "Analyst",
]
CSV_HEADER = ["study", "batch", "month", "date", "test", "value", "unit", "run_id", "analyst"]


def write_excel(path: Path, rows: list[list]) -> None:
    """Make a workbook with a merged title and an offset header."""
    book = Workbook()
    sheet = book.active
    sheet.merge_cells("A1:I1")
    sheet["A1"] = "Stability results - LAB export"
    for index, row in enumerate([HUMAN_HEADER, *rows], 3):
        for column, value in enumerate(row, 1):
            sheet.cell(index, column, value)
    book.save(path)
    book.close()


def write_csv(path: Path, rows: list[list]) -> None:
    """Write an independent CSV fixture."""
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerows([CSV_HEADER, *rows])


def test_merged_title_aliases_and_mixed_dates(tmp_path):
    path = tmp_path / "input.xlsx"
    write_excel(path, [
        [104, "B-104", 18, datetime(2025, 5, 18), "Assay", 95.432, "%", 42, "AN-07"],
        [104, "B-104", 18, "18/05/2025", "Dissolution 20 min", 90, "%", 43, "AN-07"],
        [104, "B-104", 18, "2025-05-18", "Impurity D+E", 0.1, "%", 44, "AN-07"],
        [104, "B-104", 18, to_excel(datetime(2025, 5, 18)), "Total impurities", 0.5, "%", 44, "AN-07"],
    ])
    result = read_lab_file(str(path))
    assert result["format"] == "xlsx"
    assert result["header_row"] == 3
    assert result["rows"][0] == {
        "study_id": 104, "batch_no": "B-104", "timepoint_month": 18,
        "pull_date": "2025-05-18", "test_name": "assay", "result_value": 95.432,
        "unit": "%", "hplc_run_id": 42, "analyst_code": "AN-07", "source_row": 4,
    }
    assert [row["test_name"] for row in result["rows"]] == [
        "assay", "dissolution_20min", "impurity_d_plus_e", "total_impurities",
    ]
    assert {row["pull_date"] for row in result["rows"]} == {"2025-05-18"}
    assert result["missing_fields"] == result["unparsed_dates"] == result["warnings"] == []


def test_missing_value_and_invalid_date_are_retained(tmp_path):
    path = tmp_path / "input.csv"
    write_csv(path, [[104, "", 0, "31/02/2025", "Assay", "", "%", "", ""]])
    result = read_lab_file(str(path))
    row, = result["rows"]
    assert row["timepoint_month"] == 0
    assert row["result_value"] is row["pull_date"] is row["hplc_run_id"] is None
    assert result["missing_fields"] == [{"row": 2, "field": "result_value"}]
    assert result["unparsed_dates"] == [{"row": 2, "value": "31/02/2025"}]


def test_duplicate_detection_and_unknown_test(tmp_path):
    path = tmp_path / "input.csv"
    row = [104, "B-104", 18, "2025-05-18", "Assay", 95.432, "%", 42, "AN-07"]
    write_csv(path, [row, row, [*row[:4], "Mystery assay", *row[5:]]])
    result = read_lab_file(str(path))
    assert len(result["rows"]) == 3
    assert result["duplicate_keys"] == [{"rows": [2, 3], "key": [104, 18, "assay"]}]
    assert result["rows"][2]["test_name"] is None
    assert any("Mystery assay" in warning and "4" in warning for warning in result["warnings"])


def test_csv_and_xlsx_parse_the_same_lab_record(tmp_path):
    row = [212, "B-212", 36, "2026-11-25", "Content Uniformity (AV)", 8.5, "AV", "", "AN-07"]
    csv_path = tmp_path / "input.csv"
    xlsx_path = tmp_path / "input.xlsx"
    write_csv(csv_path, [row])
    write_excel(xlsx_path, [row])
    csv_row, = read_lab_file(str(csv_path))["rows"]
    excel_row, = read_lab_file(str(xlsx_path))["rows"]
    assert csv_row.pop("source_row") == 2
    assert excel_row.pop("source_row") == 4
    assert csv_row == excel_row
    assert csv_row["test_name"] == "content_uniformity_av"


def test_missing_file(tmp_path):
    with TestCase().assertRaises(FileNotFoundError):
        read_lab_file(str(tmp_path / "missing.csv"))


def test_unsupported_extension(tmp_path):
    path = tmp_path / "input.txt"
    path.touch()
    with TestCase().assertRaisesRegex(ValueError, "^unsupported format$"):
        read_lab_file(str(path))


def test_generator_exports_and_expected_rows(tmp_path):
    root = Path(__file__).resolve().parents[1]
    data = tmp_path / "data"
    inbox = tmp_path / "inbox"
    subprocess.run([sys.executable, "-B", str(root / "generator" / "generate_db.py"),
                    "--seed", "42", "--output-dir", str(data)], check=True)
    subprocess.run([sys.executable, "-B", str(root / "generator" / "make_inbox.py"),
                    "--db", str(data / "pharmapilot.db"), "--out", str(inbox)], check=True)
    expected = json.loads((inbox / "EXPECTED.json").read_text(encoding="utf-8"))
    exports = {p.name: read_lab_file(str(p)) for p in inbox.iterdir() if p.suffix in (".xlsx", ".csv")}
    assert len(exports) == 3
    assert len(expected) == 66
    for finding in expected:
        row, = [row for row in exports[finding["file"]]["rows"] if row["source_row"] == finding["row"]]
        assert (row["study_id"], row["timepoint_month"], row["test_name"]) == (
            finding["study_id"], finding["month"], finding["test"]
        )
        if finding["expect"] == "missing_value":
            assert row["result_value"] is None
        if finding["expect"] == "sst_unknown":
            assert row["hplc_run_id"] is None
        if finding["expect"] == "oot":
            assert row["result_value"] == 95.432
        if finding["expect"] == "oos":
            assert row["result_value"] == 90.318
    assert exports["2026-11-25_hplc_lab2.csv"]["duplicate_keys"] == [
        {"rows": [2, 3], "key": [1, 0, "assay"]}
    ]