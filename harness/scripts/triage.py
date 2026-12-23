#!/usr/bin/env python3
"""Sorts open state:triage issues by risk with Jev, a model that only answers
typed questions. The code below decides what the answers mean. It never starts
a build: a person adds state:ready. Usage: triage.py"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

import lib

API = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.16.0"  # pinned: an alias can change its answers without warning
# One plain yes/no question each. A yes means a person should look first.
RISKS = {
    "database": "Does `request` ask for something that needs a new or changed database table or column?",
    "sign_in": "Does `request` ask to change how people log in or what they are allowed to do?",
    "secrets": "Does `request` ask to add or change a password, token, API key or webhook address?",
    "hosting": "Does `request` ask to change a web address, hosting or deployment setting?",
    "deletes_data": "Does `request` ask to delete or overwrite data that people have already saved?",
    "security_problem": "Does `request` report a security problem?",
    # About the goal, because most requests also tell the Builder what to leave alone.
    "agent_freedom": "Is the goal of `request` to give an automated coding agent more freedom than it has now?",
    "skips_check": "Is the goal of `request` to remove, skip or loosen an automated check or a review?",
}
# shortcut: anything but a clear no counts as a risk; tune on real requests once there are some
CLEAR_NO = 0.3


def has_risk_label(issue: dict) -> bool:
    return any(label["name"].startswith("risk:") for label in issue["labels"])


def ask(issue: dict, key: str) -> dict[str, float]:
    """How likely each risk is, from 0 to 1. Raises when there is no complete answer."""
    payload = {"model": MODEL, "state": {"request": {"title": issue["title"], "body": issue["body"]}},
               "questions": {name: {"type": "noul", "instructions": text} for name, text in RISKS.items()}}
    request = urllib.request.Request(API, json.dumps(payload).encode(), {
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "stream-factory"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        answers = json.load(reply)["answers"]
    return {name: float(answers[name]["noul"]) for name in RISKS}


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
    waiting = [issue for issue in json.loads(listed.stdout) if not has_risk_label(issue)]
    if not waiting:
        print("nothing to triage")
        return 0

    key = lib.load_config(Path(__file__).parent.parent / "config.env").get("TYPESAFE_API_KEY", "")
    failed = False
    for issue in waiting:
        number = str(issue["number"])
        try:
            if not key:
                raise ValueError("TYPESAFE_API_KEY is not set in config.env")
            answers = ask(issue, key)
        except (OSError, ValueError, KeyError, TypeError) as error:  # no answer is never a "no"
            lib.log_event("triage_infra_failure", number, {"detail": repr(error)[-2000:]})
            print(f"issue {number} was not sorted: {error!r}")
            failed = True
            continue
        risks = [name for name, likely in answers.items() if not likely < CLEAR_NO]
        label = "risk:high" if risks else "risk:low"
        lib.run(["gh", "issue", "edit", number, "--add-label", label])
        lib.log_event("triage_complete", number, {"model": MODEL, "label": label, "answers": answers})
        print(f"issue {number}: {label} {', '.join(risks)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
