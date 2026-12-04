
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


def test_released_but_expired_lot_is_never_allocated(db):
    """Data-entry error case: LOT-01036 says 'released' but expired on 2026-10-27."""
    status, expiry = db.execute(
        "SELECT status, expiry_date FROM material_lots WHERE lot_no = 'LOT-01036'"
    ).fetchone()
    assert (status, expiry) == ("released", "2026-10-27")

    results = allocate_materials_fefo(db, 1, 200_000, "2026-12-10")
    lactose = next(item for item in results if item["material_name"] == "Lactose monohydrate")

    assert "LOT-01036" not in {lot["lot_no"] for lot in lactose["allocations"]}
    assert {"lot_no": "LOT-01036", "reason": "Lot expired by production date"} in lactose["excluded_lots"]


def test_lot_expiring_on_production_day_is_excluded(db):
    """A lot whose expiry equals the planned date is not usable that day."""
    results = allocate_materials_fefo(db, 1, 200_000, "2026-12-10")
    used = {
        lot["lot_no"]
        for item in results
        for lot in item["allocations"]
    }
    expiring_today = {
        row[0]
        for row in db.execute(
            "SELECT lot_no FROM material_lots WHERE expiry_date = '2026-12-10'"
        )
    }

    assert used.isdisjoint(expiring_today)
