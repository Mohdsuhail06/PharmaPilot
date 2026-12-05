"""Two ways to run without the Claude API (for a demo with no internet or no key).

1. Replay (`replay_run`): re-send a recorded live run's model answers while the tools run
   for real against the current databases. Shows the true agent behaviour, labelled
   as a replay.
2. Rule-based fallback (`run_goal_offline`): no LLM at all. For a lab file it runs the
   same deterministic checks and proposes one action per problem from fixed templates.
   It is clearly marked "offline rule-based mode" in the run and in the report.

Both still write runs, steps and PENDING actions to app.db, so the approval screen works.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from pharmapilot_agent import config, store
from pharmapilot_agent.tools import ToolContext, open_factory_readonly, run_tool

QA_MAILBOX = "qa.manager@pharmapilot.local"


# --------------------------------------------------------------------------- #
# 1. Replay a recorded live run
# --------------------------------------------------------------------------- #
class _ReplayMessages:
    def __init__(self, responses: list[dict]):
        self._responses = list(responses)

    def create(self, **_: Any):
        from anthropic.types.beta import BetaMessage

        if not self._responses:
            raise RuntimeError("Recording has no more model turns.")
        return BetaMessage.model_validate(self._responses.pop(0))


class ReplayClient:
    """Looks like anthropic.Anthropic() to loop.run_goal, but answers from a recording."""

    def __init__(self, responses: list[dict]):
        self.beta = type("Beta", (), {"messages": _ReplayMessages(responses)})()


def _remap_file_ids(responses: list[dict], old_id: int | None, new_id: int) -> list[dict]:
    """Point recorded tool calls at the file's id in THIS app.db."""
    for response in responses:
        for block in response.get("content", []):
            args = block.get("input") if block.get("type") == "tool_use" else None
            if isinstance(args, dict) and args.get("file_id") == old_id:
                args["file_id"] = new_id
    return responses


def replay_run(recording: Path | str, file_id: int | None = None, **kwargs: Any) -> dict:
    """Replay data/replays/run_<id>.json. Tools run live; model turns come from the file.

    A lab file used by the recording is found again in the inbox by name, checked by its
    SHA-256 and registered in the current app.db, so a replay also works on an empty app.db."""
    from pharmapilot_agent.loop import run_goal

    data = json.loads(Path(recording).read_text(encoding="utf-8"))
    responses = data["responses"]
    old_id = data.get("file_id")
    info = data.get("file")
    if file_id is None and info:
        candidate = config.INBOX / info["name"]
        if not candidate.is_file():
            raise FileNotFoundError(f"Replay needs lab file {info['name']} in {config.INBOX}")
        app = store.connect(kwargs.get("app_db") or config.APP_DB)
        try:
            registered = store.register_file(app, candidate)
        finally:
            app.close()
        if registered["sha256"] != info["sha256"]:
            raise ValueError(f"{info['name']} changed since the recording (different SHA-256).")
        file_id = registered["file_id"]
    if file_id is not None and old_id is not None:
        responses = _remap_file_ids(responses, old_id, file_id)
    return run_goal(
        data["goal"],
        source="replay",
        file_id=file_id,
        client=ReplayClient(responses),
        record=False,
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# 2. Rule-based fallback (no LLM)
# --------------------------------------------------------------------------- #
def _proposal_for(finding: dict, file_name: str) -> tuple[str, dict] | None:
    """Map one flagged lab row to (tool name, arguments) using fixed templates."""
    status = finding["status"]
    where = f"study {finding['study_id']}, month {finding['month']}, {finding['test']}"
    evidence = [f"{file_name} row {finding['row']}: {where}, status {status}"]
    if finding.get("detail"):
        evidence.append(str(finding["detail"]))

    if status in ("oos", "oot"):
        label = status.upper()
        limit = f"{finding.get('limit_min')} - {finding.get('limit_max')}"
        body = (
            f"Automated check of {file_name} found an {label} result.\n"
            f"Study {finding['study_id']} (batch {finding.get('batch_no')}, {finding.get('product_name')}), "
            f"month {finding['month']}, {finding['test']} = {finding['value']} {finding.get('unit') or ''}.\n"
            f"Specification: {limit}. Month-0 value: {finding.get('baseline')}.\n"
            "Please review and decide on an investigation."
        )
        return "propose_qa_alert", {
            "title": f"{label}: {where}",
            "study_id": finding["study_id"], "test_name": finding["test"], "finding": label,
            "value": finding["value"], "limit": limit, "email_to": QA_MAILBOX,
            "subject": f"[PharmaPilot] {label} result - study {finding['study_id']} {finding['test']}",
            "body": body,
            "rationale": f"{label} result in an incoming lab file needs QA review.",
            "evidence": evidence,
        }
    if status in ("sst_failed", "sst_unknown"):
        reason = "HPLC system suitability failed" if status == "sst_failed" else "No traceable HPLC run"
        return "propose_hplc_retest", {
            "title": f"Retest: {where}",
            "hplc_run_id": finding.get("hplc_run_id"), "study_id": finding["study_id"],
            "test_name": finding["test"], "reason": reason,
            "rationale": f"{reason}; the result cannot be trusted until it is repeated.",
            "evidence": evidence,
        }
    if status in ("missing_value", "duplicate"):
        issue = "Result value is missing" if status == "missing_value" else "Duplicate row for the same study/month/test"
        return "propose_data_correction", {
            "title": f"Fix data: {where}",
            "file": file_name, "row": finding["row"], "issue": issue,
            "rationale": f"{issue}; the file must be corrected before the result is used.",
            "evidence": evidence,
        }
    return None


def run_goal_offline(
    goal: str,
    source: str = "ui",
    file_id: int | None = None,
    *,
    app_db: Path | str | None = None,
    factory_db: Path | str | None = None,
    on_event: Callable[[dict], None] | None = None,
) -> dict:
    from pharmapilot_agent.loop import _safe_emit

    emit = _safe_emit(on_event)
    started = time.monotonic()
    app = store.connect(app_db or config.APP_DB)
    factory = open_factory_readonly(factory_db or config.FACTORY_DB)
    run_id = store.start_run(app, f"[offline rule-based] {goal}", source, file_id)
    ctx = ToolContext(factory=factory, app=app, run_id=run_id)
    tool_calls = 0
    lines = ["Offline rule-based mode (no LLM). Fixed rules only; no free-text reasoning."]
    status = "failed"

    def call(name: str, args: dict) -> tuple[dict, bool]:
        nonlocal tool_calls
        tool_calls += 1
        emit({"type": "tool_call", "name": name, "input": args})
        t0 = time.monotonic()
        result, is_error = run_tool(name, args, ctx)
        store.log_step(app, run_id, "error" if is_error else "tool", name, args, result,
                       int((time.monotonic() - t0) * 1000))
        emit({"type": "tool_result", "name": name, "result": result, "is_error": is_error})
        return result, is_error

    try:
        emit({"type": "run_started", "run_id": run_id, "goal": goal, "mode": "offline"})
        status = _offline_checks(file_id, call, lines)
    except Exception as exc:  # noqa: BLE001 - a run must always end with a recorded status
        lines.append(f"Stopped by an internal error: {type(exc).__name__}: {exc}")
    finally:
        final_text = "\n".join(lines)
        store.finish_run(app, run_id, status, final_text, {}, 0.0)
        factory.close()
        app.close()

    result = {
        "run_id": run_id, "status": status, "final_text": final_text,
        "action_ids": ctx.proposed_action_ids, "tool_calls": tool_calls,
        "usage": {}, "cost_usd": 0.0, "seconds": round(time.monotonic() - started, 1),
    }
    emit({"type": "run_finished", **result})
    return result


def _offline_checks(file_id: int | None, call: Callable, lines: list[str]) -> str:
    """Fixed-rule check of one lab file. Returns the run status."""
    if file_id is None:
        lines.append("Offline mode can only check lab files (give a file_id) or replay a recorded run.")
        return "failed"
    evaluation, is_error = call("evaluate_lab_file", {"file_id": file_id})
    if is_error:
        lines.append(f"Could not evaluate the file: {evaluation['error']}")
        return "failed"
    status = "done"
    lines.append(f"File {evaluation['file']}: {evaluation['rows_read']} rows, summary {evaluation['summary']}.")
    for finding in evaluation["flagged_rows"]:
        proposal = _proposal_for(finding, evaluation["file"])
        if proposal is None:
            lines.append(f"- row {finding['row']}: {finding['status']} (no automatic action)")
            continue
        result, err = call(*proposal)
        if err:
            status = "failed"  # incomplete: the daily job retries; duplicate proposals are blocked
            lines.append(f"- row {finding['row']}: {finding['status']} -> proposal failed: {result['error']}")
        else:
            lines.append(f"- row {finding['row']}: {finding['status']} -> action #{result['action_id']} "
                         f"waiting for {result['needs_approval_from']}")
    return status
