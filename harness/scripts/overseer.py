#!/usr/bin/env python3
"""Circuit breaker. Reads .harness/log.jsonl, enforces global thresholds,
can write .harness/halt.lock to pause everything. Usage: overseer.py"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import lib


def _tail_log(n: int) -> list[dict]:
    """The last n entries, or all of them for 0."""
    if not lib.LOG_FILE.exists():
        return []
    lines = lib.LOG_FILE.read_text(encoding="utf-8").splitlines()[-n:]
    entries = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def check_reject_rate(config: dict) -> tuple[bool, str]:
    window = lib.cfg_int(config, "REJECT_RATE_WINDOW")
    if window <= 0:  # off, like the intervals
        return True, ""
    recent = []
    for e in _tail_log(500):
        event = e.get("event", "")
        if event == "halt" and "reject rate" in e.get("reason", ""):
            recent = []  # a person turned it on again since: the same verdicts must not stop it twice
        elif event in ("verify_approve", "verify_awaiting_merge") or "verify_reject" in event:
            recent.append(e)
    recent = recent[-window:]
    total = len(recent)
    rejects = sum(1 for e in recent if "verify_reject" in e.get("event", ""))
    if total >= window:
        rate = rejects / total
        if rate > float(config["MAX_REJECT_RATE"]):
            return False, f"reject rate {rate:.2f} over last {total} verdicts exceeds {config['MAX_REJECT_RATE']}"
    return True, ""


def check_human_reopen() -> tuple[bool, str]:
    """The bash version left this as a documented TODO/no-op despite
    HALT_ON_HUMAN_REOPEN=true in config. Implemented here: any issue we
    auto-closed (verify_approve) that's open again means a human reopened
    it, which should halt the daemon for review."""
    auto_closed_issues = {e["issue"] for e in _tail_log(0) if e.get("event") == "verify_approve"} - {"-"}
    if auto_closed_issues:
        listed = lib.run(["gh", "issue", "list", "--state", "open", "--limit", "1000", "--json", "number", "-q", ".[].number"])
        for issue in listed.stdout.split() if listed.returncode == 0 else []:
            if issue in auto_closed_issues:
                return False, f"issue #{issue} was auto-closed but is now reopened"
    return True, ""


def main() -> int:
    config = lib.load_config(Path(__file__).parent.parent / "config.env")
    lib.reset_daily_counters_if_new_day()

    if lib.get_counter("daily_cycles") >= lib.cfg_int(config, "MAX_DAILY_CYCLES"):
        lib.halt_daemon(f"daily cycle cap reached ({config['MAX_DAILY_CYCLES']})")
        return 0
    if lib.daily_limit_reached(config):
        lib.tell_daily_limit(config)  # run.py starts nothing until the count starts again

    ok, reason = check_reject_rate(config)
    if not ok:
        lib.halt_daemon(reason)
        return 0

    if lib.cfg_bool(config, "HALT_ON_HUMAN_REOPEN"):
        ok, reason = check_human_reopen()
        if not ok:
            lib.halt_daemon(reason)
            return 0

    # Not logged: every 30 seconds it would push the verdicts out of _tail_log's reach.
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
