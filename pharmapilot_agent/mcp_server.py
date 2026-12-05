"""PharmaPilot tools as an MCP server, so Claude Code can be the agent's brain.

Same 15 tools and the same safety rules as the API loop (tools.py does the work):
read/calculate tools are read-only; propose_* tools only save PENDING requests
that a human with the right role must approve. Every call is logged as a step
of one agent run in app.db.

Run it (stdio; Claude Code starts it for you through claude_runner.py):
    python -m pharmapilot_agent.mcp_server

Environment:
    PHARMAPILOT_RUN_ID   attach tool calls to this existing run (set by the runner);
                         if missing, a new run is started on the first tool call.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from pharmapilot_agent import config, store
from pharmapilot_agent.tools import ToolContext, open_factory_readonly, run_tool

logging.basicConfig(level=logging.WARNING)  # stderr only: stdout is the MCP channel
log = logging.getLogger("pharmapilot.mcp")

mcp = MCPServer(
    "pharmapilot",
    version="1.0.0",
    instructions=(
        "Tools of a pharmaceutical factory operations agent. Read/calculate tools never change "
        "anything. propose_* tools save a PENDING request that a human must approve."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
PROPOSAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                           open_world_hint=False)

_ctx: ToolContext | None = None
_calls = 0  # tool calls in this server process (= one run)


def _context() -> ToolContext:
    """Open the databases once per server process and bind it to one run."""
    global _ctx
    if _ctx is None:
        app = store.connect(config.APP_DB)
        factory = open_factory_readonly(config.FACTORY_DB)
        run_id = os.environ.get("PHARMAPILOT_RUN_ID")
        if run_id:
            run_id = int(run_id)
            if store.get_run(app, run_id)["status"] != "running":
                raise RuntimeError(f"run {run_id} is not running")  # never write into a finished run
        else:
            run_id = store.start_run(app, "Interactive Claude Code session", "cli")
        _ctx = ToolContext(factory=factory, app=app, run_id=run_id)
    return _ctx


def reset_context() -> None:
    """Close the databases (used by tests and on shutdown)."""
    global _ctx, _calls
    _calls = 0
    if _ctx is not None:
        _ctx.factory.close()
        _ctx.app.close()
        _ctx = None


def _call(name: str, args: dict) -> dict:
    global _calls
    ctx = _context()
    if _calls >= config.MAX_TOOL_CALLS:  # enforced here, not only in the prompt
        store.log_step(ctx.app, ctx.run_id, "error", name, args,
                       {"error": "Not run: tool-call budget reached."}, 0)
        raise ToolError("Not run: tool-call budget reached. Write the final report now.")
    _calls += 1
    t0 = time.monotonic()
    result, is_error = run_tool(name, args, ctx)
    store.log_step(ctx.app, ctx.run_id, "error" if is_error else "tool", name, args, result,
                   int((time.monotonic() - t0) * 1000))
    if is_error:
        raise ToolError(result["error"])
    return result


# Tools are async so they all run on the server's one event-loop thread
# (SQLite connections must stay on the thread that opened them).
# ------------------------------ read / calculate ------------------------------
@mcp.tool(annotations=READ_ONLY)
async def search_catalog(query: str) -> dict:
    """Find products, materials or suppliers by (part of) their name and get their ids."""
    return _call("search_catalog", {"query": query})


@mcp.tool(annotations=READ_ONLY)
async def check_production_readiness(product_id: int, units: int, planned_date: str) -> dict:
    """M1. Bill of materials + FEFO allocation of released, unexpired lots for a planned batch
    (planned_date YYYY-MM-DD). Returns shortages and draft purchase orders. Read-only."""
    return _call("check_production_readiness",
                 {"product_id": product_id, "units": units, "planned_date": planned_date})


@mcp.tool(annotations=READ_ONLY)
async def list_lab_files() -> dict:
    """List the lab files the system knows (file_id, name, whether already processed)."""
    return _call("list_lab_files", {})


@mcp.tool(annotations=READ_ONLY)
async def evaluate_lab_file(file_id: int) -> dict:
    """M2. Check every row of one lab file: missing values, duplicates, HPLC system suitability,
    specification limits (OOS) and the assay out-of-trend rule (OOT). Returns flagged rows."""
    return _call("evaluate_lab_file", {"file_id": file_id})


@mcp.tool(annotations=READ_ONLY)
async def analyze_stability_trend(study_id: int, test_name: str, up_to_month: int | None = None) -> dict:
    """M2. Linear trend of one test of a stability study and the month it would cross its limit.
    test_name is a DB name such as assay, impurity_g, total_impurities."""
    return _call("analyze_stability_trend",
                 {"study_id": study_id, "test_name": test_name, "up_to_month": up_to_month})


@mcp.tool(annotations=READ_ONLY)
async def predict_assay_ml(study_id: int) -> dict:
    """M2. Machine-learning prediction of the next assay value of a study (supporting evidence)."""
    return _call("predict_assay_ml", {"study_id": study_id})


@mcp.tool(annotations=READ_ONLY)
async def check_hplc_run(hplc_run_id: int) -> dict:
    """Check one HPLC run's system suitability (RSD, asymmetry, theoretical plates)."""
    return _call("check_hplc_run", {"hplc_run_id": hplc_run_id})


@mcp.tool(annotations=READ_ONLY)
async def check_formulation_change(product_id: int, material_id: int, proposed_pct: float) -> dict:
    """M3. Compare a proposed excipient percentage with the approved range, past trials and
    impurity limits. Returns SUPPORTIVE / CONFLICTING / NO_EVIDENCE."""
    return _call("check_formulation_change",
                 {"product_id": product_id, "material_id": material_id, "proposed_pct": proposed_pct})


@mcp.tool(annotations=READ_ONLY)
async def get_api_dossier(substance: str) -> dict:
    """M3. Verified public-record snapshot for an active ingredient (currently montelukast sodium)."""
    return _call("get_api_dossier", {"substance": substance})


@mcp.tool(annotations=READ_ONLY)
async def query_factory_db(sql: str) -> dict:
    """Run ONE read-only SQL SELECT on the factory SQLite DB (max 50 rows). Tables: products,
    materials, suppliers, bom, material_lots, production_batches, batch_material_usage,
    specifications, stability_studies, stability_results, hplc_runs, formulation_trials,
    impurity_limits_reference."""
    return _call("query_factory_db", {"sql": sql})


# ------------------------------ proposals (pending only) ------------------------------
@mcp.tool(annotations=PROPOSAL)
async def propose_purchase_order(title: str, material_id: int, material_name: str, quantity: float,
                           unit: str, supplier_id: int | None, supplier_name: str | None,
                           reason: str, rationale: str, evidence: list[str]) -> dict:
    """Propose a purchase order for a material shortage. Saved as PENDING for procurement;
    nothing is ordered by this call."""
    return _call("propose_purchase_order", {
        "title": title, "material_id": material_id, "material_name": material_name,
        "quantity": quantity, "unit": unit, "supplier_id": supplier_id,
        "supplier_name": supplier_name, "reason": reason, "rationale": rationale, "evidence": evidence,
    })


@mcp.tool(annotations=PROPOSAL)
async def propose_qa_alert(title: str, study_id: int, test_name: str, finding: Literal["OOS", "OOT", "TREND"],
                     value: float | None, limit: str, email_to: str, subject: str, body: str,
                     rationale: str, evidence: list[str]) -> dict:
    """Propose an alert e-mail to the QA manager (internal @pharmapilot.local address) about an
    OOS/OOT result or a worrying trend. PENDING until the QA manager approves."""
    return _call("propose_qa_alert", {
        "title": title, "study_id": study_id, "test_name": test_name, "finding": finding,
        "value": value, "limit": limit, "email_to": email_to, "subject": subject, "body": body,
        "rationale": rationale, "evidence": evidence,
    })


@mcp.tool(annotations=PROPOSAL)
async def propose_hplc_retest(title: str, hplc_run_id: int | None, study_id: int, test_name: str,
                        reason: str, rationale: str, evidence: list[str]) -> dict:
    """Propose that QC repeats an analysis whose HPLC run failed or is unknown.
    PENDING until a QC supervisor approves."""
    return _call("propose_hplc_retest", {
        "title": title, "hplc_run_id": hplc_run_id, "study_id": study_id, "test_name": test_name,
        "reason": reason, "rationale": rationale, "evidence": evidence,
    })


@mcp.tool(annotations=PROPOSAL)
async def propose_data_correction(title: str, file: str, row: int, issue: str,
                            rationale: str, evidence: list[str]) -> dict:
    """Ask the lab to fix a data problem in a file (missing value, duplicate row).
    PENDING until a QC supervisor approves."""
    return _call("propose_data_correction", {
        "title": title, "file": file, "row": row, "issue": issue,
        "rationale": rationale, "evidence": evidence,
    })


@mcp.tool(annotations=PROPOSAL)
async def propose_formulation_review(title: str, product_id: int, material_id: int, proposed_pct: float,
                               evidence_status: str, summary: str,
                               rationale: str, evidence: list[str]) -> dict:
    """Propose an R&D review of a formulation change before any trial. PENDING until the R&D lead approves."""
    return _call("propose_formulation_review", {
        "title": title, "product_id": product_id, "material_id": material_id,
        "proposed_pct": proposed_pct, "evidence_status": evidence_status, "summary": summary,
        "rationale": rationale, "evidence": evidence,
    })


if __name__ == "__main__":
    try:
        mcp.run()  # stdio
    finally:
        reset_context()
