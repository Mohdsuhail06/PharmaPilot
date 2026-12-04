
import sqlite3
from pathlib import Path

import pytest

from pharmapilot_tools.stability import validate_hplc_sst
from pharmapilot_tools.stability import classify_stability_result
from pharmapilot_tools.stability import analyze_stability_trend
from pharmapilot_tools.stability import analyze_study_with_ml
DB_PATH = Path(__file__).resolve().parents[1] / "data" / "pharmapilot.db"


@pytest.fixture
def db():
    connection = sqlite3.connect(DB_PATH)
    yield connection
    connection.close()


def test_valid_hplc_run_passes(db):
    result = validate_hplc_sst(db, 1)

    assert result["status"] == "PASS"
    assert result["failures"] == []


def test_high_rsd_fails(db):
    result = validate_hplc_sst(db, 7842)

    assert result["status"] == "FAIL"
    assert any("RSD" in reason for reason in result["failures"])


def test_low_plates_fails(db):
    result = validate_hplc_sst(db, 7843)

    assert result["status"] == "FAIL"
    assert any("plates" in reason for reason in result["failures"])


def test_high_asymmetry_fails(db):
    result = validate_hplc_sst(db, 7841)

    assert result["status"] == "FAIL"
    assert any("Asymmetry" in reason for reason in result["failures"])


def test_missing_run_raises_error(db):
    with pytest.raises(ValueError):
        validate_hplc_sst(db, -1)

def test_classify_pass():
    assert classify_stability_result(100, 92, 108, 100) == "PASS"


def test_classify_oot():
    assert classify_stability_result(95, 92, 108, 100) == "OOT"


def test_classify_oos():
    assert classify_stability_result(110, 92, 108, 100) == "OOS"

def test_trend_decreasing():
    result = analyze_stability_trend(
        [0, 6, 12],
        [100, 97, 94],
        92,
        108,
    )

    assert result["trend"] == "DECREASING"
    assert result["predicted_value"] == 91
    assert result["exceeds_limits"] is True


def test_trend_increasing():
    result = analyze_stability_trend(
        [0, 6, 12],
        [90, 93, 96],
        92,
        108,
    )

    assert result["trend"] == "INCREASING"


def test_trend_stable():
    result = analyze_stability_trend(
        [0, 6, 12],
        [100, 100, 100],
        92,
        108,
    )

    assert result["trend"] == "STABLE"
def test_ml_stability_integration(db):
    result = analyze_study_with_ml(db, 104)

    assert result["study_id"] == 104
    assert "trend_analysis" in result
    assert "ml_prediction" in result
    assert "model_evaluation" in result

    prediction = result["ml_prediction"]
    assert prediction["predicted_status"] in ("OOS", "Within specification")