"""Discover lab files and submit one agent goal for each unprocessed digest."""

import argparse
import json
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path

from pharmapilot_agent import config, store


def run_daily(inbox: Path, app_db: Path, factory_db: Path,
              run_goal: Callable[..., dict], now: datetime | None = None) -> list[dict]:
    """Process the inbox in filename order using an already configured agent callable."""
    reports = []
    with closing(store.connect(app_db)) as conn:
        for path in sorted(inbox.iterdir()):
            if path.name.startswith("~$") or path.suffix.lower() not in (".csv", ".xlsx") or not path.is_file():
                continue
            try:
                info = store.register_file(conn, path)
                file_id = info["file_id"]
                if store.is_file_processed(conn, file_id):
                    reports.append({"file": path.name, "skipped": "already processed"})
                    continue
                result = run_goal(
                    goal=f"Daily check of new lab file {path.name}: find problems and propose the needed actions.",
                    source="daily", file_id=file_id,
                )
                run_id = result.get("run_id")
                if type(run_id) is not int or run_id <= 0:
                    raise ValueError("run_goal must return a positive run_id")
                if result.get("status") in ("failed", "stopped"):
                    raise ValueError(f'agent run {run_id} ended with status {result["status"]}')
                store.mark_file_processed(conn, file_id, run_id)
                reports.append({**result, "file": path.name})
            except Exception as error:
                reports.append({"file": path.name, "error": str(error)})
    return reports


def main() -> int:
    """Bind the configured database paths and run the headless job."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox", type=Path, default=config.INBOX)
    parser.add_argument("--app-db", type=Path, default=config.APP_DB)
    parser.add_argument("--factory-db", type=Path, default=config.FACTORY_DB)
    parser.add_argument("--offline", action="store_true", help="no LLM: fixed rules")
    parser.add_argument("--brain", choices=["claude_code", "api", "offline"], default=None,
                        help="default from PHARMAPILOT_BRAIN (claude_code)")
    args = parser.parse_args()
    try:
        from dotenv import load_dotenv

        load_dotenv(config.ROOT / ".env")
    except ImportError:
        pass

    from pharmapilot_agent.loop import run_goal

    configured_goal = partial(run_goal, app_db=args.app_db, factory_db=args.factory_db,
                              offline=args.offline, brain=args.brain)
    reports = run_daily(args.inbox, args.app_db, args.factory_db, configured_goal)
    print(json.dumps(reports, ensure_ascii=False, indent=2))
    return int(any("error" in row for row in reports))


if __name__ == "__main__":
    raise SystemExit(main())
