"""Machine-learning utilities for next-timepoint stability assay prediction.

This module builds next-timepoint assay examples using past observations only,
compares regression models with a study-level holdout, and predicts the next
assay value for a selected stability study.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import ExtraTreesRegressor, RandomForestRegressor, GradientBoostingRegressor
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import GroupShuffleSplit
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler


def _load_assay_data(db_path: str | Path) -> pd.DataFrame:
    """Load assay observations with their study context and specification limits."""
    query = """
        SELECT
            sr.study_id,
            sr.timepoint_month,
            sr.result_value,
            sr.test_name,
            ss.condition,
            pb.product_id,
            p.name AS product_name,
            sp.limit_min,
            sp.limit_max
        FROM stability_results AS sr
        JOIN stability_studies AS ss ON ss.study_id = sr.study_id
        JOIN production_batches AS pb ON pb.batch_no = ss.batch_no
        JOIN products AS p ON p.product_id = pb.product_id
        JOIN specifications AS sp
          ON sp.product_id = pb.product_id
         AND sp.test_name = sr.test_name
        WHERE LOWER(TRIM(sr.test_name)) = 'assay'
          AND sr.result_value IS NOT NULL
        ORDER BY sr.study_id, sr.timepoint_month
    """
    with sqlite3.connect(str(db_path)) as conn:
        data = pd.read_sql_query(query, conn)

    if data.empty:
        raise ValueError(
            "No assay records with matching product specifications were found. "
            "Check the database tables and test_name values."
        )
    return data


def _build_next_step_dataset(data: pd.DataFrame) -> pd.DataFrame:
    """Build next-observation targets from each study's prior history."""
    rows: list[dict[str, Any]] = []

    for study_id, group in data.groupby("study_id"):
        group = group.sort_values("timepoint_month").reset_index(drop=True)

        # Need at least two historical observations and one future target.
        for i in range(1, len(group) - 1):
            history = group.iloc[: i + 1]
            current = history.iloc[-1]
            previous = history.iloc[-2]
            baseline = history.iloc[0]
            target = group.iloc[i + 1]

            months = history["timepoint_month"].to_numpy(dtype=float)
            values = history["result_value"].to_numpy(dtype=float)
            slope = float(np.polyfit(months, values, 1)[0])

            rows.append(
                {
                    "study_id": int(study_id),
                    "product": str(current["product_name"]),
                    "condition": str(current["condition"]),
                    "current_month": float(current["timepoint_month"]),
                    "next_interval": float(
                        target["timepoint_month"] - current["timepoint_month"]
                    ),
                    "current_value": float(current["result_value"]),
                    "previous_value": float(previous["result_value"]),
                    "baseline_value": float(baseline["result_value"]),
                    "delta_from_baseline": float(
                        current["result_value"] - baseline["result_value"]
                    ),
                    "recent_change": float(
                        current["result_value"] - previous["result_value"]
                    ),
                    "historical_slope": slope,
                    "limit_min": float(current["limit_min"]),
                    "limit_max": float(current["limit_max"]),
                    "target": float(target["result_value"]),
                }
            )

    samples = pd.DataFrame(rows)
    if samples.empty or samples["study_id"].nunique() < 5:
        raise ValueError(
            "Not enough distinct stability studies to perform a study-level "
            "train/test evaluation (at least 5 studies with multiple assay points "
            "are required)."
        )
    return samples


def _make_preprocessor() -> ColumnTransformer:
    categorical = ["product", "condition"]
    numeric = [
        "current_month",
        "next_interval",
        "current_value",
        "previous_value",
        "baseline_value",
        "delta_from_baseline",
        "recent_change",
        "historical_slope",
        "limit_min",
        "limit_max",
    ]
    return ColumnTransformer(
        transformers=[
            ("categorical", OneHotEncoder(handle_unknown="ignore"), categorical),
            ("numeric", StandardScaler(), numeric),
        ]
    )


def _make_models() -> dict[str, Any]:
    return {
        "Linear Regression": LinearRegression(),
        "Extra Trees": ExtraTreesRegressor(
            n_estimators=300, min_samples_leaf=2, random_state=42, n_jobs=-1
        ),
        "Random Forest": RandomForestRegressor(
            n_estimators=300, min_samples_leaf=2, random_state=42, n_jobs=-1
        ),
        "Gradient Boosting": GradientBoostingRegressor(
            n_estimators=150,
            learning_rate=0.04,
            max_depth=2,
            loss="huber",
            random_state=42,
        ),
    }


def train_and_evaluate_stability_models(
    db_path: str | Path = "data/pharmapilot.db",
) -> dict[str, Any]:
    """Compare models on studies held out from training; then fit best model."""
    assay_data = _load_assay_data(db_path)
    samples = _build_next_step_dataset(assay_data)

    features = samples.drop(columns=["study_id", "target"])
    target = samples["target"]
    groups = samples["study_id"]

    splitter = GroupShuffleSplit(n_splits=1, test_size=0.20, random_state=42)
    train_idx, test_idx = next(splitter.split(features, target, groups))

    score_rows: list[dict[str, Any]] = []
    for name, estimator in _make_models().items():
        pipeline = make_pipeline(_make_preprocessor(), estimator)
        pipeline.fit(features.iloc[train_idx], target.iloc[train_idx])
        predictions = pipeline.predict(features.iloc[test_idx])

        score_rows.append(
            {
                "model": name,
                "mae": float(mean_absolute_error(target.iloc[test_idx], predictions)),
                "rmse": float(mean_squared_error(target.iloc[test_idx], predictions) ** 0.5),
                "r2": float(r2_score(target.iloc[test_idx], predictions)),
            }
        )

    # Simple baseline: the next result is assumed equal to the latest result.
    persistence_predictions = features.iloc[test_idx]["current_value"].to_numpy()
    score_rows.append(
        {
            "model": "Persistence baseline",
            "mae": float(
                mean_absolute_error(target.iloc[test_idx], persistence_predictions)
            ),
            "rmse": float(
                mean_squared_error(target.iloc[test_idx], persistence_predictions) ** 0.5
            ),
            "r2": float(r2_score(target.iloc[test_idx], persistence_predictions)),
        }
    )

    metrics = pd.DataFrame(score_rows).sort_values("mae").reset_index(drop=True)
    learned_metrics = metrics[metrics["model"] != "Persistence baseline"]
    best_model_name = str(learned_metrics.iloc[0]["model"])

    final_model = make_pipeline(
        _make_preprocessor(), _make_models()[best_model_name]
    )
    final_model.fit(features, target)

    return {
        "model": final_model,
        "best_model_name": best_model_name,
        "metrics": metrics,
        "assay_records": int(len(assay_data)),
        "studies": int(assay_data["study_id"].nunique()),
        "training_samples": int(len(samples)),
        "train_studies": int(groups.iloc[train_idx].nunique()),
        "test_studies": int(groups.iloc[test_idx].nunique()),
        "warning": (
            "The project database is synthetic. These evaluation metrics describe "
            "this dataset and do not establish performance on real pharmaceutical data."
        ),
    }


def predict_next_assay(
    db_path: str | Path,
    study_id: int,
    trained_model: Any | None = None,
) -> dict[str, Any]:
    """Predict the next assay value for a study and flag a predicted spec breach."""
    assay_data = _load_assay_data(db_path)
    history = (
        assay_data[assay_data["study_id"] == study_id]
        .sort_values("timepoint_month")
        .reset_index(drop=True)
    )
    if len(history) < 2:
        raise ValueError(
            f"Study {study_id} needs at least two assay observations to predict."
        )

    current = history.iloc[-1]
    previous = history.iloc[-2]
    baseline = history.iloc[0]
    months = history["timepoint_month"].to_numpy(dtype=float)
    values = history["result_value"].to_numpy(dtype=float)
    historical_slope = float(np.polyfit(months, values, 1)[0])
    next_interval = float(np.median(np.diff(months)))

    features = pd.DataFrame(
        [
            {
                "product": str(current["product_name"]),
                "condition": str(current["condition"]),
                "current_month": float(current["timepoint_month"]),
                "next_interval": next_interval,
                "current_value": float(current["result_value"]),
                "previous_value": float(previous["result_value"]),
                "baseline_value": float(baseline["result_value"]),
                "delta_from_baseline": float(
                    current["result_value"] - baseline["result_value"]
                ),
                "recent_change": float(
                    current["result_value"] - previous["result_value"]
                ),
                "historical_slope": historical_slope,
                "limit_min": float(current["limit_min"]),
                "limit_max": float(current["limit_max"]),
            }
        ]
    )

    if trained_model is None:
        trained_model = train_and_evaluate_stability_models(db_path)["model"]

    prediction = float(trained_model.predict(features)[0])
    limit_min = float(current["limit_min"])
    limit_max = float(current["limit_max"])

    return {
        "study_id": int(study_id),
        "product": str(current["product_name"]),
        "last_timepoint_month": float(current["timepoint_month"]),
        "last_assay_value": float(current["result_value"]),
        "predicted_next_timepoint_month": float(
            current["timepoint_month"] + next_interval
        ),
        "predicted_assay_value": prediction,
        "limit_min": limit_min,
        "limit_max": limit_max,
        "predicted_status": (
            "OOS"
            if prediction < limit_min or prediction > limit_max
            else "Within specification"
        ),
        "note": "Prediction only; it does not replace QC review or a laboratory result.",
    }
