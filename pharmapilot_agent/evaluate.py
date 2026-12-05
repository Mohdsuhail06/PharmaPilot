"""Evaluate one synthetic lab export against the factory database."""

import sqlite3
from collections import Counter
from pathlib import Path

from pharmapilot_tools.files import read_lab_file
from pharmapilot_tools.stability import classify_stability_result, validate_hplc_sst

HPLC_TESTS = {
    "assay", "dissolution_20min", "impurity_b", "impurity_c", "impurity_d_plus_e",
    "impurity_f", "impurity_g", "impurity_other", "total_impurities",
}


def classify_row(db: sqlite3.Connection, finding: dict, is_duplicate: bool,
                 has_study: bool, has_spec: bool) -> tuple[str, str | list]:
    """Apply the lab import's first-match precedence."""
    if finding["value"] is None:
        return "missing_value", "result value missing"
    if is_duplicate:
        return "duplicate", "later occurrence of study/month/test"
    if not has_study:
        return "unknown_study", "study not found"
    test = finding["test"]
    if test is None or not has_spec:
        return "unknown_test", "unknown test or no product specification"
    if test in HPLC_TESTS:
        run_id = finding["hplc_run_id"]
        if run_id is None:
            return "sst_unknown", "run not linked"
        try:
            sst = validate_hplc_sst(db, run_id)
        except ValueError:
            return "sst_unknown", "run not found"
        if sst["status"] == "FAIL":
            return "sst_failed", sst["failures"]
        if sst["status"] != "PASS":
            return "sst_unknown", sst["failures"]
    status = classify_stability_result(
        finding["value"], finding["limit_min"], finding["limit_max"], finding["baseline"], test
    ).lower()
    return status, ""


def evaluate_lab_file(db: sqlite3.Connection, path: str) -> dict:
    """Read a lab file and return a finding per retained row without writing to SQLite."""
    parsed = read_lab_file(path)
    duplicates = {entry["rows"][1] for entry in parsed["duplicate_keys"]}
    findings = []
    for row in parsed["rows"]:
        study_id, month, test = row["study_id"], row["timepoint_month"], row["test_name"]
        study = db.execute(
            """SELECT s.batch_no,b.product_id,p.name
               FROM stability_studies s JOIN production_batches b ON b.batch_no=s.batch_no
               JOIN products p ON p.product_id=b.product_id WHERE s.study_id=?""", (study_id,)
        ).fetchone()
        batch_no, product_id, product_name = study if study is not None else (row["batch_no"], None, None)
        spec = None
        baseline = None
        if study is not None and test is not None:
            spec = db.execute(
                "SELECT limit_min,limit_max FROM specifications WHERE product_id=? AND test_name=?",
                (product_id, test),
            ).fetchone()
            if spec is not None and month != 0:
                zero = db.execute(
                    """SELECT result_value FROM stability_results
                       WHERE study_id=? AND test_name=? AND timepoint_month=0""", (study_id, test)
                ).fetchone()
                baseline = zero[0] if zero is not None else None
        low, high = spec if spec is not None else (None, None)
        finding = {
            "row": row["source_row"], "study_id": study_id, "month": month, "test": test,
            "value": row["result_value"], "unit": row["unit"], "limit_min": low, "limit_max": high,
            "baseline": baseline, "hplc_run_id": row["hplc_run_id"], "batch_no": batch_no,
            "product_id": product_id, "product_name": product_name,
        }
        finding["status"], finding["detail"] = classify_row(
            db, finding, row["source_row"] in duplicates, study is not None, spec is not None
        )
        findings.append(finding)

    warnings = list(parsed["warnings"])
    warnings.extend(f'Row {entry["row"]}: missing {entry["field"]}' for entry in parsed["missing_fields"])
    warnings.extend(f'Row {entry["row"]}: unparsed date: {entry["value"]}' for entry in parsed["unparsed_dates"])
    return {"file": Path(path).name, "rows_read": len(findings),
            "summary": dict(Counter(row["status"] for row in findings)),
            "findings": findings, "warnings": warnings}
