#!/usr/bin/env python3
"""The numbers across jobs, from the logs, and after every ten finished jobs one question:
what change to the factory would help most? Never names or quotes another repo.
With --reviews: how often the reviews, and Jev's doubts in them, were right. Usage: stats.py [--reviews]"""
from __future__ import annotations

import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import lessons
import lib
from build import render

OVER = lessons.STOPPED | lessons.DONE
BUILT = {"build_complete", "build_infra_failure", "build_push_failed"}
CHECKS = ("REASON: the test suite fails", "REASON: `npm run", "REASON: gate check failed")  # sent back by a check, not the reviewer
# What can end a review. A verify_error does so after an approval (not merged), except for these reasons.
VERDICTS = {"verify_reject_retry", "verify_reject_final", "verify_awaiting_merge", "verify_approve", "verify_error"}
NO_VERDICT = ("verifier did not run", "git worktree add failed", "npm run check could not run")
BANDS = (("below 0.1", 0.0, 0.1), ("0.1 to 0.3", 0.1, 0.3), ("0.3 to 0.5", 0.3, 0.5))
ENOUGH = 30  # reviews with Jev before the numbers are worth tuning on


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
        if name in lessons.STOPPED | {"verify_awaiting_merge", "build_needs_person"}:
            since = _seconds(event)
    costs = [e["cost_usd"] for e in events
             if e.get("event") == "claude_call" and e.get("stage") != "numbers" and "cost_usd" in e]
    worked = [e["seconds"] for e in events if e.get("event") == "job_worked"]
    return {"right": not (stopped or reviewer or safety or person), "reviewer": reviewer, "person": person,
            "safety": safety, "cost": sum(costs) if costs else None,
            "minutes": sum(worked) / 60 if worked else None, "waited": sum(waits) / 3600 if waits else None}


def _by_issue(events: list[dict]) -> dict[str, list[dict]]:
    by_issue = defaultdict(list)
    for event in events:
        by_issue[str(event.get("issue"))].append(event)
    return by_issue


def reviews(events: list[dict]) -> list[dict]:
    """One job's reviews that ended in a verdict. "jev" is None when Jev wasn't asked and False when
    it gave no answer, "score" is its strongest (lowest) doubt, "back" that a person sent it back."""
    said, now, approval = [], {}, None
    for event in events:
        name = event.get("event")
        build = name == "claude_call" and event.get("stage") == "build"
        if name == "work_started":  # whatever was left unfinished has no verdict
            now = {}
        elif name == "jev_infra_failure":
            now.setdefault("jev", False)
        elif name == "jev_review":
            now.update(jev=True, score=min((event.get("doubts") or {}).values(), default=None))
        elif name == "claude_call" and event.get("stage") == "verify":
            now["cost"] = event.get("cost_usd")
        elif name in VERDICTS and now:
            if name != "verify_error" or event.get("reason") not in NO_VERDICT:
                review = {"jev": None, "score": None, "cost": None, **now,
                          "rejected": name.startswith("verify_reject"), "back": False}
                said.append(review)
                approval = None if review["rejected"] else review
            now = {}
        # Only a person has approved work built again.
        elif approval and (build or name in BUILT | {"build_checkout_failed"}):
            approval["back"], approval = True, None
    return said


def points_to(asked: list[dict]) -> str:
    """One sentence on what the reviews with a Jev answer say."""
    if len(asked) < ENOUGH:
        return f"Too few to tune on: {len(asked)} reviews with Jev, and it takes {ENOUGH}."
    approvals = [r for r in asked if not r["rejected"]]
    back = sum(r["back"] for r in approvals)
    if back and back * 5 >= len(approvals):  # one in five
        return f"Approvals are often sent back: a person sent back {back} of {len(approvals)}."
    doubted = [r for r in asked if r["score"] is not None]
    if not doubted:
        return "Jev has doubted nothing, so its doubts can't be judged."
    right = sum(r["rejected"] or r["back"] for r in doubted)
    verdict = "Doubts help" if right * 2 >= len(doubted) else "Doubts are mostly noise"
    return f"{verdict}: {right} of {len(doubted)} doubted reviews were rejected or sent back by a person."


def review_report(by_repo: dict[str, list[dict]]) -> str:
    """All repos together, and only numbers: this may be shown in public."""
    every = [r for events in by_repo.values() for own in _by_issue(events).values() for r in reviews(own)]
    asked = [r for r in every if r["jev"]]
    doubted = [r for r in asked if r["score"] is not None]

    def count(some: list[dict]) -> tuple[int, int, int]:
        rejected = sum(r["rejected"] for r in some)
        return rejected, len(some) - rejected, sum(r["back"] for r in some)

    names = ("The reviewer rejected it", "The reviewer approved it", "A person sent it back after an approval")
    columns = [count(asked), count(doubted), count([r for r in asked if r["score"] is None])]
    costs = _known(every, "cost")
    return "\n".join([
        f"Reviews with Jev: {len(asked)}", "",
        "| | Reviews | Jev doubted something | Jev doubted nothing |", "|---|---|---|---|",
        *(f"| {name} | {' | '.join(str(column[i]) for column in columns)} |" for i, name in enumerate(names)), "",
        "| Strongest doubt | Rejected | Approved | Sent back by a person |", "|---|---|---|---|",
        *(f"| {name} | {' | '.join(map(str, count([r for r in doubted if low <= r['score'] < high])))} |"
          for name, low, high in BANDS), "",
        f"Reviews where Jev gave no answer: {sum(r['jev'] is False for r in every)}",
        f"Average cost of a review: {f'${sum(costs) / len(costs):.2f}' if costs else 'not logged'}", "",
        points_to(asked)])


def finished_jobs(by_repo: dict[str, list[dict]]) -> list[dict]:
    """In the order they first finished."""
    jobs = []
    for repo, events in by_repo.items():
        for issue, own in _by_issue(events).items():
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
    nothing, text = lessons.read_answer(answer)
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
    if "--reviews" in sys.argv[1:]:
        print(review_report(logs()))
        return 0
    jobs = finished_jobs(by_repo := logs())
    repos = [line(repo or "this repo", [job for job in jobs if job["repo"] == repo]) for repo in by_repo]
    # Counted from the whole log: such a job may not be finished, and it is no rejection.
    needed = [f"- {repo or 'this repo'}: stopped {sum(e.get('event') == 'build_needs_person' for e in events)} times "
              "because the Builder needed a person." for repo, events in by_repo.items()]
    print("\n".join([*repos, *totals(jobs), *needed]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
