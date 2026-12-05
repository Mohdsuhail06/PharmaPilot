"""Run a goal with Claude Code as the brain (uses the signed-in Claude plan, no API key).

    from pharmapilot_agent.claude_runner import run_goal_claude_code
    result = run_goal_claude_code("Can we make 200000 Paracetamol 500 mg on 2026-12-01?")

How it works:
1. A run is created in app.db.
2. `claude -p` starts in headless mode (the goal is sent on stdin) with ONLY our MCP server (`--strict-mcp-config`),
   no built-in tools (`--tools ""`: no shell, no file editing, no web), our system
   prompt, and permission to call only `mcp__pharmapilot__*` tools.
3. The MCP server logs every tool call into that run; proposals are saved PENDING.
4. The final report, token usage and the equivalent API cost are saved on the run.

Same return shape as loop.run_goal, so the UI (P4) and the daily job do not care
which brain is used.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from pharmapilot_agent import config, store
from pharmapilot_agent.loop import _safe_emit, build_goal_text
from pharmapilot_agent.prompts import SYSTEM_PROMPT

MCP_NAME = "pharmapilot"
ALLOWED_TOOLS = f"mcp__{MCP_NAME}"


def claude_executable() -> str:
    found = os.environ.get("PHARMAPILOT_CLAUDE_BIN") or shutil.which("claude")
    if not found:
        raise FileNotFoundError("Claude Code (claude) not found. Install it and sign in, or use --offline.")
    if Path(found).suffix.lower() in (".cmd", ".bat"):
        # Windows batch wrappers re-parse arguments through cmd.exe: never use them.
        raise FileNotFoundError(f"Refusing to start Claude Code through a batch wrapper: {found}")
    return found


def mcp_config(run_id: int, app_db: Path, factory_db: Path) -> dict:
    """MCP config that starts our server with this run's id and database paths."""
    return {
        "mcpServers": {
            MCP_NAME: {
                "type": "stdio",
                "command": sys.executable,
                "args": ["-m", "pharmapilot_agent.mcp_server"],
                "env": {
                    "PHARMAPILOT_RUN_ID": str(run_id),
                    "PHARMAPILOT_APP_DB": str(app_db),
                    "PHARMAPILOT_FACTORY_DB": str(factory_db),
                    "PYTHONPATH": str(config.ROOT),
                    "PYTHONIOENCODING": "utf-8",
                },
            }
        }
    }


# Variables that would send the agent to another backend or another account.
_REROUTING_VARS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")


def isolated_env() -> dict:
    """Environment for `claude -p`: the signed-in Claude plan only. The person's own
    CLAUDE.md files and auto-memory must not leak into the factory agent, and no API
    key, token, gateway URL or cloud-provider switch may reroute or bill the run."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ANTHROPIC_") and k not in _REROUTING_VARS}
    env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def build_command(config_path: Path) -> list[str]:
    """The goal itself is NOT in the command line: it goes on stdin (no length or
    quoting limits, and it is not visible in the process list)."""
    return [
        claude_executable(), "-p",
        "--output-format", "stream-json", "--verbose",
        "--mcp-config", str(config_path), "--strict-mcp-config",
        "--tools", "",                       # no built-in tools at all
        "--allowedTools", ALLOWED_TOOLS,     # only our MCP tools, no prompts
        "--permission-mode", "dontAsk",
        "--system-prompt", SYSTEM_PROMPT,
        "--model", config.MODEL,
        "--effort", config.EFFORT,
        "--setting-sources", "project",      # skip the user's personal settings, hooks and plugins
        "--no-session-persistence",
    ]


def _usage_from(result_event: dict) -> dict:
    usage = result_event.get("usage") or {}
    return {key: int(usage.get(key) or 0) for key in
            ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}


def _kill_tree(proc: Any) -> None:
    """Stop claude AND the MCP server it started (Windows kill() only stops the parent)."""
    try:
        if os.name == "nt" and getattr(proc, "pid", None):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            proc.kill()
    except Exception:  # noqa: BLE001 - best effort; the run is finalized anyway
        pass


def _action_ids(app, run_id: int) -> list[int]:
    """Proposals of this run: new ones, plus older identical ones the dedupe returned."""
    ids = {row["id"] for row in app.execute("SELECT id FROM actions WHERE run_id=?", (run_id,))}
    for row in app.execute("SELECT output FROM steps WHERE run_id=? AND kind='tool' AND name LIKE 'propose_%'",
                           (run_id,)):
        try:
            ids.add(int(json.loads(row["output"])["action_id"]))
        except (TypeError, ValueError, KeyError):
            pass
    return sorted(ids)


def run_goal_claude_code(
    goal: str,
    source: str = "ui",
    file_id: int | None = None,
    *,
    app_db: Path | str | None = None,
    factory_db: Path | str | None = None,
    on_event: Callable[[dict], None] | None = None,
    timeout_seconds: int | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> dict:
    """Run one goal through Claude Code. Never raises: problems end the run as failed."""
    emit = _safe_emit(on_event)
    app_db = Path(app_db or config.APP_DB).resolve()
    factory_db = Path(factory_db or config.FACTORY_DB).resolve()
    timeout_seconds = timeout_seconds or config.DEADLINE_SECONDS
    started = time.monotonic()

    workdir = Path(tempfile.mkdtemp(prefix="pharmapilot_"))  # empty cwd: no project files or CLAUDE.md
    app = store.connect(app_db)
    status, final_text, usage, cost, tool_calls, action_ids = "failed", "", {}, 0.0, 0, []
    run_id = None
    proc = None
    timed_out = threading.Event()
    try:
        run_id = store.start_run(app, goal, source, file_id)
        emit({"type": "run_started", "run_id": run_id, "goal": goal, "brain": "claude_code"})
        config_path = workdir / "mcp.json"
        config_path.write_text(json.dumps(mcp_config(run_id, app_db, factory_db)), encoding="utf-8")
        cmd = build_command(config_path)

        proc = popen(cmd, cwd=workdir, env=isolated_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")

        def on_timeout() -> None:
            timed_out.set()
            _kill_tree(proc)

        timer = threading.Timer(timeout_seconds, on_timeout)
        timer.start()
        result_event: dict | None = None
        other_output: list[str] = []
        try:
            proc.stdin.write(build_goal_text(goal, file_id))
            proc.stdin.close()
            for line in proc.stdout:
                line = line.strip()
                try:
                    event = json.loads(line) if line.startswith("{") else None
                except ValueError:
                    event = None
                if not isinstance(event, dict):
                    if line:
                        other_output = (other_output + [line[:500]])[-10:]
                    continue
                if event.get("type") == "assistant":
                    for block in (event.get("message") or {}).get("content") or []:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "tool_use":
                            tool_calls += 1
                            emit({"type": "tool_call", "name": str(block.get("name", "")).split("__")[-1],
                                  "input": block.get("input", {})})
                        elif block.get("type") == "text" and str(block.get("text", "")).strip():
                            emit({"type": "text", "text": block["text"].strip()})
                elif event.get("type") == "result":
                    result_event = event
            proc.wait(timeout=30)
        finally:
            timer.cancel()
        stderr = "\n".join(other_output)

        if timed_out.is_set():
            status, final_text = "stopped", "Stopped: time limit reached."
        elif result_event is None:
            final_text = f"Claude Code ended without a result (exit {proc.returncode}). {stderr[-400:]}"
        else:
            usage = _usage_from(result_event)
            cost = round(float(result_event.get("total_cost_usd") or 0.0), 5)
            final_text = str(result_event.get("result") or "").strip()
            ok = not result_event.get("is_error") and proc.returncode == 0
            status = "done" if ok else "failed"
            if not ok and not final_text:
                final_text = (f"Claude Code reported an error: {result_event.get('subtype')} "
                              f"(exit {proc.returncode})")
    except FileNotFoundError as exc:
        final_text = str(exc)
    except Exception as exc:  # noqa: BLE001 - a run must always end with a recorded status
        final_text = f"Agent stopped by an internal error: {type(exc).__name__}: {exc}"
    finally:
        if proc is not None and getattr(proc, "poll", lambda: 0)() is None:
            _kill_tree(proc)  # never leave claude or the MCP server running
        try:
            if run_id is not None:
                action_ids = _action_ids(app, run_id)
                if action_ids and status != "done":
                    final_text += ("\n\nProposals already saved and waiting for approval: "
                                   + ", ".join(f"#{i}" for i in action_ids) + ".")
                # cost_usd = what the same tokens would cost on the API; on a Claude plan nothing is billed per run
                store.finish_run(app, run_id, status, final_text, {**usage, "brain": "claude_code"}, cost)
        finally:
            app.close()
            shutil.rmtree(workdir, ignore_errors=True)

    result = {
        "run_id": run_id, "status": status, "final_text": final_text, "action_ids": action_ids,
        "tool_calls": tool_calls, "usage": usage, "cost_usd": cost,
        "seconds": round(time.monotonic() - started, 1), "brain": "claude_code",
    }
    emit({"type": "run_finished", **result})
    return result
