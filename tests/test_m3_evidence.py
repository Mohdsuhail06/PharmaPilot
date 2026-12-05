
import sqlite3

import pytest

from pharmapilot_tools.m3_evidence import analyze_formulation_evidence


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")

    connection.executescript("""
        CREATE TABLE materials (
            material_id INTEGER PRIMARY KEY,
            name TEXT,
            type TEXT
        );

        CREATE TABLE bom (
            product_id INTEGER,
            material_id INTEGER,
            nominal_pct REAL,
            approved_min_pct REAL,
            approved_max_pct REAL
        );

        CREATE TABLE formulation_trials (
            trial_id INTEGER PRIMARY KEY,
            product_id INTEGER,
            material_id INTEGER,
            used_pct REAL,
            deviation_pct REAL,
            assay REAL,
            dissolution_20min REAL,
            total_impurities REAL,
            hardness_n REAL,
            disintegration_min REAL,
            verdict TEXT
        );

        CREATE TABLE impurity_limits_reference (
            reference_id INTEGER PRIMARY KEY,
            material_id INTEGER,
            product_id INTEGER,
            impurity TEXT,
            limit_pct REAL,
            source TEXT
        );
    """)

    connection.execute(
        "INSERT INTO materials VALUES (1, 'Test Excipient', 'excipient')"
    )

    connection.execute(
        "INSERT INTO bom VALUES (10, 1, 5.0, 4.5, 5.5)"
    )

    connection.execute("""
        INSERT INTO formulation_trials (
            trial_id, product_id, material_id,
            used_pct, deviation_pct, assay,
            dissolution_20min, total_impurities,
            hardness_n, disintegration_min, verdict
        )
        VALUES (
            1, 10, 1, 5.25, 5.0, 99.5,
            95.0, 0.2, 80.0, 5.0, 'meets_spec'
        )
    """)

    connection.execute("""
        INSERT INTO impurity_limits_reference (
            reference_id, material_id, product_id,
            impurity, limit_pct, source
        )
        VALUES (1, 1, NULL, 'Impurity A', 0.1, 'Ph. Eur.')
    """)

    connection.commit()
    yield connection
    connection.close()


def test_proposed_percentage_within_range(db):
    result = analyze_formulation_evidence(db, 10, 1, 5.2)

    assert result["within_approved_range"] is True
    assert result["evidence_status"] == "SUPPORTIVE"


def test_proposed_percentage_outside_range(db):
    result = analyze_formulation_evidence(db, 10, 1, 6.0)

    assert result["within_approved_range"] is False
    assert result["evidence_status"] == "CONFLICTING"


def test_no_historical_trials(db):
    db.execute("DELETE FROM formulation_trials")

    result = analyze_formulation_evidence(db, 10, 1, 5.0)

    assert result["historical_trials_count"] == 0
    assert result["evidence_status"] == "NO_EVIDENCE"


def test_impurity_reference_is_returned(db):
    result = analyze_formulation_evidence(db, 10, 1, 5.0)

    assert len(result["impurity_reference_limits"]) == 1
    assert result["impurity_reference_limits"][0]["impurity"] == "Impurity A"


def test_invalid_material_raises_error(db):
    with pytest.raises(ValueError):
        analyze_formulation_evidence(db, 10, 999, 5.0)


def test_negative_percentage_raises_error(db):
    with pytest.raises(ValueError):
        analyze_formulation_evidence(db, 10, 1, -1.0)


def test_does_not_change_callers_row_factory(db):
    """The function must not switch the shared connection to sqlite3.Row."""
    before = db.row_factory
    analyze_formulation_evidence(db, 10, 1, 5.2)

    assert db.row_factory is before
