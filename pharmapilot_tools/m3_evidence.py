
import sqlite3


def analyze_formulation_evidence(
    db: sqlite3.Connection,
    product_id: int,
    material_id: int,
    proposed_pct: float,
) -> dict:
    """
    Compare a proposed formulation percentage with:
    1. The approved BOM range.
    2. Historical formulation trials.
    3. Available impurity reference limits.
    """
    # Use a private cursor so the caller's connection settings stay untouched.
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    bom = cursor.execute(
        """
        SELECT
            m.name AS material_name,
            m.type AS material_type,
            b.nominal_pct,
            b.approved_min_pct,
            b.approved_max_pct
        FROM bom b
        JOIN materials m ON m.material_id = b.material_id
        WHERE b.product_id = ?
          AND b.material_id = ?
        """,
        (product_id, material_id),
    ).fetchone()

    if bom is None:
        raise ValueError("Material is not part of this product's BOM.")

    nominal = bom["nominal_pct"]
    min_pct = bom["approved_min_pct"]
    max_pct = bom["approved_max_pct"]

    if nominal is None or nominal <= 0:
        raise ValueError("Invalid nominal percentage.")

    if proposed_pct < 0:
        raise ValueError("Proposed percentage cannot be negative.")

    deviation_pct = ((proposed_pct / nominal) - 1) * 100

    within_approved_range = (
        min_pct is not None
        and max_pct is not None
        and min_pct <= proposed_pct <= max_pct
    )

    trials = cursor.execute(
        """
        SELECT
            trial_id,
            used_pct,
            deviation_pct,
            assay,
            dissolution_20min,
            total_impurities,
            hardness_n,
            disintegration_min,
            verdict
        FROM formulation_trials
        WHERE product_id = ?
          AND material_id = ?
        ORDER BY ABS(deviation_pct - ?) ASC
        """,
        (product_id, material_id, deviation_pct),
    ).fetchall()

    impurity_limits = cursor.execute(
        """
        SELECT impurity, limit_pct, source
        FROM impurity_limits_reference
        WHERE product_id = ?
           OR material_id = ?
        ORDER BY impurity
        """,
        (product_id, material_id),
    ).fetchall()

    if not trials:
        evidence_status = "NO_EVIDENCE"
        closest_trial = None
    else:
        closest_trial = dict(trials[0])

        if not within_approved_range:
            evidence_status = "CONFLICTING"
        elif closest_trial["verdict"] == "meets_spec":
            evidence_status = "SUPPORTIVE"
        else:
            evidence_status = "CONFLICTING"

    return {
        "product_id": product_id,
        "material_id": material_id,
        "material_name": bom["material_name"],
        "nominal_pct": nominal,
        "proposed_pct": proposed_pct,
        "deviation_pct": round(deviation_pct, 3),
        "approved_min_pct": min_pct,
        "approved_max_pct": max_pct,
        "within_approved_range": within_approved_range,
        "historical_trials_count": len(trials),
        "closest_trial": closest_trial,
        "evidence_status": evidence_status,
        "impurity_reference_limits": [
            dict(row) for row in impurity_limits
        ],
        "note": (
            "Evidence screening only. Final formulation approval "
            "requires qualified scientific and QC review."
        ),
    }
