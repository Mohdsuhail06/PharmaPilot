"""Tests for the agent brain without calling the real Claude API.

A fake client plays the model's part with scripted answers, so we can check that the
loop runs tools, saves proposals as PENDING, respects the tool budget, records costs,
and that the tools cannot write to the factory database.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from anthropic.types.beta import BetaMessage

from pharmapilot_agent import config, store
from pharmapilot_agent.loop import run_goal
from pharmapilot_agent.offline import ReplayClient, replay_run
from pharmapilot_agent.tools import TOOLS, ToolContext, open_factory_readonly, run_tool

ROOT = Path(__file__).resolve().parent.parent
FACTORY = ROOT / "data" / "pharmapilot.db"
INBOX = ROOT / "data" / "inbox"


def message(content: list[dict], stop: str = "tool_use", n: int = 1) -> dict:
    return {
        "id": f"msg_{n}", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 200,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 500},
    }


def tool_use(name: str, args: dict, i: int) -> dict:
    return {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": args}


class ScriptedClient:
    """Returns the scripted answers in order and remembers every request."""

    def __init__(self, answers: list[dict]):
        self.answers = list(answers)
        self.requests: list[dict] = []
        outer = self

        class _Messages:
            def create(self, **kwargs):
                outer.requests.append(kwargs)
                return BetaMessage.model_validate(outer.answers.pop(0))

        self.beta = type("Beta", (), {"messages": _Messages()})()


@pytest.fixture()
def app_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REPLAY_DIR", tmp_path / "replays")
    return tmp_path / "app.db"


def test_every_tool_schema_is_strict():
    for tool in TOOLS:
        schema = tool["input_schema"]
        assert tool["strict"] is True
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"]), tool["name"]


def test_production_goal_runs_tools_and_proposal_stays_pending(app_db):
    client = ScriptedClient([
        message([tool_use("search_catalog", {"query": "Paracetamol"}, 1)], n=1),
        message([tool_use("check_production_readiness",
                          {"product_id": 4, "units": 200000, "planned_date": "2026-12-01"}, 2)], n=2),
        message([tool_use("propose_purchase_order", {
            "title": "Buy Povidone", "material_id": 33, "material_name": "Povidone", "quantity": 10.0,
            "unit": "kg", "supplier_id": 5, "supplier_name": "Supplier-005 (synthetic)",
            "reason": "Shortage 0.36 kg", "rationale": "Batch cannot start", "evidence": ["shortage 0.36 kg"],
        }, 3)], n=3),
        message([{"type": "text", "text": "Povidone is short; PO proposed."}], stop="end_turn", n=4),
    ])
    result = run_goal("Can we make 200000 Paracetamol 500 mg?", client=client, app_db=app_db, factory_db=FACTORY)

    assert result["status"] == "done"
    assert result["tool_calls"] == 3
    assert len(result["action_ids"]) == 1
    app = store.connect(app_db)
    action = store.get_action(app, result["action_ids"][0])
    assert action["status"] == "pending"                    # nothing executed by the agent
    assert action["required_role"] == "procurement"
    # the readiness tool really found the Povidone shortage
    # messages: [goal, assistant, results1, assistant, results2, ...]
    tool_result = json.loads(client.requests[2]["messages"][4]["content"][0]["content"])
    assert tool_result["ready"] is False
    assert any(m["material_name"] == "Povidone" and m["shortage"] > 0 for m in tool_result["materials"])
    # trace and cost recorded
    run = store.get_run(app, result["run_id"])
    assert [s["name"] for s in run["steps"] if s["kind"] == "tool"] == [
        "search_catalog", "check_production_readiness", "propose_purchase_order"]
    assert result["cost_usd"] == pytest.approx(4 * (1000 * 4 + 200 * 20 + 500 * 0.2) / 1e6)
    assert (config.REPLAY_DIR / f"run_{result['run_id']}.json").is_file()


def test_tool_error_goes_back_to_model_not_crash(app_db):
    client = ScriptedClient([
        message([tool_use("check_hplc_run", {"hplc_run_id": 99999999}, 1)]),
        message([{"type": "text", "text": "Run not found."}], stop="end_turn", n=2),
    ])
    result = run_goal("Check run 99999999", client=client, app_db=app_db, factory_db=FACTORY)
    sent = client.requests[1]["messages"][2]["content"][0]
    assert sent["is_error"] is True and "not found" in sent["content"]
    assert result["status"] == "done"


def test_tool_budget_forces_final_report(app_db, monkeypatch):
    monkeypatch.setattr(config, "MAX_TOOL_CALLS", 2)
    answers = [message([tool_use("search_catalog", {"query": "a"}, i)], n=i) for i in range(1, 3)]
    answers.append(message([{"type": "text", "text": "Report."}], stop="end_turn", n=3))
    client = ScriptedClient(answers)
    result = run_goal("loop forever", client=client, app_db=app_db, factory_db=FACTORY)
    assert result["tool_calls"] == 2
    assert client.requests[-1]["tool_choice"] == {"type": "none"}
    assert client.requests[-1]["messages"][4]["content"][-1]["type"] == "text"


def test_refusal_is_handled(app_db):
    client = ScriptedClient([message([], stop="refusal")])
    result = run_goal("something", client=client, app_db=app_db, factory_db=FACTORY)
    assert result["status"] == "failed"
    assert "declined" in result["final_text"]


def test_request_uses_current_api_shape(app_db):
    client = ScriptedClient([message([{"type": "text", "text": "ok"}], stop="end_turn")])
    run_goal("hi", client=client, app_db=app_db, factory_db=FACTORY)
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["thinking"] == {"type": "adaptive"}
    assert req["output_config"]["effort"] in ("low", "medium", "high")
    assert "budget_tokens" not in json.dumps(req["thinking"])
    assert req["fallbacks"] == "default"


def test_factory_db_is_read_only():
    factory = open_factory_readonly(FACTORY)
    with pytest.raises(sqlite3.OperationalError):
        factory.execute("UPDATE material_lots SET qty = 0")
    ctx = ToolContext(factory=factory, app=None, run_id=0)  # type: ignore[arg-type]
    for sql in ("DELETE FROM material_lots", "SELECT 1; DROP TABLE products", "PRAGMA writable_schema=1"):
        result, is_error = run_tool("query_factory_db", {"sql": sql}, ctx)
        assert is_error, sql
    result, is_error = run_tool("query_factory_db", {"sql": "SELECT count(*) AS n FROM products"}, ctx)
    assert not is_error and result["rows"] == [[25]]


def test_bad_arguments_are_rejected():
    factory = open_factory_readonly(FACTORY)
    ctx = ToolContext(factory=factory, app=None, run_id=0)  # type: ignore[arg-type]
    result, is_error = run_tool("check_hplc_run", {"hplc_run_id": 7844, "extra": 1}, ctx)
    assert is_error and "extra" in result["error"]
    result, is_error = run_tool("no_such_tool", {}, ctx)
    assert is_error


def test_replay_reruns_tools_without_api(app_db, tmp_path):
    recording = tmp_path / "rec.json"
    recording.write_text(json.dumps({"goal": "check run 7844", "file_id": None, "responses": [
        message([tool_use("check_hplc_run", {"hplc_run_id": 7844}, 1)]),
        message([{"type": "text", "text": "SST failed."}], stop="end_turn", n=2),
    ]}), encoding="utf-8")
    result = replay_run(recording, app_db=app_db, factory_db=FACTORY)
    assert result["status"] == "done"
    app = store.connect(app_db)
    steps = store.get_run(app, result["run_id"])["steps"]
    tool_step = next(s for s in steps if s["kind"] == "tool")
    assert tool_step["output"]["status"] == "FAIL"


def test_offline_mode_flags_every_problem_in_lab2(app_db):
    app = store.connect(app_db)
    file_id = store.register_file(app, INBOX / "2026-11-25_hplc_lab2.csv")["file_id"]
    app.close()
    result = run_goal("Check file", file_id=file_id, offline=True, app_db=app_db, factory_db=FACTORY)
    assert result["status"] == "done"
    app = store.connect(app_db)
    types = sorted(store.get_action(app, i)["action_type"] for i in result["action_ids"])
    assert types == ["data_correction", "hplc_retest", "hplc_retest"]
    assert all(store.get_action(app, i)["status"] == "pending" for i in result["action_ids"])


def test_list_lab_files_tool(app_db):
    app = store.connect(app_db)
    store.register_file(app, INBOX / "clean_example.csv")
    ctx = ToolContext(factory=open_factory_readonly(FACTORY), app=app, run_id=0)
    result, is_error = run_tool("list_lab_files", {}, ctx)
    assert not is_error and result["files"][0]["name"] == "clean_example.csv"
    assert "path" not in result["files"][0]


# ---- regressions for the Codex review (task 10) ----------------------------------
def test_parallel_batch_cannot_exceed_tool_budget(app_db, monkeypatch):
    monkeypatch.setattr(config, "MAX_TOOL_CALLS", 2)
    batch = [tool_use("search_catalog", {"query": q}, i) for i, q in enumerate(["a", "b", "c"], 1)]
    client = ScriptedClient([message(batch), message([{"type": "text", "text": "Report."}], stop="end_turn", n=2)])
    result = run_goal("many tools", client=client, app_db=app_db, factory_db=FACTORY)
    assert result["tool_calls"] == 2
    sent = client.requests[1]["messages"][2]["content"]
    paired = [b for b in sent if b["type"] == "tool_result"]
    assert [b["tool_use_id"] for b in paired] == ["toolu_1", "toolu_2", "toolu_3"]   # every call answered
    assert paired[2]["is_error"] is True and "Not run" in paired[2]["content"]
    assert client.requests[1]["tool_choice"] == {"type": "none"}


def test_broken_callback_and_unwritable_replay_dir_still_close_the_run(app_db, monkeypatch, tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    monkeypatch.setattr(config, "REPLAY_DIR", blocker / "replays")

    def explode(event):
        raise RuntimeError("UI crashed")

    client = ScriptedClient([message([{"type": "text", "text": "ok"}], stop="end_turn")])
    result = run_goal("hi", client=client, app_db=app_db, factory_db=FACTORY, on_event=explode)
    assert result["status"] == "done"
    assert store.get_run(store.connect(app_db), result["run_id"])["status"] == "done"


def test_client_failure_never_leaves_run_running(app_db):
    class Broken:
        class beta:
            class messages:
                @staticmethod
                def create(**_):
                    raise RuntimeError("boom")

    result = run_goal("hi", client=Broken(), app_db=app_db, factory_db=FACTORY)
    assert result["status"] == "failed"
    assert store.get_run(store.connect(app_db), result["run_id"])["status"] == "failed"


def test_late_refusal_reports_saved_proposals(app_db):
    client = ScriptedClient([
        message([tool_use("propose_data_correction", {
            "title": "Fix", "file": "f.csv", "row": 3, "issue": "Duplicate row",
            "rationale": "dup", "evidence": ["row 3"]}, 1)]),
        message([], stop="refusal", n=2),
    ])
    result = run_goal("x", client=client, app_db=app_db, factory_db=FACTORY)
    assert result["status"] == "failed"
    assert f"#{result['action_ids'][0]}" in result["final_text"]


def test_external_email_and_duplicate_proposals_are_blocked(app_db):
    app = store.connect(app_db)
    run_id = store.start_run(app, "t", "cli")
    ctx = ToolContext(factory=open_factory_readonly(FACTORY), app=app, run_id=run_id)
    alert = {"title": "OOS", "study_id": 212, "test_name": "assay", "finding": "OOS", "value": 90.3,
             "limit": "92-108", "email_to": "someone@gmail.com", "subject": "s", "body": "b",
             "rationale": "r", "evidence": ["e"]}
    result, is_error = run_tool("propose_qa_alert", alert, ctx)
    assert is_error and "internal" in result["error"]
    alert["email_to"] = "qa.manager@pharmapilot.local"
    first, _ = run_tool("propose_qa_alert", alert, ctx)
    second, _ = run_tool("propose_qa_alert", alert, ctx)
    assert first["action_id"] == second["action_id"]
    assert len(store.list_actions(app)) == 1


def test_expensive_sql_is_aborted():
    ctx = ToolContext(factory=open_factory_readonly(FACTORY), app=None, run_id=0)  # type: ignore[arg-type]
    sql = "SELECT count(*) FROM stability_results a, stability_results b"
    result, is_error = run_tool("query_factory_db", {"sql": sql}, ctx)
    assert is_error and "too expensive" in result["error"]


def test_lab_replay_works_on_an_empty_app_db(app_db, tmp_path):
    import hashlib

    name = "2026-11-25_hplc_lab2.csv"
    digest = hashlib.sha256((INBOX / name).read_bytes()).hexdigest()
    recording = tmp_path / "rec.json"
    recording.write_text(json.dumps({
        "goal": "Check the lab file", "file_id": 99, "file": {"name": name, "sha256": digest},
        "responses": [
            message([tool_use("evaluate_lab_file", {"file_id": 99}, 1)]),
            message([{"type": "text", "text": "Found 3 problems."}], stop="end_turn", n=2),
        ]}), encoding="utf-8")
    result = replay_run(recording, app_db=app_db, factory_db=FACTORY)
    assert result["status"] == "done"
    steps = store.get_run(store.connect(app_db), result["run_id"])["steps"]
    tool_step = next(s for s in steps if s["name"] == "evaluate_lab_file")
    assert tool_step["kind"] == "tool"
    assert tool_step["output"]["summary"] == {"pass": 1, "duplicate": 1, "sst_failed": 1, "sst_unknown": 1}
