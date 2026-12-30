#!/usr/bin/env python3
"""Sorts new issues with Jev, a model that only answers typed questions.
The code below decides what the answers mean. An issue filed by someone who works
on the repo starts by itself, unless a person has to prepare something first or
nobody looks at the result before it is merged, or it leaves something open that the
owner has to decide. Anything else gets state:needs-approval
and waits for a person to add state:ready. Usage: triage.py"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import jev
import lib

# One plain yes/no question each.
RISKS = {
    "database": "Does `request` ask for something that needs a new or changed database table or column?",
    "sign_in": "Does `request` ask to change how people log in or what they are allowed to do?",
    "secrets": "Does `request` ask to add or change a password, token, API key or webhook address?",
    "work_outside_the_project": "Does `request` need a change outside the project's own files, such as a domain, a DNS record or a setting in a hosting account?",
    "deletes_data": "Does `request` ask to delete or overwrite data that people have already saved?",
    "security_problem": "Does `request` report a security problem?",
    # About the goal, because most requests also tell the Builder what to leave alone.
    "agent_freedom": "Is the goal of `request` to give an automated coding agent more freedom than it has now?",
    "skips_check": "Is the goal of `request` to remove, skip or loosen an automated check or a review?",
}
# These wait: a person makes the database or password change and does the work outside the
# project's files, and decides about the factory's own rules. The others only need a close
# look, which merging already asks for.
WAIT = {"database", "secrets", "work_outside_the_project", "agent_freedom", "skips_check"}
# shortcut: anything but a clear no counts as a risk; tune on real requests once there are some
CLEAR_NO = 0.3
# What the owner has to decide before it is built. Not risks: the risk label ignores them.
OPEN = {
    "unclear_result": "Does `request` fail to say what the result should be?",
    "open_choice": "Does `request` name several options without choosing one of them?",
}
MISSING = {"unclear_result": "it is unclear what the result should be", "open_choice": "there is a choice to make"}
# Most requests leave small details to the Builder, so here doubt doesn't count.
CLEAR_YES = 0.7


# Anyone can open an issue on a public repo, and the Builder runs code because of it.
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")


def is_new(issue: dict) -> bool:
    labels = [label["name"] for label in issue["labels"]]
    if "pull_request" in issue or any(name.startswith("risk:") for name in labels):
        return False
    states = [name for name in labels if name.startswith("state:")]
    return states == ["state:triage"] or (not states and issue["author_association"] in TRUSTED)


def starts_by_itself(issue: dict) -> bool:
    # What the Scanner found always waits, or the factory would give itself work without end.
    return issue["author_association"] in TRUSTED and all(label["name"] != "type:auto-detected" for label in issue["labels"])


def makes_own_tables() -> bool:
    """The project's code creates and changes its tables itself, so nobody prepares them first.
    Read from the project's own file only: in config.env it would count for every project."""
    own = lib.load_config(lib.REPO_CONFIG, own_on_top=False) if lib.REPO_CONFIG else {}
    return own.get("MAKES_OWN_TABLES", "").strip().lower() == "true"


def ask(issue: dict, key: str) -> dict[str, float]:
    """How likely each yes is, from 0 to 1. Raises when there is no complete answer."""
    return jev.ask({"request": {"title": issue["title"], "body": issue["body"] or ""}}, RISKS | OPEN, key)


def main() -> int:
    if lib.is_halted():
        print(f"Halted: {lib.HALT_FILE.read_text(encoding='utf-8')}")
        return 0

    # gh issue list can't tell who works on the repo.
    listed = lib.run(["gh", "api", "repos/{owner}/{repo}/issues?state=open&per_page=100"])
    if listed.returncode != 0:
        detail = (listed.stderr or listed.stdout or "").strip()
        lib.log_event("triage_infra_failure", "-", {"returncode": str(listed.returncode), "detail": detail[-2000:]})
        print(f"could not list issues: {detail}")
        return 1
    waiting = [issue for issue in json.loads(listed.stdout) if is_new(issue)]
    if not waiting:
        print("nothing to triage")
        return 0

    config = lib.load_config(Path(__file__).parent.parent / "config.env")
    key = config.get("TYPESAFE_API_KEY", "")
    wait = WAIT - {"database"} if makes_own_tables() else WAIT
    failed = False
    for issue in waiting:
        number = str(issue["number"])
        try:
            answers = ask(issue, key)
        except (OSError, ValueError, KeyError, TypeError) as error:  # no answer is never a "no"
            lib.log_event("triage_infra_failure", number, {"detail": repr(error)[-2000:]})
            print(f"issue {number} was not sorted: {error!r}")
            failed = True
            continue
        risks = [name for name in RISKS if not answers[name] < CLEAR_NO]
        missing = [text for name, text in MISSING.items() if answers[name] >= CLEAR_YES]
        reasons = ", ".join(risks).replace("_", " ")
        hold = bool(risks) if lib.auto_merge(config) else not wait.isdisjoint(risks)
        start = not hold and not missing and starts_by_itself(issue)
        label = f"risk:{'high' if hold else 'medium' if risks else 'low'},state:{'ready' if start else 'needs-approval'}"
        edited = lib.run(["gh", "issue", "edit", number, "--add-label", label, "--remove-label", "state:triage"])
        if edited.returncode != 0:
            lib.log_event("triage_infra_failure", number, {"detail": (edited.stderr or "")[-2000:]})
            print(f"issue {number} could not be labelled: {edited.stderr}")
            failed = True
            continue
        if (risks or missing) and starts_by_itself(issue):
            if start:
                comment = f"Started by itself. Look closely at this before merging: {reasons}."
            else:
                why = missing + ([f"it may involve: {reasons}"] if risks else [])
                # The Builder reads the issue's text, not replies to this comment.
                add = " Write what is missing into the issue text." if missing else ""
                comment = (f"Not started by itself, because {', and '.join(why)}. Please read it.{add} "
                           "To approve it, add the `state:ready` label.")
            lib.run(["gh", "issue", "comment", number, "--body", comment])
        lib.log_event("triage_complete", number, {"model": jev.MODEL, "label": label, "answers": answers})
        print(f"issue {number}: {label} {', '.join(filter(None, [reasons, *missing]))}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
