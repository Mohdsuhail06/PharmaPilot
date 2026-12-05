"""Shared settings for the agent (paths, model, prices, limits)."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FACTORY_DB = Path(os.environ.get("PHARMAPILOT_FACTORY_DB", ROOT / "data" / "pharmapilot.db"))
APP_DB = Path(os.environ.get("PHARMAPILOT_APP_DB", ROOT / "data" / "app.db"))
INBOX = Path(os.environ.get("PHARMAPILOT_INBOX", ROOT / "data" / "inbox"))
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
REPLAY_DIR = ROOT / "data" / "replays"

# Which brain runs a goal:
#   "claude_code" - Claude Code CLI with our MCP server (uses the signed-in Claude plan, no API key)
#   "api"         - Anthropic API directly (needs ANTHROPIC_API_KEY, billed per token)
#   "offline"     - no LLM, fixed rules (lab files only)
BRAIN = os.environ.get("PHARMAPILOT_BRAIN", "claude_code")

MODEL = os.environ.get("PHARMAPILOT_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("PHARMAPILOT_EFFORT", "medium")  # low | medium | high
MAX_TOKENS = 16000
MAX_TOOL_CALLS = 15          # hard cap per goal
MAX_MODEL_TURNS = 25         # hard cap on model calls per goal
DEADLINE_SECONDS = 240       # time cap per goal (then: final report, no more tools)
REQUEST_TIMEOUT_SECONDS = 120
SQL_MAX_STEPS = 2_000_000    # SQLite VM steps before a free-form query is aborted
TOOL_RESULT_MAX_CHARS = 20_000
TODAY = os.environ.get("PHARMAPILOT_TODAY", "2026-11-25")  # the demo data's "as of" date

# USD per million tokens for claude-opus-5-5 (Anthropic first-party price list).
PRICE_PER_MTOK = {
    "input": 4.00,
    "output": 20.00,
    "cache_write": 5.00,   # 1.25x input for 5-minute cache writes
    "cache_read": 0.20,
}


def cost_usd(usage: dict) -> float:
    """Turn summed token usage into dollars."""
    return round(
        usage.get("input_tokens", 0) * PRICE_PER_MTOK["input"] / 1e6
        + usage.get("output_tokens", 0) * PRICE_PER_MTOK["output"] / 1e6
        + usage.get("cache_creation_input_tokens", 0) * PRICE_PER_MTOK["cache_write"] / 1e6
        + usage.get("cache_read_input_tokens", 0) * PRICE_PER_MTOK["cache_read"] / 1e6,
        5,
    )
