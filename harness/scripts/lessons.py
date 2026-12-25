"""After a job that did not go right the first time, asks once what in the factory
would have prevented it, and writes the answer on that job's own issue. Nothing is
ever sent anywhere else: the factory's repo may be public and this one may not be."""
from __future__ import annotations

import json
import re
from pathlib import Path

import lib
from build import render

HARNESS = Path(__file__).parent.parent
LABEL = "factory:lesson"
STOPPED = {"build_infra_failure", "build_push_failed", "verify_reject_final", "verify_reject_gate", "verify_error"}
DONE = {"verify_awaiting_merge", "verify_approve"}
UNDER_WAY = {"build_complete", "verify_reject_retry"}
# Only these: config.env also holds keys and the Discord address.
SETTINGS = ("AUTO_MERGE", "MAX_RETRIES", "MAX_DIFF_LINES", "FORBIDDEN_PATH_REGEX", "BUILDER_TOOLS")


def worth_asking(events: list[dict]) -> bool:
    """The job is over, did not go right the first time, and was not asked about yet."""
    names = [e.get("event") for e in events]
    outcomes = [n for n in names if n in STOPPED | DONE | UNDER_WAY]
    if "lesson_asked" in names or not outcomes or outcomes[-1] in UNDER_WAY:
        return False
    # Finished twice means a person sent it back.
    return bool((STOPPED | {"verify_reject_retry"}) & set(names)) or sum(n in DONE for n in names) > 1


def _gh_json(*args: str):
    result = lib.run(["gh", *args])
    if result.returncode != 0:
        raise OSError(f"gh {' '.join(args[:2])}: {(result.stderr or '').strip()}")
    return json.loads(result.stdout)


def _ours(issue: dict) -> list[str]:
    # Anyone can comment on a public repo, so only trust what this account wrote.
    return [c["body"] for c in issue.get("comments", [])
            if c.get("viewerDidAuthor") and not c["body"].startswith(lib.PLAN_HEADING)]


def _ask(issue: str, config: dict, events: list[dict]) -> None:
    job = _gh_json("issue", "view", issue, "--json", "title,body,comments")
    earlier = {}
    for other in _gh_json("issue", "list", "--state", "all", "--label", LABEL, "--limit", "30", "--json", "number,comments"):
        said = [body for body in _ours(other) if body.startswith(lib.LESSON_HEADING)]
        if said and str(other["number"]) != issue:
            earlier[str(other["number"])] = said[-1][len(lib.LESSON_HEADING):].strip()[:600]
    prompts = HARNESS / "prompts"
    prompt = render(prompts.joinpath("lesson.md").read_text(encoding="utf-8"), {
        "ISSUE_TEXT": f"{job['title']}\n\n{job['body']}"[:6000],
        "EVENTS": "\n".join(json.dumps(e) for e in events if e.get("event") != "claude_call")[-6000:],
        "COMMENTS": "\n\n".join(_ours(job))[-6000:] or "none",
        "SETTINGS": "\n".join(f"{key}={config[key]}" for key in SETTINGS if key in config),
        "BUILDER": prompts.joinpath("builder.md").read_text(encoding="utf-8"),
        "VERIFIER": prompts.joinpath("verifier.md").read_text(encoding="utf-8"),
        "EARLIER": "\n\n".join(f"#{n}: {text}" for n, text in earlier.items()) or "none",
    })

    lib.log_event("lesson_asked", issue, {})  # before the call, so a failing one is not repeated
    # No tools: the answer is posted, and what an agent can read it can repeat.
    result = lib.run_claude(prompt, "", "lesson", issue)
    answer = (result.stdout or "").strip()
    same = re.search(r"^SAME AS:(.*)$", answer, re.MULTILINE)
    repeats = [f"#{n}" for n in dict.fromkeys(re.findall(r"#(\d+)", same.group(1) if same else "")) if n in earlier]
    answer = re.sub(r"^SAME AS:.*$", "", answer, flags=re.MULTILINE).strip()
    if result.returncode != 0 or not answer:
        lib.log_event("lesson_failed", issue, {"detail": (result.stderr or result.stdout or "")[-2000:]})
        return

    nothing, text = read_answer(answer)
    if repeats and not nothing:
        text += f"\n\nThis came up before: {', '.join(repeats)}."
    problem = post(issue, f"{lib.LESSON_HEADING}\n\n{text}", label=not nothing)
    if problem:
        lib.log_event("lesson_failed", issue, {"detail": problem[-2000:]})


def read_answer(answer: str) -> tuple[bool, str]:
    """Whether it says there is nothing to change, often with the reason below it, and the text to post."""
    said = re.match(r"\W*nothing\W*(\n|$)", answer, re.IGNORECASE)
    text = f"Nothing.\n\n{answer[said.end():].strip()}".strip() if said else answer
    return bool(said), text[:4000].replace("@", "@\u200b")  # no one gets mentioned


def post(issue: str, body: str, label: bool) -> str:
    """Comments on the issue. The label is for what a person should decide about. Returns what went wrong, or ""."""
    posted = lib.run(["gh", "issue", "comment", issue, "--body", body])
    if posted.returncode == 0 and label:
        lib.run(["gh", "label", "create", LABEL])  # fails harmlessly when it already exists
        posted = lib.run(["gh", "issue", "edit", issue, "--add-label", LABEL])
    return "" if posted.returncode == 0 else posted.stderr or "gh failed"


def learn(issue: str, config: dict) -> None:
    """Never gets in the way of the job: whatever goes wrong here is only logged."""
    try:
        if lib.is_halted() or lib.is_paused() or lib.daily_limit_reached(config):
            return
        events = lib.issue_events(issue)
        if worth_asking(events):
            _ask(issue, config, events)
    except Exception as error:
        lib.log_event("lesson_failed", issue, {"detail": repr(error)[-2000:]})
