
import sqlite3


def validate_hplc_sst(
    db: sqlite3.Connection,
    hplc_run_id: int | None,
) -> dict:
    """Validate an HPLC run using the project's SST criteria.

    A result with no linked run (tests not done on HPLC, or a missing link in a
    lab file) is reported as UNKNOWN so it is kept out of automated evaluation.
    """

    if hplc_run_id is None:
        return {
            "hplc_run_id": None,
            "test_name": None,
            "status": "UNKNOWN",
            "failures": ["No HPLC run linked to this result"],
            "recorded_sst_pass": None,
        }

    run = db.execute(
        """
        SELECT
            hplc_run_id,
            test_name,
            sst_rsd_pct,
            sst_plates,
            sst_asymmetry,
            sst_pass
        FROM hplc_runs
        WHERE hplc_run_id = ?
        """,
        (hplc_run_id,),
    ).fetchone()

    if run is None:
        raise ValueError(
            f"HPLC run not found: {hplc_run_id}"
        )

    run_id, test_name, rsd, plates, asymmetry, recorded_pass = run

    failures = []

    if rsd is None or rsd > 2.0:
        failures.append("RSD exceeds 2.0% or is missing")

    minimum_plates = (
        2000 if test_name == "related_substances" else 1300
    )

    if plates is None or plates < minimum_plates:
        failures.append(
            f"Theoretical plates must be at least {minimum_plates}"
        )

    if asymmetry is None or asymmetry > 2.0:
        failures.append("Asymmetry exceeds 2.0 or is missing")

    return {
        "hplc_run_id": run_id,
        "test_name": test_name,
        "status": "PASS" if not failures else "FAIL",
        "failures": failures,
        "recorded_sst_pass": recorded_pass,
    }
def classify_stability_result(
    result_value: float,
    limit_min: float | None,
    limit_max: float | None,
    baseline_value: float | None = None,
    test_name: str = "assay",
) -> str:
    """Classify a stability result as PASS, OOT, or OOS."""

    # Check if the result is outside specification limits
    if limit_min is not None and result_value < limit_min:
        return "OOS"

    if limit_max is not None and result_value > limit_max:
        return "OOS"

    # Check for an unusual assay decrease from the baseline
    if (
        test_name == "assay"
        and baseline_value is not None
        and baseline_value - result_value >= 4
    ):
        return "OOT"

    return "PASS"
def analyze_stability_trend(
    timepoints: list[float],
    values: list[float],
    limit_min: float | None = None,
    limit_max: float | None = None,
) -> dict:
    """Analyze stability trend and predict the next result."""

    if len(timepoints) != len(values) or len(values) < 2:
        raise ValueError("At least two matching timepoints and values are required")

    if any(timepoints[i] <= timepoints[i - 1] for i in range(1, len(timepoints))):
        raise ValueError("Timepoints must be in increasing order")

    n = len(values)

    mean_x = sum(timepoints) / n
    mean_y = sum(values) / n

    numerator = sum(
        (timepoints[i] - mean_x) * (values[i] - mean_y)
        for i in range(n)
    )

    denominator = sum(
        (timepoints[i] - mean_x) ** 2
        for i in range(n)
    )

    slope = numerator / denominator

    next_interval = timepoints[-1] - timepoints[-2]
    predicted_value = values[-1] + slope * next_interval

    if slope > 0.01:
        trend = "INCREASING"
    elif slope < -0.01:
        trend = "DECREASING"
    else:
        trend = "STABLE"

    exceeds_limits = (
        (limit_min is not None and predicted_value < limit_min)
        or (limit_max is not None and predicted_value > limit_max)
    )

    return {
        "trend": trend,
        "slope": slope,
        "predicted_value": predicted_value,
        "exceeds_limits": exceeds_limits,
        "projected_cross_month": _projected_cross_month(
            timepoints, slope, mean_x, mean_y, limit_min, limit_max
        ),
    }


def _projected_cross_month(
    timepoints: list[float],
    slope: float,
    mean_x: float,
    mean_y: float,
    limit_min: float | None,
    limit_max: float | None,
) -> float | None:
    """Month where the fitted line meets the limit it is moving towards.

    Returns None with fewer than 3 points, for a flat trend, or when the line
    already crossed the limit at or before the last observed month.
    """
    if len(timepoints) < 3 or abs(slope) <= 0.01:
        return None

    intercept = mean_y - slope * mean_x
    limit = limit_min if slope < 0 else limit_max
    if limit is None:
        return None

    month = (limit - intercept) / slope
    if month <= timepoints[-1]:
        return None
    return round(month, 1)

def analyze_study_trend(
    db: sqlite3.Connection,
    study_id: int,
    test_name: str = "assay",
    up_to_month: int | None = None,
) -> dict:
    """Analyze the trend of a test for any stability study.

    up_to_month limits the analysis to pulls the agent would already have seen
    (e.g. 18 when reviewing the month-18 result); None uses every stored pull.
    """

    # 1. Get the product linked to this stability study
    study = db.execute(
        """
        SELECT p.product_id, p.name
        FROM stability_studies st
        JOIN production_batches b
            ON st.batch_no = b.batch_no
        JOIN products p
            ON b.product_id = p.product_id
        WHERE st.study_id = ?
        """,
        (study_id,),
    ).fetchone()

    if study is None:
        raise ValueError(f"Study {study_id} was not found")

    product_id, product_name = study

    # 2. Get the product specifications
    specification = db.execute(
        """
        SELECT limit_min, limit_max
        FROM specifications
        WHERE product_id = ? AND test_name = ?
        """,
        (product_id, test_name),
    ).fetchone()

    if specification is None:
        raise ValueError(
            f"No specification found for {product_name}: {test_name}"
        )

    limit_min, limit_max = specification

    # 3. Get actual stability results
    rows = db.execute(
        """
        SELECT timepoint_month, result_value
        FROM stability_results
        WHERE study_id = ?
          AND test_name = ?
          AND result_value IS NOT NULL
          AND (? IS NULL OR timepoint_month <= ?)
        ORDER BY timepoint_month
        """,
        (study_id, test_name, up_to_month, up_to_month),
    ).fetchall()

    if len(rows) < 2:
        raise ValueError("At least two results are required")

    months = [row[0] for row in rows]
    values = [row[1] for row in rows]

    # 4. Analyze the trend using the existing function
    analysis = analyze_stability_trend(
        months,
        values,
        limit_min,
        limit_max,
    )

    return {
        "study_id": study_id,
        "product_name": product_name,
        "test_name": test_name,
        "results_count": len(rows),
        "months": months,
        "values": values,
        "specifications": {
            "min": limit_min,
            "max": limit_max,
        },
        "analysis": analysis,
    }
def analyze_study_with_ml(
    db: sqlite3.Connection,
    study_id: int,
    test_name: str = "assay"
) -> dict:
    """Combine traditional stability trend analysis with ML prediction."""

    if test_name.lower() != "assay":
        raise ValueError("ML prediction currently supports assay tests only.")

    # 1. Run the existing trend analysis
    trend_analysis = analyze_study_trend(
        db=db,
        study_id=study_id,
        test_name=test_name
    )

    # 2. Get the SQLite database path
    db_info = db.execute("PRAGMA database_list").fetchone()
    db_path = db_info[2]

    if not db_path:
        raise ValueError("A file-based SQLite database is required.")

    # 3. Import and train the ML model
    from .stability_ml import (
        train_and_evaluate_stability_models,
        predict_next_assay
    )

    model_results = train_and_evaluate_stability_models(db_path)

    # 4. Predict the next assay result
    prediction = predict_next_assay(
        db_path=db_path,
        study_id=study_id,
        trained_model=model_results["model"]
    )

    # 5. Return combined results
    return {
        "study_id": study_id,
        "trend_analysis": trend_analysis,
        "ml_prediction": prediction,
        "model_evaluation": {
            "best_model": model_results["best_model_name"],
            "metrics": model_results["metrics"].to_dict(orient="records"),
            "training_samples": model_results["training_samples"]
        }
    }
