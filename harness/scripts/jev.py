"""Asks Jev (TypeSafe) typed yes/no questions. It only answers; the callers decide what an answer means."""
from __future__ import annotations

import json
import re
import urllib.request

API = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.16.0"  # pinned: an alias can change its answers without warning
# Tried on made-up and real requirements: a new wording has to be tried again.
TESTS_QUESTION = "Does `requirement` say, anywhere in it, that automated tests must cover, check or prove something?"


def ask(state: dict, questions: dict[str, str], key: str) -> dict[str, float]:
    """How likely each yes is, from 0 to 1. Raises when there is no complete answer."""
    if not key:
        raise ValueError("TYPESAFE_API_KEY is not set in config.env")
    payload = {"model": MODEL, "state": state,
               "questions": {name: {"type": "noul", "instructions": text} for name, text in questions.items()}}
    request = urllib.request.Request(API, json.dumps(payload).encode(), {
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "stream-factory"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        answers = json.load(reply)["answers"]
    return {name: float(answers[name]["noul"]) for name in questions}


def requirements(issue_text: str) -> list[str]:
    """The points an issue asks for, or its whole text when it has no list."""
    asked = re.split(r"(?mi)^\W*leave alone\b", issue_text)[0]
    points = re.findall(r"(?m)^[-*] (?:\[.\] )?(.+)", asked)
    # Tests are run, and the reviewer reads them. Jev only gets the code.
    return [p.strip() for p in points if not re.match(r"tests?\b", p, re.IGNORECASE)] or [issue_text.strip()]


def unmet(issue_text: str, change: str, key: str) -> dict[str, float]:
    """Requirements the change probably doesn't meet, with how likely it is that it does.
    One question each: asked about the whole change at once, Jev also says no to correct code."""
    points = requirements(issue_text)
    answers = ask({"request": issue_text, "change": change},
                  {str(i): f"After `change`, does the code meet this requirement: {p}" for i, p in enumerate(points)}, key)
    return {p: answers[str(i)] for i, p in enumerate(points) if not answers[str(i)] >= 0.5}


def about_tests(requirement: str, key: str) -> float:
    """How likely the requirement asks for tests. Jev doesn't get those, so it can't judge it."""
    return ask({"requirement": requirement}, {"tests": TESTS_QUESTION}, key)["tests"]
