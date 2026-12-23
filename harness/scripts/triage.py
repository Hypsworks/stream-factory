#!/usr/bin/env python3
"""Triager agent driver. Classifies open state:triage issues by risk and
promotes low-risk ones to state:ready. Usage: triage.py"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import lib

PROMPTS_DIR = Path(__file__).parent.parent / "prompts"


def has_risk_label(issue: dict) -> bool:
    return any(label["name"].startswith("risk:") for label in issue["labels"])


def main() -> int:
    if lib.is_halted():
        print(f"Halted: {lib.HALT_FILE.read_text(encoding='utf-8')}")
        return 0

    listed = lib.run(["gh", "issue", "list", "--state", "open", "--label", "state:triage",
                      "--limit", "100", "--json", "number,title,body,labels"])
    if listed.returncode != 0:
        detail = (listed.stderr or listed.stdout or "").strip()
        lib.log_event("triage_infra_failure", "-", {"returncode": str(listed.returncode), "detail": detail[-2000:]})
        print(f"could not list issues: {detail}")
        return 1
    # risk:high issues stay in state:triage for a person, so they don't count as waiting.
    waiting = [issue for issue in json.loads(listed.stdout) if not has_risk_label(issue)]
    if not waiting:
        print("nothing to triage")
        return 0

    prompt = PROMPTS_DIR.joinpath("triager.md").read_text(encoding="utf-8")

    result = lib.run_claude(prompt, "Bash(gh:*),Read,Grep,Glob", "triage")

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        lib.log_event(
            "triage_infra_failure",
            "-",
            {"returncode": str(result.returncode), "detail": detail[-2000:]},
        )
        print(result.stdout + result.stderr)
        return 1

    lib.log_event("triage_complete", "-", {})

    print(result.stdout + result.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
