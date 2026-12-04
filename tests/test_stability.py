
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

# --- Review fixes ---------------------------------------------------------

from pharmapilot_tools.stability import analyze_study_trend


def test_unlinked_result_has_unknown_sst(db):
    """A result with no HPLC run (e.g. water, hardness) is UNKNOWN, not an error."""
    result = validate_hplc_sst(db, None)

    assert result["status"] == "UNKNOWN"
    assert result["hplc_run_id"] is None
    assert result["failures"] == ["No HPLC run linked to this result"]


def test_study_trend_respects_cutoff(db):
    """At month 18 the agent must not see the month 24 and 36 pulls."""
    result = analyze_study_trend(db, 104, "assay", up_to_month=18)

    assert result["months"] == [0, 3, 6, 9, 12, 18]
    assert result["analysis"]["slope"] == pytest.approx(-0.29, abs=1e-3)
    assert result["analysis"]["predicted_value"] == pytest.approx(93.692, abs=1e-3)


def test_projected_cross_month_for_study_104(db):
    """Study 104 (limit 92%) is projected to leave specification around month 30."""
    result = analyze_study_trend(db, 104, "assay", up_to_month=18)

    assert result["analysis"]["projected_cross_month"] == pytest.approx(29.8, abs=0.1)


def test_projected_cross_month_needs_three_points():
    result = analyze_stability_trend([0, 3], [100.0, 99.0], 92, 108)

    assert result["projected_cross_month"] is None


def test_projected_cross_month_none_when_stable():
    result = analyze_stability_trend([0, 3, 6], [100.0, 100.0, 100.0], 92, 108)

    assert result["projected_cross_month"] is None
