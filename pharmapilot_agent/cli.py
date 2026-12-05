"""Command line for the agent (the UI in P4 calls the same functions).

    python -m pharmapilot_agent run "Can we make 200000 Paracetamol 500 mg tablets on 2026-12-01?"
    python -m pharmapilot_agent run "Check this lab file" --file 2026-11-25_hplc_lab2.csv [--offline]
    python -m pharmapilot_agent actions --status pending
    python -m pharmapilot_agent decide 3 approve --user sara --role qa_manager
    python -m pharmapilot_agent execute 3
    python -m pharmapilot_agent trace 1
    python -m pharmapilot_agent replay data/replays/run_1.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pharmapilot_agent import config, store


def _print_event(event: dict) -> None:
    kind = event["type"]
    if kind == "run_started":
        print(f"\n== run #{event['run_id']}: {event['goal']}")
    elif kind == "tool_call":
        print(f"  -> {event['name']} {json.dumps(event['input'], ensure_ascii=False)[:160]}")
    elif kind == "tool_result" and event["is_error"]:
        print(f"     ! {event['result'].get('error')}")
    elif kind == "text":
        print(f"\n{event['text']}\n")
    elif kind == "run_finished":
        print(f"== {event['status']} | tools {event['tool_calls']} | actions {event['action_ids']} "
              f"| ${event['cost_usd']} | {event['seconds']} s")


def _register(name: str) -> int:
    path = Path(name)
    if not path.is_file():
        path = config.INBOX / name
    if not path.is_file():
        raise SystemExit(f"File not found: {name}")
    app = store.connect(config.APP_DB)
    info = store.register_file(app, path)
    app.close()
    return info["file_id"]


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        from dotenv import load_dotenv

        load_dotenv(config.ROOT / ".env")
    except ImportError:
        pass

    parser = argparse.ArgumentParser(prog="pharmapilot_agent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="give the agent a goal")
    run.add_argument("goal")
    run.add_argument("--file", help="lab file name in data/inbox (or a path)")
    run.add_argument("--offline", action="store_true", help="no LLM: fixed rules (lab files only)")
    run.add_argument("--brain", choices=["claude_code", "api", "offline"],
                     help="default: claude_code (your Claude plan); api needs ANTHROPIC_API_KEY")

    actions = sub.add_parser("actions", help="list proposed actions")
    actions.add_argument("--status", choices=["pending", "approved", "rejected", "executing", "executed", "failed"])

    decide = sub.add_parser("decide", help="approve or reject an action")
    decide.add_argument("action_id", type=int)
    decide.add_argument("decision", choices=["approve", "reject"])
    decide.add_argument("--user", required=True)
    decide.add_argument("--role", required=True)
    decide.add_argument("--note")

    execute = sub.add_parser("execute", help="run an approved action (safe to repeat)")
    execute.add_argument("action_id", type=int)

    trace = sub.add_parser("trace", help="show every step of a run")
    trace.add_argument("run_id", type=int)

    replay = sub.add_parser("replay", help="replay a recorded run without the API")
    replay.add_argument("recording")

    args = parser.parse_args(argv)

    if args.cmd == "run":
        from pharmapilot_agent.loop import run_goal

        file_id = _register(args.file) if args.file else None
        result = run_goal(args.goal, source="cli", file_id=file_id, offline=args.offline,
                          brain=args.brain, on_event=_print_event)
        if args.offline or args.brain == "offline":
            print(result["final_text"])
        return 0 if result["status"] == "done" else 1

    if args.cmd == "replay":
        from pharmapilot_agent.offline import replay_run

        result = replay_run(args.recording, on_event=_print_event)
        return 0 if result["status"] == "done" else 1

    app = store.connect(config.APP_DB)
    try:
        return _admin(args, app)
    except (PermissionError, ValueError) as exc:
        print(f"Refused: {exc}")
        return 2
    finally:
        app.close()


def _admin(args: argparse.Namespace, app) -> int:
    """Approval-side commands (list, decide, execute, trace)."""
    if args.cmd == "actions":
        for a in store.list_actions(app, args.status):
            print(f"#{a['id']:<3} {a['status']:<9} {a['action_type']:<18} needs {a['required_role']:<13} {a['title']}")
    elif args.cmd == "decide":
        a = store.decide_action(app, args.action_id, args.decision, args.user, args.role, args.note)
        print(f"#{a['id']} is now {a['status']}")
    elif args.cmd == "execute":
        a = store.execute_action(app, args.action_id)
        if a["status"] in ("pending", "rejected"):
            print(f"#{a['id']} is {a['status']}: it must be approved before it can run.")
            return 2
        note = " (already handled, nothing done again)" if a.get("already_handled") else ""
        print(f"#{a['id']} {a['status']}{note}: {json.dumps(a.get('execution_result'), ensure_ascii=False)}")
    elif args.cmd == "trace":
        run = store.get_run(app, args.run_id)
        print(f"run #{run['id']} [{run['status']}] {run['goal']}  cost ${run.get('cost_usd')}")
        for s in run["steps"]:
            print(f"  {s['kind']:<5} {s['name']:<28} {s['ms']} ms")
        print(f"\n{run.get('final_text')}")
    app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
