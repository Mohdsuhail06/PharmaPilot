"""Tests for the Claude Code runner with a fake `claude` process (no Claude, no cost)."""

from __future__ import annotations

import io
import json

from pharmapilot_agent import claude_runner, config, store
from pharmapilot_agent.loop import run_goal


class FakeProc:
    """Pretends to be `claude -p --output-format stream-json` and records what it was given."""

    def __init__(self, lines: list[str], calls: list, before_exit=None, returncode=0):
        self.stdout = io.StringIO("\n".join(lines) + "\n")
        self.stdin = io.StringIO()
        self.stdin.close = lambda: calls.append({"stdin": self.stdin.getvalue()})
        self.stderr = None
        self.pid = None
        self.returncode = returncode
        self._before_exit = before_exit
        self.calls = calls

    def wait(self, timeout=None):
        if self._before_exit:
            self._before_exit()
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        pass


def fake_popen(lines, calls, before_exit=None, returncode=0):
    def popen(cmd, **kwargs):
        calls.append({"cmd": cmd, **kwargs})
        return FakeProc(lines, calls, before_exit, returncode)
    return popen


def events(tool_names=("check_hplc_run",), result="Run 7844 failed SST.", is_error=False, cost=0.05):
    lines = [json.dumps({"type": "system", "subtype": "init"}), "a non-JSON warning line"]
    for name in tool_names:
        lines.append(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": f"mcp__pharmapilot__{name}", "input": {"hplc_run_id": 7844}}]}}))
    lines.append(json.dumps({"type": "result", "subtype": "success", "is_error": is_error, "result": result,
                             "total_cost_usd": cost,
                             "usage": {"input_tokens": 10, "output_tokens": 300,
                                       "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 9000}}))
    return lines


def test_command_is_locked_down(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    cmd = claude_runner.build_command(tmp_path / "mcp.json")
    assert "goal" not in cmd                                         # the goal goes on stdin
    joined = " ".join(cmd)
    assert cmd[cmd.index("--tools") + 1] == ""                       # no shell / file / web tools
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__pharmapilot"
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert "PharmaPilot" in cmd[cmd.index("--system-prompt") + 1]
    assert "bypassPermissions" not in joined
    env = claude_runner.isolated_env()
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1" and "ANTHROPIC_API_KEY" not in env


def test_mcp_config_binds_the_run(tmp_path):
    cfg = claude_runner.mcp_config(7, tmp_path / "app.db", tmp_path / "f.db")["mcpServers"]["pharmapilot"]
    assert cfg["args"] == ["-m", "pharmapilot_agent.mcp_server"]
    assert cfg["env"]["PHARMAPILOT_RUN_ID"] == "7"


def test_successful_run_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    app_db = tmp_path / "app.db"
    calls: list = []
    seen: list = []
    result = claude_runner.run_goal_claude_code(
        "check run 7844", app_db=app_db, on_event=seen.append, popen=fake_popen(events(), calls))
    assert result["status"] == "done" and result["tool_calls"] == 1
    assert result["cost_usd"] == 0.05 and result["usage"]["output_tokens"] == 300
    assert any(e["type"] == "tool_call" and e["name"] == "check_hplc_run" for e in seen)
    run = store.get_run(store.connect(app_db), result["run_id"])
    assert run["status"] == "done" and "7844" in run["final_text"]
    # the MCP config written for the child process points at this run
    assert calls[0]["env"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert calls[1]["stdin"] == "check run 7844"


def test_proposals_made_by_the_mcp_server_are_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    app_db = tmp_path / "app.db"

    def server_saves_a_proposal():
        conn = store.connect(app_db)
        run_id = conn.execute("SELECT max(id) FROM runs").fetchone()[0]
        store.propose_action(conn, run_id, "data_correction", "Fix", {"file": "f.csv", "row": 3,
                             "issue": "Duplicate"}, "dup", ["row 3"])
        conn.close()

    result = claude_runner.run_goal_claude_code(
        "check file", app_db=app_db, popen=fake_popen(events(()), [], server_saves_a_proposal))
    assert len(result["action_ids"]) == 1


def test_error_result_and_missing_result_fail_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    app_db = tmp_path / "app.db"
    r1 = claude_runner.run_goal_claude_code("x", app_db=app_db,
                                            popen=fake_popen(events(result="", is_error=True), []))
    r2 = claude_runner.run_goal_claude_code("x", app_db=app_db, popen=fake_popen(["not json"], []))
    assert r1["status"] == "failed" and r2["status"] == "failed"
    conn = store.connect(app_db)
    assert {store.get_run(conn, r["run_id"])["status"] for r in (r1, r2)} == {"failed"}


def test_missing_claude_binary_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "")
    monkeypatch.setattr(claude_runner.shutil, "which", lambda name: None)
    result = claude_runner.run_goal_claude_code("x", app_db=tmp_path / "app.db")
    assert result["status"] == "failed" and "not found" in result["final_text"]


def test_run_goal_uses_claude_code_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BRAIN", "claude_code")
    seen = {}

    def fake(goal, source, file_id, **kwargs):
        seen["goal"] = goal
        return {"run_id": 1, "status": "done"}

    monkeypatch.setattr(claude_runner, "run_goal_claude_code", fake)
    assert run_goal("hello", app_db=tmp_path / "a.db")["status"] == "done"
    assert seen["goal"] == "hello"


def test_env_drops_keys_gateways_and_provider_switches(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.setenv(name, "x")
    env = claude_runner.isolated_env()
    assert not any(k.startswith("ANTHROPIC_") for k in env) and "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1" and "PATH" in env


def test_batch_wrapper_is_refused(monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "C:/tools/claude.cmd")
    try:
        claude_runner.claude_executable()
    except FileNotFoundError as exc:
        assert "batch" in str(exc)
    else:
        raise AssertionError("a .cmd wrapper must be refused")


def test_broken_json_line_does_not_crash_the_run(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    lines = ["{not json", '{"type": "assistant", "message": {"content": ["odd"]}}'] + events()
    result = claude_runner.run_goal_claude_code("x", app_db=tmp_path / "app.db", popen=fake_popen(lines, []))
    assert result["status"] == "done"


def test_nonzero_exit_after_a_result_is_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    result = claude_runner.run_goal_claude_code("x", app_db=tmp_path / "app.db",
                                                popen=fake_popen(events(), [], returncode=1))
    assert result["status"] == "failed"


def test_reused_proposal_from_an_older_run_is_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("PHARMAPILOT_CLAUDE_BIN", "claude")
    app_db = tmp_path / "app.db"
    payload = {"file": "f.csv", "row": 3, "issue": "Duplicate"}
    conn = store.connect(app_db)
    old_id = store.propose_action(conn, store.start_run(conn, "old", "cli"), "data_correction", "Fix",
                                  payload, "dup", ["row 3"])
    conn.close()

    def server_returns_the_old_proposal():
        c = store.connect(app_db)
        run_id = c.execute("SELECT max(id) FROM runs").fetchone()[0]
        store.log_step(c, run_id, "tool", "propose_data_correction", payload, {"action_id": old_id}, 1)
        c.close()

    result = claude_runner.run_goal_claude_code(
        "x", app_db=app_db, popen=fake_popen(events(()), [], server_returns_the_old_proposal))
    assert result["action_ids"] == [old_id]


def test_unknown_brain_is_rejected_and_client_means_api(tmp_path, monkeypatch):
    import pytest
    with pytest.raises(ValueError):
        run_goal("x", brain="claud_code", app_db=tmp_path / "a.db")
    called = []
    monkeypatch.setattr(claude_runner, "run_goal_claude_code", lambda *a, **k: called.append(1))

    class Broken:
        class beta:
            class messages:
                @staticmethod
                def create(**kwargs):
                    raise RuntimeError("fake client used")

    result = run_goal("x", brain="claude_code", client=Broken(), app_db=tmp_path / "a.db",
                      record=False)
    assert not called and "fake client used" in result["final_text"]
