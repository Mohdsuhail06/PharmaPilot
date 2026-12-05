"""The agent's tools: JSON schemas Claude sees + the Python that runs them.

Rules that keep the agent safe:
- Every calculation is deterministic Python (P3 functions), never the LLM.
- The factory database is opened READ-ONLY.
- The agent can only *propose* actions. Proposals go to app.db as `pending`
  and run only after a human with the right role approves (store.py).
- Lab files are referenced by `file_id` from app.db, never by a raw path.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from pharmapilot_agent import config, store
from pharmapilot_agent.evaluate import evaluate_lab_file
from pharmapilot_tools import m3_evidence, production, stability


@dataclass
class ToolContext:
    """What a tool call may touch during one agent run."""

    factory: sqlite3.Connection          # read-only factory DB
    app: sqlite3.Connection              # approvals / runs DB
    run_id: int
    proposed_action_ids: list[int] = field(default_factory=list)


def open_factory_readonly(path: Path | str = config.FACTORY_DB) -> sqlite3.Connection:
    """Open the factory DB so that any write raises an error."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    return conn


# --------------------------------------------------------------------------- #
# Schema helpers (strict tool use: every property required, no extras)
# --------------------------------------------------------------------------- #
def _obj(props: dict[str, dict]) -> dict:
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


INT = {"type": "integer"}
NUM = {"type": "number"}
STR = {"type": "string"}
NULL_INT = {"type": ["integer", "null"]}
NULL_STR = {"type": ["string", "null"]}
EVIDENCE = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Short facts from tool results that justify this action (numbers, ids, limits).",
}


TOOLS: list[dict] = [
    {
        "name": "search_catalog",
        "description": (
            "Find products, materials or suppliers by (part of) their name and get their ids. "
            "Use it first when the user names a product or material instead of giving an id."
        ),
        "input_schema": _obj({"query": {**STR, "description": "Name or part of a name, e.g. 'paracetamol'."}}),
    },
    {
        "name": "check_production_readiness",
        "description": (
            "M1. For a production plan (product + number of units + planned date) compute the bill of "
            "materials, allocate released, unexpired lots by FEFO, and return shortages with draft "
            "purchase orders (quantity = max(shortage, min order qty), suggested supplier). "
            "Read-only: it never reserves stock or orders anything."
        ),
        "input_schema": _obj({
            "product_id": INT,
            "units": {**INT, "description": "Number of tablets/units to produce."},
            "planned_date": {**STR, "description": "YYYY-MM-DD. Lots expiring before this date are excluded."},
        }),
    },
    {
        "name": "list_lab_files",
        "description": "List the lab files the system knows (file_id, name, whether already processed).",
        "input_schema": _obj({}),
    },
    {
        "name": "evaluate_lab_file",
        "description": (
            "M2. Read one lab results file (xlsx/csv) by file_id and check every row against the factory "
            "DB: missing values, duplicate rows, HPLC system suitability (SST), specification limits (OOS) "
            "and the assay trend rule (OOT = assay down >= 4 points from month 0 while still in spec). "
            "Returns a summary plus every row that is not a plain pass."
        ),
        "input_schema": _obj({"file_id": INT}),
    },
    {
        "name": "analyze_stability_trend",
        "description": (
            "M2. Fit a linear trend for one test of one stability study and project the month the result "
            "would cross its specification limit. Use up_to_month to look at the study as it was at that month."
        ),
        "input_schema": _obj({
            "study_id": INT,
            "test_name": {**STR, "description": "DB test name, e.g. assay, impurity_g, total_impurities."},
            "up_to_month": {**NULL_INT, "description": "Only use time points <= this month, or null for all."},
        }),
    },
    {
        "name": "predict_assay_ml",
        "description": (
            "M2. Machine-learning prediction of the NEXT assay value of a study (model trained on other "
            "studies, evaluated on held-out studies). Supporting evidence only; slower than the trend tool."
        ),
        "input_schema": _obj({"study_id": INT}),
    },
    {
        "name": "check_hplc_run",
        "description": "Check one HPLC run's system suitability: RSD <= 2.0%, asymmetry <= 2.0, plates >= 1300 (>= 2000 related substances).",
        "input_schema": _obj({"hplc_run_id": INT}),
    },
    {
        "name": "check_formulation_change",
        "description": (
            "M3. Compare a proposed excipient percentage for a product with the approved BOM range, past "
            "formulation trials and impurity reference limits. Returns SUPPORTIVE / CONFLICTING / NO_EVIDENCE."
        ),
        "input_schema": _obj({"product_id": INT, "material_id": INT, "proposed_pct": NUM}),
    },
    {
        "name": "get_api_dossier",
        "description": (
            "M3. Verified public-record snapshot for an active ingredient (originator, patents, generic "
            "approvals, pharmacopoeia impurity limits, what is NOT available). Currently: montelukast sodium."
        ),
        "input_schema": _obj({"substance": STR}),
    },
    {
        "name": "query_factory_db",
        "description": (
            "Run ONE read-only SQL SELECT on the factory DB (SQLite) for questions the other tools do not "
            "cover. Max 50 rows returned. Tables: products, materials, suppliers, bom, material_lots, "
            "production_batches, batch_material_usage, specifications, stability_studies, stability_results, "
            "hplc_runs, formulation_trials, impurity_limits_reference."
        ),
        "input_schema": _obj({"sql": STR}),
    },
    # ---- proposals: the ONLY way the agent can cause anything to happen ----
    {
        "name": "propose_purchase_order",
        "description": (
            "Propose a purchase order for a material shortage. Creates a PENDING request that procurement "
            "must approve; nothing is ordered by this call."
        ),
        "input_schema": _obj({
            "title": STR, "material_id": INT, "material_name": STR, "quantity": NUM, "unit": STR,
            "supplier_id": NULL_INT, "supplier_name": NULL_STR, "reason": STR,
            "rationale": STR, "evidence": EVIDENCE,
        }),
    },
    {
        "name": "propose_qa_alert",
        "description": (
            "Propose an alert e-mail to the QA manager about an OOS/OOT result or a worrying trend. "
            "PENDING until the QA manager approves; write the e-mail subject and body in clear English."
        ),
        "input_schema": _obj({
            "title": STR, "study_id": INT, "test_name": STR,
            "finding": {"type": "string", "enum": ["OOS", "OOT", "TREND"]},
            "value": {"type": ["number", "null"]}, "limit": STR,
            "email_to": STR, "subject": STR, "body": STR,
            "rationale": STR, "evidence": EVIDENCE,
        }),
    },
    {
        "name": "propose_hplc_retest",
        "description": "Propose that QC repeats an analysis because its HPLC run failed or is unknown. PENDING until a QC supervisor approves.",
        "input_schema": _obj({
            "title": STR, "hplc_run_id": NULL_INT, "study_id": INT, "test_name": STR, "reason": STR,
            "rationale": STR, "evidence": EVIDENCE,
        }),
    },
    {
        "name": "propose_data_correction",
        "description": "Ask the lab to fix a data problem in a file (missing value, duplicate row). PENDING until a QC supervisor approves.",
        "input_schema": _obj({
            "title": STR, "file": STR, "row": INT, "issue": STR,
            "rationale": STR, "evidence": EVIDENCE,
        }),
    },
    {
        "name": "propose_formulation_review",
        "description": "Propose an R&D review of a formulation change before any trial. PENDING until the R&D lead approves.",
        "input_schema": _obj({
            "title": STR, "product_id": INT, "material_id": INT, "proposed_pct": NUM,
            "evidence_status": STR, "summary": STR,
            "rationale": STR, "evidence": EVIDENCE,
        }),
    },
]

for _tool in TOOLS:
    _tool["strict"] = True

TOOL_NAMES = {t["name"] for t in TOOLS}


# --------------------------------------------------------------------------- #
# Implementations
# --------------------------------------------------------------------------- #
def _search_catalog(ctx: ToolContext, query: str) -> dict:
    like = f"%{query.strip()}%"
    db = ctx.factory
    products = db.execute(
        "SELECT product_id, name, strength_mg, dosage_form FROM products WHERE name LIKE ? LIMIT 10", (like,)
    ).fetchall()
    materials = db.execute(
        "SELECT material_id, name, type, unit FROM materials WHERE name LIKE ? LIMIT 10", (like,)
    ).fetchall()
    suppliers = db.execute(
        "SELECT supplier_id, name, country FROM suppliers WHERE name LIKE ? LIMIT 10", (like,)
    ).fetchall()
    return {
        "products": [dict(zip(("product_id", "name", "strength_mg", "dosage_form"), r)) for r in products],
        "materials": [dict(zip(("material_id", "name", "type", "unit"), r)) for r in materials],
        "suppliers": [dict(zip(("supplier_id", "name", "country"), r)) for r in suppliers],
    }


def _summarize_exclusions(excluded: list[dict]) -> dict:
    reasons: dict[str, int] = {}
    for lot in excluded:
        reasons[lot["reason"]] = reasons.get(lot["reason"], 0) + 1
    return reasons


def _check_production_readiness(ctx: ToolContext, product_id: int, units: int, planned_date: str) -> dict:
    allocation = production.allocate_materials_fefo(ctx.factory, product_id, units, planned_date)
    drafts = production.create_purchase_order_draft(ctx.factory, allocation)
    product = ctx.factory.execute(
        "SELECT name, strength_mg FROM products WHERE product_id = ?", (product_id,)
    ).fetchone()
    materials = []
    for m in allocation:
        materials.append({
            "material_id": m["material_id"],
            "material_name": m["material_name"],
            "unit": m["unit"],
            "needed": m["needed"],
            "allocated": m["allocated"],
            "shortage": m["shortage"],
            "lots_used": m["allocations"],
            "excluded_lots_by_reason": _summarize_exclusions(m["excluded_lots"]),
        })
    return {
        "product": {"product_id": product_id, "name": product[0], "strength_mg": product[1]} if product else None,
        "units": units,
        "planned_date": planned_date,
        "ready": all(m["shortage"] == 0 for m in allocation),
        "materials": materials,
        "purchase_order_drafts": drafts,
    }


def _list_lab_files(ctx: ToolContext) -> dict:
    return {"files": store.list_files(ctx.app)}


def _evaluate_lab_file(ctx: ToolContext, file_id: int) -> dict:
    path = store.file_path_for(ctx.app, file_id)
    if path is None:
        raise ValueError(f"Unknown file_id {file_id}. Use list_lab_files.")
    result = evaluate_lab_file(ctx.factory, path)
    flagged = [f for f in result["findings"] if f["status"] != "pass"]
    return {
        "file": result["file"],
        "rows_read": result["rows_read"],
        "summary": result["summary"],
        "flagged_rows": flagged,
        "warnings": result["warnings"],
    }


def _analyze_stability_trend(ctx: ToolContext, study_id: int, test_name: str, up_to_month: int | None) -> dict:
    return stability.analyze_study_trend(ctx.factory, study_id, test_name, up_to_month=up_to_month)


@lru_cache(maxsize=2)
def _trained_model(db_path: str) -> dict:
    """Train once per process (about 6 s) instead of on every call."""
    from pharmapilot_tools.stability_ml import train_and_evaluate_stability_models

    return train_and_evaluate_stability_models(db_path)


def _predict_assay_ml(ctx: ToolContext, study_id: int) -> dict:
    from pharmapilot_tools.stability_ml import predict_next_assay

    db_path = ctx.factory.execute("PRAGMA database_list").fetchone()[2]
    model = _trained_model(db_path)
    prediction = predict_next_assay(db_path=db_path, study_id=study_id, trained_model=model["model"])
    return {
        "prediction": prediction,
        "best_model": model["best_model_name"],
        "metrics_on_held_out_studies": model["metrics"].to_dict(orient="records"),
    }


def _check_hplc_run(ctx: ToolContext, hplc_run_id: int) -> dict:
    return stability.validate_hplc_sst(ctx.factory, hplc_run_id)


def _check_formulation_change(ctx: ToolContext, product_id: int, material_id: int, proposed_pct: float) -> dict:
    return m3_evidence.analyze_formulation_evidence(ctx.factory, product_id, material_id, proposed_pct)


def _get_api_dossier(ctx: ToolContext, substance: str) -> dict:
    slug = re.sub(r"[^a-z0-9]+", "_", substance.lower()).strip("_")
    candidates = [slug, f"{slug}_sodium"]
    for name in candidates:
        path = config.SNAPSHOT_DIR / f"{name}.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    available = sorted(p.stem for p in config.SNAPSHOT_DIR.glob("*.json"))
    return {"found": False, "available_snapshots": available,
            "note": "No verified snapshot for this substance. Do not guess regulatory facts."}


_SELECT_ONLY = re.compile(r"^\s*(with|select)\b", re.IGNORECASE)


def _query_factory_db(ctx: ToolContext, sql: str) -> dict:
    statement = sql.strip().rstrip(";")
    if ";" in statement or not _SELECT_ONLY.match(statement):
        raise ValueError("Only one SELECT (or WITH ... SELECT) statement is allowed.")
    steps = {"n": 0}

    def guard() -> int:  # called every 1000 SQLite steps; non-zero aborts the query
        steps["n"] += 1000
        return 1 if steps["n"] > config.SQL_MAX_STEPS else 0

    ctx.factory.set_progress_handler(guard, 1000)
    try:
        cursor = ctx.factory.execute(statement)  # connection is read-only (mode=ro + query_only)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchmany(51)
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc):
            raise ValueError("Query too expensive; add filters or use a specific tool.") from exc
        raise
    finally:
        ctx.factory.set_progress_handler(None, 0)
    cells = [[v[:300] + "..." if isinstance(v, str) and len(v) > 300 else v for v in r] for r in rows[:50]]
    return {"columns": columns, "rows": cells, "truncated": len(rows) > 50}


def _proposal(action_type: str, payload_keys: tuple[str, ...]) -> Callable[..., dict]:
    def run(ctx: ToolContext, **kwargs: Any) -> dict:
        payload = {k: kwargs[k] for k in payload_keys}
        action_id = store.propose_action(
            ctx.app, ctx.run_id, action_type, kwargs["title"], payload,
            kwargs["rationale"], kwargs["evidence"],
        )
        ctx.proposed_action_ids.append(action_id)
        action = store.get_action(ctx.app, action_id)
        return {
            "action_id": action_id,
            "status": action["status"],
            "needs_approval_from": action["required_role"],
            "note": "Saved as PENDING. Nothing happens until a human with this role approves it.",
        }

    return run


HANDLERS: dict[str, Callable[..., dict]] = {
    "search_catalog": _search_catalog,
    "check_production_readiness": _check_production_readiness,
    "list_lab_files": _list_lab_files,
    "evaluate_lab_file": _evaluate_lab_file,
    "analyze_stability_trend": _analyze_stability_trend,
    "predict_assay_ml": _predict_assay_ml,
    "check_hplc_run": _check_hplc_run,
    "check_formulation_change": _check_formulation_change,
    "get_api_dossier": _get_api_dossier,
    "query_factory_db": _query_factory_db,
    "propose_purchase_order": _proposal(
        "purchase_order",
        ("material_id", "material_name", "quantity", "unit", "supplier_id", "supplier_name", "reason"),
    ),
    "propose_qa_alert": _proposal(
        "qa_alert", ("study_id", "test_name", "finding", "value", "limit", "email_to", "subject", "body"),
    ),
    "propose_hplc_retest": _proposal("hplc_retest", ("hplc_run_id", "study_id", "test_name", "reason")),
    "propose_data_correction": _proposal("data_correction", ("file", "row", "issue")),
    "propose_formulation_review": _proposal(
        "formulation_review", ("product_id", "material_id", "proposed_pct", "evidence_status", "summary"),
    ),
}

assert set(HANDLERS) == TOOL_NAMES, "every tool schema needs a handler"


def _validate(name: str, args: Any) -> None:
    """Check the model's input against our schema (defence in depth on top of strict mode)."""
    schema = next(t["input_schema"] for t in TOOLS if t["name"] == name)
    if not isinstance(args, dict):
        raise ValueError("tool input must be a JSON object")
    missing = [k for k in schema["required"] if k not in args]
    extra = [k for k in args if k not in schema["properties"]]
    if missing or extra:
        raise ValueError(f"bad arguments: missing={missing} extra={extra}")


def run_tool(name: str, args: dict, ctx: ToolContext) -> tuple[dict, bool]:
    """Run one tool. Returns (result, is_error). Errors are returned, never raised,
    so the model can read them and correct itself."""
    if name not in HANDLERS:
        return {"error": f"Unknown tool {name}"}, True
    try:
        _validate(name, args)
        return HANDLERS[name](ctx, **args), False
    except Exception as exc:  # noqa: BLE001 - report any tool failure back to the model
        return {"error": f"{type(exc).__name__}: {exc}"}, True


def to_json(result: Any) -> str:
    """Serialize a tool result compactly for the model, capped in size."""
    text = json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(text) > config.TOOL_RESULT_MAX_CHARS:
        return json.dumps({"truncated": True, "note": "Result too large; narrow the request.",
                           "partial": text[: config.TOOL_RESULT_MAX_CHARS]}, ensure_ascii=False)
    return text
