#!/usr/bin/env python3
"""The numbers across jobs, from the logs, and after every ten finished jobs one question:
what change to the factory would help most? Never names or quotes another repo. Usage: stats.py"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import lessons
import lib
from build import render

OVER = lessons.STOPPED | lessons.DONE
BUILT = {"build_complete", "build_infra_failure", "build_push_failed"}
CHECKS = ("REASON: the test suite fails", "REASON: `npm run")  # sent back by a check, not the reviewer


def logs() -> dict[str, list[dict]]:
    """Every repo's log, by name. Without settings files there is one, named ""."""
    from run import repo_targets  # here, because run.py imports this file
    files = {Path(t["env"]["HARNESS_REPO_CONFIG"]).stem: Path(t["env"]["HARNESS_DIR"]) / "log.jsonl"
             for t in repo_targets()}
    return {name: lib.issue_events(file=file) for name, file in (files or {"": lib.LOG_FILE}).items()}


def _seconds(event: dict) -> float:
    return datetime.fromisoformat(event["ts"].replace("Z", "+00:00")).timestamp()


def measure(events: list[dict]) -> dict:
    """How one job went. None means the log does not say."""
    reviewer = safety = person = 0
    stopped = done = False
    since, waits = None, []
    for event in events:
        name, build = event.get("event"), event.get("event") == "claude_call" and event.get("stage") == "build"
        if since is not None and (name in BUILT | {"work_started", "closed_by_person"} or build):
            waits.append(_seconds(event) - since)
            since = None
        if done and name in BUILT:  # built again after it was approved
            person, done = person + 1, False
        if name in ("verify_reject_retry", "verify_reject_final"):
            if str(event.get("reason", "")).startswith(CHECKS):
                safety += 1
            else:
                reviewer += 1
        safety += name == "verify_reject_gate"
        stopped = stopped or name in lessons.STOPPED
        done = done or name in lessons.DONE
        if name in lessons.STOPPED | {"verify_awaiting_merge"}:
            since = _seconds(event)
    costs = [e["cost_usd"] for e in events
             if e.get("event") == "claude_call" and e.get("stage") != "numbers" and "cost_usd" in e]
    worked = [e["seconds"] for e in events if e.get("event") == "job_worked"]
    return {"right": not (stopped or reviewer or safety or person), "reviewer": reviewer, "person": person,
            "safety": safety, "cost": sum(costs) if costs else None,
            "minutes": sum(worked) / 60 if worked else None, "waited": sum(waits) / 3600 if waits else None}


def finished_jobs(by_repo: dict[str, list[dict]]) -> list[dict]:
    """In the order they first finished."""
    jobs = []
    for repo, events in by_repo.items():
        by_issue = defaultdict(list)
        for event in events:
            by_issue[str(event.get("issue"))].append(event)
        for issue, own in by_issue.items():
            ends = [e for e in own if e.get("event") in OVER]
            if ends:
                jobs.append({"repo": repo, "issue": issue, "first": ends[0]["ts"],
                             "version": ends[-1].get("version", "before"), **measure(own)})
    return sorted(jobs, key=lambda job: job["first"])


def _known(jobs: list[dict], key: str) -> list[float]:
    return [job[key] for job in jobs if job[key] is not None]


def line(name: str, jobs: list[dict]) -> str:
    def average(key: str, form: str) -> str:
        known = _known(jobs, key)
        return form.format(sum(known) / len(known)) if known else "not logged"

    back = {key: sum(job[key] for job in jobs) for key in ("reviewer", "person", "safety")}
    return (f"- {name}: {len(jobs)} finished, {sum(job['right'] for job in jobs)} right the first time. "
            f"Sent back {back['reviewer']} times by the reviewer, {back['person']} by a person, "
            f"{back['safety']} by a safety check. Per job: cost {average('cost', '${:.2f}')}, "
            f"working minutes {average('minutes', '{:.0f}')}. "
            f"Waiting for a person, in hours: {average('waited', '{:.1f}')}.")


def totals(jobs: list[dict]) -> list[str]:
    """All together, then per version of the factory. Names no repo."""
    versions = dict.fromkeys(job["version"] for job in jobs)
    return [line("all together", jobs),
            *(line(f"version {v}", [job for job in jobs if job["version"] == v]) for v in versions)]


def compare(jobs: list[dict]) -> list[str]:
    """The last ten against the ten before them."""
    last, before = jobs[-10:], jobs[-20:-10]
    if len(before) < 10:
        return ["- Too few jobs to tell: there are no ten earlier jobs to compare with."]
    then, now = (sum(job["right"] for job in ten) for ten in (before, last))
    verdict = "better" if now - then >= 3 else "worse" if then - now >= 3 else "too few jobs to tell"
    said = [f"- Right the first time: {verdict} ({then} of 10, now {now})."]
    for key, name in (("cost", "Cost"), ("minutes", "Working minutes")):
        old, new = _known(before, key), _known(last, key)
        if min(len(old), len(new)) < 5:
            said.append(f"- {name}: too few jobs to tell.")
            continue
        old, new = sum(old) / len(old), sum(new) / len(new)
        verdict = "worse" if new > old * 1.25 else "better" if new < old * 0.8 else "no clear difference"
        said.append(f"- {name}: {verdict}.")
    return said


def _ask(issue: str, config: dict, jobs: list[dict]) -> None:
    # Only this repo's lessons: another's could be quoted in the answer.
    earlier = []
    for other in lessons._gh_json("issue", "list", "--state", "all", "--label", lessons.LABEL,
                                  "--limit", "30", "--json", "number,comments"):
        earlier += [body[:600] for body in lessons._ours(other)
                    if body.startswith((lib.LESSON_HEADING, lib.NUMBERS_HEADING))]
    prompts = lessons.HARNESS / "prompts"
    numbers, since = "\n".join(totals(jobs)), "\n".join(compare(jobs))
    prompt = render(prompts.joinpath("numbers.md").read_text(encoding="utf-8"), {
        "NUMBERS": numbers, "SINCE": since, "LESSONS": "\n\n".join(earlier) or "none",
        "SETTINGS": "\n".join(f"{key}={config[key]}" for key in lessons.SETTINGS if key in config),
        **{name.upper(): prompts.joinpath(f"{name}.md").read_text(encoding="utf-8") for name in ("builder", "verifier")},
    })
    lib.log_event("numbers_asked", issue, {})  # before the call, so a failing one is not repeated
    result = lib.run_claude(prompt, "", "numbers", issue)
    answer = (result.stdout or "").strip()
    if result.returncode != 0 or not answer:
        lib.log_event("numbers_failed", issue, {"detail": (result.stderr or result.stdout or "")[-2000:]})
        return
    nothing = bool(re.fullmatch(r"\W*nothing\W*", answer, re.IGNORECASE))
    text = "Nothing." if nothing else answer[:4000].replace("@", "@\u200b")
    body = (f"{lib.NUMBERS_HEADING}\n\n{text}\n\n**Based on these numbers, all repos together**\n{numbers}"
            f"\n\n**The last ten jobs against the ten before**\n{since}")
    if problem := lessons.post(issue, body, label=not nothing):
        lib.log_event("numbers_failed", issue, {"detail": problem[-2000:]})


def ask_after_ten(issue: str, config: dict) -> None:
    """Asks if this issue's job completed a ten. Like lessons.learn, never gets in the way."""
    try:
        if lib.is_halted() or lib.is_paused() or lib.daily_limit_reached(config):
            return
        if any(e.get("event") == "numbers_asked" for e in lib.issue_events(issue)):
            return
        jobs = finished_jobs(logs())
        if jobs and len(jobs) % 10 == 0 and (jobs[-1]["repo"], jobs[-1]["issue"]) == (lib.REPO, str(issue)):
            _ask(issue, config, jobs)
    except (Exception, SystemExit) as error:  # SystemExit: a settings file that can't be used
        lib.log_event("numbers_failed", issue, {"detail": repr(error)[-2000:]})


def main() -> int:
    jobs = finished_jobs(by_repo := logs())
    repos = [line(repo or "this repo", [job for job in jobs if job["repo"] == repo]) for repo in by_repo]
    print("\n".join([*repos, *totals(jobs)]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
