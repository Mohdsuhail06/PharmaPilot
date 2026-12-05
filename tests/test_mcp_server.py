"""Tests for the MCP server (in-memory client: no subprocess, no Claude, no cost)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp import Client

from pharmapilot_agent import config, mcp_server, store
from pharmapilot_agent.tools import TOOL_NAMES

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def app_db(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    monkeypatch.setattr(config, "APP_DB", path)
    monkeypatch.setattr(config, "FACTORY_DB", ROOT / "data" / "pharmapilot.db")
    conn = store.connect(path)
    run_id = store.start_run(conn, "test goal", "cli")
    conn.close()
    monkeypatch.setenv("PHARMAPILOT_RUN_ID", str(run_id))
    mcp_server.reset_context()
    yield path, run_id
    mcp_server.reset_context()


@pytest.mark.anyio
async def test_server_lists_the_same_15_tools(app_db):
    async with Client(mcp_server.mcp) as client:
        tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == TOOL_NAMES
    read_only = {t.name for t in tools if t.annotations and t.annotations.read_only_hint}
    assert not any(name.startswith("propose_") for name in read_only)
    assert "check_production_readiness" in read_only


@pytest.mark.anyio
async def test_readiness_finds_povidone_shortage_and_logs_step(app_db):
    path, run_id = app_db
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(
            "check_production_readiness", {"product_id": 4, "units": 200000, "planned_date": "2026-12-01"})
    assert not result.is_error
    data = json.loads(result.content[0].text)
    assert data["ready"] is False
    assert data["purchase_order_drafts"][0]["material_name"] == "Povidone"
    steps = store.get_run(store.connect(path), run_id)["steps"]
    assert [s["name"] for s in steps] == ["check_production_readiness"]


@pytest.mark.anyio
async def test_proposal_is_pending_and_attached_to_the_run(app_db):
    path, run_id = app_db
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("propose_hplc_retest", {
            "title": "Retest", "hplc_run_id": 7844, "study_id": 2, "test_name": "assay",
            "reason": "SST failed", "rationale": "asymmetry 2.12 > 2.0", "evidence": ["run 7844"]})
    assert not result.is_error
    conn = store.connect(path)
    actions = store.list_actions(conn)
    assert len(actions) == 1
    assert actions[0]["status"] == "pending" and actions[0]["run_id"] == run_id
    assert actions[0]["required_role"] == "qc_supervisor"


@pytest.mark.anyio
async def test_tool_errors_reach_the_model(app_db):
    async with Client(mcp_server.mcp) as client:
        bad_sql = await client.call_tool("query_factory_db", {"sql": "DELETE FROM products"})
        outside = await client.call_tool("propose_qa_alert", {
            "title": "x", "study_id": 212, "test_name": "assay", "finding": "OOS", "value": 90.3,
            "limit": "92-108", "email_to": "a@gmail.com", "subject": "s", "body": "b",
            "rationale": "r", "evidence": []})
    assert bad_sql.is_error and "SELECT" in bad_sql.content[0].text
    assert outside.is_error and "internal" in outside.content[0].text


@pytest.mark.anyio
async def test_tool_budget_is_enforced_by_the_server(app_db, monkeypatch):
    monkeypatch.setattr(config, "MAX_TOOL_CALLS", 2)
    async with Client(mcp_server.mcp) as client:
        results = [await client.call_tool("list_lab_files", {}) for _ in range(3)]
    assert [r.is_error for r in results] == [False, False, True]
    assert "budget" in results[2].content[0].text


@pytest.mark.anyio
async def test_server_refuses_to_write_into_a_finished_run(app_db):
    path, run_id = app_db
    conn = store.connect(path)
    store.finish_run(conn, run_id, "done", "x", {}, 0.0)
    conn.close()
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("list_lab_files", {})
    assert result.is_error
