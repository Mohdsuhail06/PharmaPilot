"""The agent loop: give Claude a goal, let it call tools, record every step.

    run_goal("Can we make 200,000 Paracetamol 500 mg tablets on 2026-12-01?")

Safety and limits built into the loop:
- at most config.MAX_TOOL_CALLS tool calls, config.MAX_MODEL_TURNS model calls and
  config.DEADLINE_SECONDS per goal. Limits are checked before EVERY tool call; a tool
  the model asked for after a limit gets a "budget exhausted" result instead of running,
  and the next model call is forced to write the report (`tool_choice: none`);
- every model turn and tool call is logged to app.db (the trace the judges can see);
- the run always ends with a status (done / stopped / failed), whatever goes wrong;
- token usage is summed and turned into a cost in USD;
- every live run is recorded to data/replays/ so it can be replayed offline.
"""

from __future__ import annotations

import json
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

import anthropic

from pharmapilot_agent import config, store
from pharmapilot_agent.prompts import SYSTEM_PROMPT
from pharmapilot_agent.tools import TOOLS, ToolContext, open_factory_readonly, run_tool, to_json

EventSink = Callable[[dict], None]

BRAINS = ("claude_code", "api", "offline")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _add_usage(total: dict, usage: Any) -> None:
    for key in USAGE_KEYS:
        total[key] = total.get(key, 0) + (getattr(usage, key, 0) or 0)


def _text_of(content: list) -> str:
    return "\n".join(b.text for b in content if getattr(b, "type", None) == "text").strip()


def build_goal_text(goal: str, file_id: int | None) -> str:
    if file_id is None:
        return goal
    return f"{goal}\n\n(The lab file for this task is file_id={file_id}.)"


def _safe_emit(on_event: EventSink | None) -> EventSink:
    """A broken UI callback must never break or strand a run."""
    def emit(event: dict) -> None:
        if on_event is None:
            return
        try:
            on_event(event)
        except Exception:  # noqa: BLE001
            pass
    return emit


def _file_info(app, file_id: int | None) -> dict | None:
    if file_id is None:
        return None
    row = app.execute("SELECT name, sha256 FROM files WHERE id=?", (file_id,)).fetchone()
    return {"name": row["name"], "sha256": row["sha256"]} if row else None


def run_goal(
    goal: str,
    source: str = "ui",
    file_id: int | None = None,
    *,
    offline: bool = False,
    brain: str | None = None,
    client: Any | None = None,
    app_db: Path | str | None = None,
    factory_db: Path | str | None = None,
    on_event: EventSink | None = None,
    record: bool = True,
) -> dict:
    """Run one goal to completion. Returns run_id, status, final_text, action_ids,
    tool_calls, usage, cost_usd, seconds. Model/tool/API problems never raise: the
    run is closed as failed or stopped and the reason is in final_text.

    brain: "claude_code" (default, config.BRAIN), "api" or "offline". Passing a
    `client` (tests, replays) always uses the API loop below."""
    if offline:
        brain = "offline"
    elif client is not None:
        brain = "api"  # an injected client (tests, replays) always means the API loop
    else:
        brain = brain or config.BRAIN
    if brain not in BRAINS:
        raise ValueError(f"unknown brain {brain!r}; use one of {', '.join(BRAINS)}")
    if brain == "claude_code":
        from pharmapilot_agent.claude_runner import run_goal_claude_code

        return run_goal_claude_code(goal, source, file_id, app_db=app_db, factory_db=factory_db,
                                    on_event=on_event)
    if brain == "offline":
        from pharmapilot_agent.offline import run_goal_offline

        return run_goal_offline(goal, source, file_id, app_db=app_db, factory_db=factory_db, on_event=on_event)

    emit = _safe_emit(on_event)
    started = time.monotonic()
    with closing(store.connect(app_db or config.APP_DB)) as app, \
            closing(open_factory_readonly(factory_db or config.FACTORY_DB)) as factory:
        run_id = store.start_run(app, goal, source, file_id)
        ctx = ToolContext(factory=factory, app=app, run_id=run_id)
        usage: dict = {}
        recorded: list[dict] = []
        tool_calls = 0
        turns = 0
        status, final_text = "failed", ""

        def over_budget() -> str | None:
            if tool_calls >= config.MAX_TOOL_CALLS:
                return "tool-call budget"
            if time.monotonic() - started > config.DEADLINE_SECONDS:
                return "time limit"
            return None

        try:
            emit({"type": "run_started", "run_id": run_id, "goal": goal})
            if client is None:
                client = anthropic.Anthropic(timeout=config.REQUEST_TIMEOUT_SECONDS, max_retries=2)
            messages: list[dict] = [{"role": "user", "content": build_goal_text(goal, file_id)}]

            while True:
                if turns >= config.MAX_MODEL_TURNS:
                    status, final_text = "stopped", "Stopped: too many model turns without a final report."
                    break
                limit = over_budget()
                if limit and turns > 0 and time.monotonic() - started > config.DEADLINE_SECONDS + 60:
                    status, final_text = "stopped", f"Stopped: {limit} exceeded."
                    break
                turns += 1
                t0 = time.monotonic()
                response = client.beta.messages.create(
                    model=config.MODEL,
                    max_tokens=config.MAX_TOKENS,
                    system=SYSTEM_PROMPT,
                    tools=TOOLS,
                    tool_choice={"type": "none"} if limit else {"type": "auto"},
                    thinking={"type": "adaptive"},
                    output_config={"effort": config.EFFORT},
                    cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                    messages=messages,
                )
                _add_usage(usage, response.usage)
                if record:
                    recorded.append(response.model_dump(mode="json"))
                text = _text_of(response.content)
                store.log_step(
                    app, run_id, "model", response.stop_reason or "unknown", {"turn": turns},
                    {"text": text, "stop_reason": response.stop_reason,
                     "usage": {k: getattr(response.usage, k, 0) or 0 for k in USAGE_KEYS}},
                    int((time.monotonic() - t0) * 1000),
                )
                if text:
                    emit({"type": "text", "text": text})

                if response.stop_reason == "refusal":
                    status = "failed"
                    final_text = "The model declined to continue this request."
                    break
                if response.stop_reason == "pause_turn":
                    messages.append({"role": "assistant", "content": response.content})
                    continue

                tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
                if response.stop_reason == "max_tokens":
                    # A cut-off turn may hold a half-written tool call: never run it.
                    status, final_text = "stopped", (text + "\n\n[Stopped: the answer hit the output limit.]").strip()
                    break
                if not tool_uses:
                    status, final_text = "done", text
                    break

                # Run the tools (re-checking limits before EACH one), then return all
                # results in ONE user message, one result per tool_use id.
                messages.append({"role": "assistant", "content": response.content})
                results = []
                for block in tool_uses:
                    limit = over_budget()
                    if limit:
                        result, is_error = {"error": f"Not run: {limit} reached. Write the final report now."}, True
                        store.log_step(app, run_id, "error", block.name, block.input, result, 0)
                    else:
                        tool_calls += 1
                        emit({"type": "tool_call", "name": block.name, "input": block.input})
                        t1 = time.monotonic()
                        result, is_error = run_tool(block.name, block.input, ctx)
                        store.log_step(app, run_id, "error" if is_error else "tool", block.name,
                                       block.input, result, int((time.monotonic() - t1) * 1000))
                        emit({"type": "tool_result", "name": block.name, "result": result, "is_error": is_error})
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": to_json(result),
                        **({"is_error": True} if is_error else {}),
                    })
                if over_budget():
                    results.append({"type": "text",
                                    "text": "Limit reached. Write the final report now from what you have."})
                messages.append({"role": "user", "content": results})

        except anthropic.APIConnectionError as exc:
            final_text = f"Could not reach the Claude API ({exc}). Use offline mode or a recorded replay."
            store.log_step(app, run_id, "error", "api_connection", None, {"error": str(exc)}, 0)
        except anthropic.APIStatusError as exc:
            final_text = f"Claude API error {exc.status_code}: {exc.message}"
            store.log_step(app, run_id, "error", "api_status", None, {"error": final_text}, 0)
        except Exception as exc:  # noqa: BLE001 - a run must always end with a recorded status
            final_text = f"Agent stopped by an internal error: {type(exc).__name__}: {exc}"
            store.log_step(app, run_id, "error", "internal", None, {"error": final_text}, 0)

        if ctx.proposed_action_ids and status != "done":
            final_text += (f"\n\nProposals already saved and waiting for approval: "
                           f"{', '.join('#' + str(i) for i in ctx.proposed_action_ids)}.")
        cost = config.cost_usd(usage)
        store.finish_run(app, run_id, status, final_text, usage, cost)

        if record and recorded:
            try:
                config.REPLAY_DIR.mkdir(parents=True, exist_ok=True)
                (config.REPLAY_DIR / f"run_{run_id}.json").write_text(
                    json.dumps({"goal": goal, "file_id": file_id, "file": _file_info(app, file_id),
                                "responses": recorded}, ensure_ascii=False, indent=1),
                    encoding="utf-8",
                )
            except OSError as exc:
                store.log_step(app, run_id, "error", "save_replay", None, {"error": str(exc)}, 0)

    result = {
        "run_id": run_id,
        "status": status,
        "final_text": final_text,
        "action_ids": ctx.proposed_action_ids,
        "tool_calls": tool_calls,
        "usage": usage,
        "cost_usd": cost,
        "seconds": round(time.monotonic() - started, 1),
    }
    emit({"type": "run_finished", **result})
    return result
