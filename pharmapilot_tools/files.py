"""Read synthetic lab exports without modifying the input files."""

import csv
import math
import re
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TypedDict

from openpyxl import load_workbook
from openpyxl.utils.datetime import WINDOWS_EPOCH, from_excel


class LabRow(TypedDict):
    """Normalized lab record with the original physical row number."""

    study_id: int | None
    batch_no: str | None
    timepoint_month: int | None
    pull_date: str | None
    test_name: str | None
    result_value: float | None
    unit: str | None
    hplc_run_id: int | None
    analyst_code: str | None
    source_row: int


HEADER_ALIASES = {
    "study_id": ("study", "study id", "study number", "study no"),
    "batch_no": ("batch", "batch no", "batch number", "batch id"),
    "timepoint_month": ("month", "timepoint", "timepoint month", "time point",
                        "time point months", "timepoint months", "time point month"),
    "pull_date": ("date", "pull date", "sample date"),
    "test_name": ("test", "test name", "analysis", "analyte"),
    "result_value": ("result", "result value", "value"),
    "unit": ("unit", "units", "uom"),
    "hplc_run_id": ("hplc run", "hplc run id", "run id", "run"),
    "analyst_code": ("analyst", "analyst code", "analyst id"),
}
TEST_ALIASES = {
    "assay": ("content",),
    "dissolution_20min": ("dissolution 20 min", "dissolution 20 minutes"),
    "content_uniformity_av": ("content uniformity", "uniformity av", "acceptance value"),
    "water": ("water content",),
    "hardness": ("hardness n",),
    "impurity_b": (),
    "impurity_c": (),
    "impurity_g": (),
    "impurity_d_plus_e": ("impurity d e", "impurities d e", "impurities d plus e"),
    "impurity_f": (),
    "impurity_other": ("other impurity", "other impurities", "any other impurity"),
    "total_impurities": ("total related substances",),
}
REQUIRED = ("study_id", "timepoint_month", "pull_date", "test_name", "result_value", "unit")


def normalized_label(value: object) -> str:
    """Ignore case and presentation punctuation in labels only."""
    return " ".join(re.findall(r"[a-z0-9]+", str(value).casefold()))


def alias_lookup(groups: dict[str, tuple[str, ...]]) -> dict[str, str]:
    """Map normalized labels to canonical names."""
    return {normalized_label(label): name for name, aliases in groups.items()
            for label in (name, *aliases)}


def cell_text(value: object) -> str | None:
    """Return a stripped string or None for an empty cell."""
    if value is None:
        return None
    return str(value).strip() or None


def parse_integer(value: str, minimum: int) -> int:
    """Accept integer-valued Excel cells and CSV strings without rounding."""
    number = Decimal(value)
    if not number.is_finite() or number < minimum or number >= 2**63:
        raise ValueError("integer out of range")
    if number != number.to_integral_value():
        raise ValueError("fractional integer")
    return int(number)


def parse_date(value: object, epoch: datetime) -> str:
    """Parse a calendar date, using day/month/year for slash dates."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    label = str(value).strip()
    if "/" in label:
        return datetime.strptime(label, "%d/%m/%Y").date().isoformat()
    try:
        return date.fromisoformat(label).isoformat()
    except ValueError:
        try:
            return datetime.fromisoformat(label).date().isoformat()
        except ValueError:
            serial = float(label)
            if not math.isfinite(serial) or not 1 <= serial <= 2_958_465:
                raise ValueError("Excel serial out of range")
            converted = from_excel(serial, epoch)
            if not isinstance(converted, datetime):
                raise ValueError("Excel date has no calendar day")
            return converted.date().isoformat()


def parse_rows(file: Path, file_format: str, records: Iterable[tuple[int, Iterable]],
               epoch: datetime = WINDOWS_EPOCH) -> dict:
    """Detect the header, retain data rows, and collect row diagnostics."""
    header_names = alias_lookup(HEADER_ALIASES)
    test_names = alias_lookup(TEST_ALIASES)
    columns: dict[str, int] = {}
    rows: list[LabRow] = []
    missing_fields = []
    duplicate_keys = []
    unparsed_dates = []
    warnings = []
    seen: dict[tuple[int, int, str], int] = {}
    header_row = 0

    for row_number, cells in records:
        raw = tuple(cells)
        if not any(cell_text(value) is not None for value in raw):
            continue
        if not header_row:
            for index, value in enumerate(raw):
                name = header_names.get(normalized_label(value))
                if name:
                    columns.setdefault(name, index)
            if "study_id" in columns:
                header_row = row_number
            else:
                columns.clear()
            continue

        mapped = {name: raw[index] for name, index in columns.items() if index < len(raw)}
        labels = {name: cell_text(value) for name, value in mapped.items()}
        missing_fields.extend({"row": row_number, "field": name}
                              for name in REQUIRED if labels.get(name) is None)

        integers = {}
        for name, minimum in (("study_id", 1), ("timepoint_month", 0), ("hplc_run_id", 1)):
            label = labels.get(name)
            integers[name] = None
            if label is not None:
                try:
                    integers[name] = parse_integer(label, minimum)
                except (ValueError, InvalidOperation):
                    warnings.append(f"Row {row_number}: invalid {name}: {label}")

        pull_date = None
        if (label := labels.get("pull_date")) is not None:
            try:
                pull_date = parse_date(mapped["pull_date"], epoch)
            except (ValueError, OverflowError):
                unparsed_dates.append({"row": row_number, "value": label})

        test_name = None
        if (label := labels.get("test_name")) is not None:
            test_name = test_names.get(normalized_label(label))
            if test_name is None:
                warnings.append(f"Row {row_number}: unknown test name: {label}")

        result_value = None
        if (label := labels.get("result_value")) is not None:
            try:
                number = float(label)
                if not math.isfinite(number):
                    raise ValueError("non-finite result")
                result_value = number
            except ValueError:
                warnings.append(f"Row {row_number}: invalid result_value: {label}")

        study_id = integers["study_id"]
        month = integers["timepoint_month"]
        if study_id is not None and month is not None and test_name is not None:
            key = (study_id, month, test_name)
            if key in seen:
                duplicate_keys.append({"rows": [seen[key], row_number], "key": list(key)})
            else:
                seen[key] = row_number
        rows.append({
            "study_id": study_id, "batch_no": labels.get("batch_no"),
            "timepoint_month": month, "pull_date": pull_date, "test_name": test_name,
            "result_value": result_value, "unit": labels.get("unit"),
            "hplc_run_id": integers["hplc_run_id"], "analyst_code": labels.get("analyst_code"),
            "source_row": row_number,
        })

    if not header_row:
        raise ValueError("study header not found")
    return {
        "file": str(file), "format": file_format, "header_row": header_row,
        "rows": rows, "missing_fields": missing_fields, "duplicate_keys": duplicate_keys,
        "unparsed_dates": unparsed_dates, "warnings": warnings,
    }


def csv_records(file: Path) -> Iterator[tuple[int, list[str]]]:
    """Yield each CSV record with its starting physical line number."""
    with file.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        start = 1
        for row in reader:
            yield start, row
            start = reader.line_num + 1


def read_lab_file(path: str) -> dict:
    """Read the first worksheet or comma CSV and report non-destructive diagnostics."""
    file = Path(path)
    suffix = file.suffix.lower()
    if suffix == ".csv":
        return parse_rows(file, "csv", csv_records(file))
    if suffix != ".xlsx":
        raise ValueError("unsupported format")
    book = load_workbook(file, read_only=True, data_only=True)
    try:
        records = enumerate(book.worksheets[0].iter_rows(values_only=True), 1)
        return parse_rows(file, "xlsx", records, book.epoch)
    finally:
        book.close()
