
import sqlite3
from pathlib import Path

import pytest

from pharmapilot_tools.production import (
    calculate_material_requirements,
    allocate_materials_fefo,
    create_purchase_order_draft,
)


DB_PATH = Path(__file__).resolve().parents[1] / "data" / "pharmapilot.db"


@pytest.fixture
def db():
    connection = sqlite3.connect(DB_PATH)
    yield connection
    connection.close()


def test_calculate_material_requirements(db):
    results = calculate_material_requirements(db, 4, 200_000)

    povidone = next(
        item for item in results
        if item["material_name"] == "Povidone"
    )

    assert povidone["needed"] == pytest.approx(0.6)
    assert povidone["unit"] == "kg"


def test_calculate_requirements_rejects_invalid_units(db):
    with pytest.raises(ValueError):
        calculate_material_requirements(db, 4, 0)


def test_fefo_allocation_and_shortage(db):
    results = allocate_materials_fefo(
        db,
        product_id=4,
        units=200_000,
        planned_date="2026-12-10",
    )

    povidone = next(
        item for item in results
        if item["material_name"] == "Povidone"
    )

    assert povidone["needed"] == pytest.approx(0.6)
    assert povidone["allocated"] == pytest.approx(0.24)
    assert povidone["shortage"] == pytest.approx(0.36)


def test_fefo_uses_earliest_expiry_first(db):
    results = allocate_materials_fefo(
        db,
        product_id=4,
        units=200_000,
        planned_date="2026-12-10",
    )

    povidone = next(
        item for item in results
        if item["material_name"] == "Povidone"
    )

    allocations = povidone["allocations"]

    expiry_dates = [
        lot["expiry_date"] for lot in allocations
    ]

    assert expiry_dates == sorted(expiry_dates)

def test_purchase_order_draft_for_shortage(db):
    allocations = allocate_materials_fefo(
        db, 4, 200_000, "2026-12-10"
    )

    drafts = create_purchase_order_draft(db, allocations)

    povidone = next(
        item for item in drafts
        if item["material_name"] == "Povidone"
    )

    assert povidone["shortage"] == pytest.approx(0.36)
    assert povidone["order_quantity"] == pytest.approx(10)
    assert povidone["status"] == "DRAFT"
    assert povidone["suggested_supplier"] is not None


def test_no_purchase_draft_when_no_shortage(db):
    allocations = allocate_materials_fefo(
        db, 1, 200_000, "2026-12-10"
    )

    drafts = create_purchase_order_draft(db, allocations)

    assert drafts == []
