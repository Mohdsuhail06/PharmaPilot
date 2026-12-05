
import sqlite3


def calculate_material_requirements(
    db: sqlite3.Connection,
    product_id: int,
    units: int,
) -> list[dict]:
    """Calculate the required quantity of each material for a production batch."""

    if units <= 0:
        raise ValueError("units must be greater than zero")

    rows = db.execute(
        """
        SELECT
            b.material_id,
            m.name AS material_name,
            m.unit,
            b.qty_mg_per_unit
        FROM bom b
        JOIN materials m USING (material_id)
        WHERE b.product_id = ?
        ORDER BY b.material_id
        """,
        (product_id,),
    ).fetchall()

    if not rows:
        raise ValueError(f"No BOM found for product_id={product_id}")

    requirements = []

    for material_id, name, unit, mg_per_unit in rows:
        if unit == "kg":
            conversion_factor = 1_000_000
        elif unit == "g":
            conversion_factor = 1_000
        else:
            raise ValueError(f"Unsupported unit: {unit}")

        needed = units * mg_per_unit / conversion_factor

        requirements.append({
            "material_id": material_id,
            "material_name": name,
            "unit": unit,
            "needed": needed,
        })

    return requirements

def allocate_materials_fefo(
    db: sqlite3.Connection,
    product_id: int,
    units: int,
    planned_date: str,
) -> list[dict]:
    """Allocate eligible material lots using FEFO."""

    requirements = calculate_material_requirements(db, product_id, units)
    results = []

    for material in requirements:
        material_id = material["material_id"]
        needed = material["needed"]
        unit = material["unit"]

        lots = db.execute(
            """
            SELECT lot_no, qty, unit, received_date, expiry_date, status
            FROM material_lots
            WHERE material_id = ?
            ORDER BY expiry_date ASC, lot_no ASC
            """,
            (material_id,),
        ).fetchall()

        eligible_lots = []
        excluded_lots = []

        for lot_no, qty, lot_unit, received, expiry, status in lots:
            reason = None

            if status != "released":
                reason = f"Status is {status}"
            elif qty <= 0:
                reason = "No available quantity"
            elif received and received > planned_date:
                reason = "Lot not received by production date"
            elif expiry and expiry <= planned_date:
                reason = "Lot expired by production date"
            elif lot_unit != unit:
                reason = "Unit mismatch"

            if reason:
                excluded_lots.append({
                    "lot_no": lot_no,
                    "reason": reason,
                })
            else:
                eligible_lots.append({
                    "lot_no": lot_no,
                    "available": qty,
                    "expiry_date": expiry,
                })

        allocations = []
        remaining = needed

        for lot in eligible_lots:
            if remaining <= 0:
                break

            used = min(remaining, lot["available"])

            allocations.append({
                "lot_no": lot["lot_no"],
                "quantity_used": used,
                "expiry_date": lot["expiry_date"],
            })

            remaining -= used

        results.append({
            "material_id": material["material_id"],
            "material_name": material["material_name"],
            "unit": unit,
            "needed": needed,
            "allocated": needed - remaining,
            "shortage": max(remaining, 0),
            "allocations": allocations,
            "excluded_lots": excluded_lots,
        })

    return results


def create_purchase_order_draft(db, allocation_results):
    """Create purchase order drafts for materials with shortages."""

    purchase_drafts = []

    for item in allocation_results:
        shortage = item["shortage"]

        if shortage <= 0:
            continue

        material_id = item["material_id"]

        material_row = db.execute(
            """
            SELECT name, unit, reorder_level, min_order_qty,
                   std_lead_time_days
            FROM materials
            WHERE material_id = ?
            """,
            (material_id,),
        ).fetchone()

        name, unit, reorder_level, min_order_qty, lead_time = material_row

        order_quantity = max(shortage, min_order_qty)

        supplier = db.execute(
            """
            SELECT DISTINCT
                s.supplier_id,
                s.name,
                s.avg_lead_time_days,
                s.on_time_rate
            FROM material_lots ml
            JOIN suppliers s ON ml.supplier_id = s.supplier_id
            WHERE ml.material_id = ?
            ORDER BY s.on_time_rate DESC,
                     s.avg_lead_time_days ASC
            LIMIT 1
            """,
            (material_id,),
        ).fetchone()

        supplier_details = None

        if supplier:
            supplier_details = {
                "supplier_id": supplier[0],
                "supplier_name": supplier[1],
                "lead_time_days": supplier[2],
                "on_time_rate": supplier[3],
            }

        purchase_drafts.append({
            "material_id": material_id,
            "material_name": name,
            "unit": unit,
            "shortage": shortage,
            "order_quantity": order_quantity,
            "min_order_qty": min_order_qty,
            "reorder_level": reorder_level,
            "standard_lead_time_days": lead_time,
            "suggested_supplier": supplier_details,
            "status": "DRAFT",
        })

    return purchase_drafts


