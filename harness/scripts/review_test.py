#!/usr/bin/env python3
"""Reviews old versions with a known outcome again, to see whether a change to the Verifier helps.
Run it by hand, in the folder you start run.py in. It only reads the repos, their logs and GitHub.
Usage: review_test.py [--limit 20] [--model NAME] [--prompt FILE] [--yes]"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import lessons
import lib
import run
import stats
import verify

ANSWERS = {"good": "approve", "bad": "reject", "leave out": ""}  # what a person may write as a correction


def versions(events: list[dict]):
    """(expected, time of its build) for one job's versions with a known outcome."""
    built, last = "", None
    for event in events:
        name, reason = event.get("event"), str(event.get("reason", ""))
        if name == "build_complete":
            if last:  # changed after the reviewer or a person turned it down
                yield "reject", last[1]
            built, last = event["ts"], None
        elif name in ("verify_reject_retry", "verify_reject_final") and not reason.startswith(stats.CHECKS) and lib.TOGETHER not in reason:
            last = "reject", built or event["ts"]
        elif name in lessons.DONE:
            last = "approve", built or event["ts"]
    if last and last[0] == "approve":
        yield last


def repos() -> list[tuple[str, dict, Path]]:
    """Name, folder and settings, and log of every repo."""
    found = [(Path(t["env"]["HARNESS_REPO_CONFIG"]).stem, t, Path(t["env"]["HARNESS_DIR"]) / "log.jsonl")
             for t in run.repo_targets()]
    return found or [("", {"cwd": Path.cwd(), "env": {}}, lib.LOG_FILE)]


@contextlib.contextmanager
def inside(target: dict):
    """In this repo's folder, with its settings and GitHub sign-in."""
    folder, settings, env = os.getcwd(), lib.REPO_CONFIG, dict(os.environ)
    os.chdir(target["cwd"])
    lib.REPO_CONFIG = target["env"].get("HARNESS_REPO_CONFIG", "")
    os.environ.update(target["env"])
    try:
        yield
    finally:
        os.chdir(folder)
        lib.REPO_CONFIG = settings
        os.environ.clear()
        os.environ.update(env)


def _git(*args: str) -> str:
    """What git prints, or "" when it fails."""
    result = lib.run(["git", *args])
    return "" if result.returncode else result.stdout.strip()


def _last(before: str, *refs: str) -> str:
    tips = [tip for ref in refs if (tip := _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"))]
    return _git("rev-list", "-1", "--first-parent", f"--before={before}", *tips) if tips else ""


def find(case: dict) -> bool | None:
    """Adds commit, main as it was then and issue text. False when one can't be found, None when never merged."""
    branch = f"auto/issue-{case['issue']}"
    pulls = lib.run(["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "number,state"])
    seen = lib.run(["gh", "issue", "view", case["issue"], "--json", "title,body", "-q", '.title + "\\n\\n" + .body'])
    if pulls.returncode or seen.returncode:
        return False
    pulls = json.loads(pulls.stdout or "[]")
    if case["expected"] == "approve" and not any(pull["state"] == "MERGED" for pull in pulls):
        return None
    refs = [branch, f"origin/{branch}"]
    for pull in pulls:  # merging deletes the branch, but GitHub keeps the pull request's commits
        if lib.run(["git", "fetch", "-q", "origin", f"refs/pull/{pull['number']}/head"]).returncode == 0:
            refs.append(_git("rev-parse", "FETCH_HEAD"))
    commit, main = _last(case["ts"], *refs), _last(case["ts"], "origin/main")
    if not commit or not main or _git("merge-base", main, commit) in ("", commit):
        return False
    case.update(commit=commit, main=main, text=seen.stdout, id=f"{case['repo']}#{case['issue']}@{commit[:7]}")
    return True


def choose(found: list[dict], limit: int, corrections: dict) -> tuple[list[dict], int]:
    """Oldest first, so later jobs don't change the choice, as many bad as good where possible."""
    queues = {kind: [c for c in found if c["expected"] == kind] for kind in ("reject", "approve")}
    chosen, count, missing = [], {"reject": 0, "approve": 0}, 0
    while len(chosen) < limit and any(queues.values()):
        kind = min((k for k in queues if queues[k]), key=count.get)
        case = queues[kind].pop(0)
        with inside(case["target"]):
            got = find(case)
        missing += got is False
        if got and case["id"] in corrections:
            case["expected"] = ANSWERS[corrections[case["id"]]]
        if got and case["expected"]:
            chosen.append(case)
            count[case["expected"]] += 1
    return chosen, missing


def review(case: dict, template: str, model: str) -> str:
    """What the Verifier says about this version now: "approve", "reject", or why there is no verdict."""
    branch, repo = f"auto/issue-{case['issue']}", os.getcwd()
    with verify.without_hooks(), tempfile.TemporaryDirectory(prefix="factory-review-test-") as copy:
        os.chdir(copy)
        try:
            # Only the history up to this version: nothing later can be read from the copy.
            for command in (["init", "-q"], ["fetch", "-q", "--no-tags", repo, case["commit"], case["main"]],
                            ["checkout", "-q", "-b", branch, case["commit"]], ["branch", "-f", "main", case["main"]]):
                if lib.run(["git", *command]).returncode:
                    return "no temporary copy could be made"
            if Path(repo, "node_modules").is_dir():
                os.symlink(Path(repo, "node_modules"), "node_modules", target_is_directory=True)
            base = _git("merge-base", "main", branch)
            passed, output = verify.run_test_cmd(verify.detect_test_cmd())
            changed = _git("diff", "--name-only", base, branch).splitlines()
            code, _, pictures = verify.run_repo_check(changed) if passed else (1, "", {})
            if code:
                return "its tests or check don't pass here"
            # No "Try it": nobody has approved running those commands as the issue says them now.
            result = verify.ask_reviewer(case["issue"], branch, base, case["text"], output, "", pictures,
                                         lib.load_config(lib.CONFIG_FILE), template=template, model=model)[0]
            if result.returncode:
                return "the Verifier did not run"
            return "approve" if verify.approved(result.stdout) else "reject"
        except verify.tryit.Unprotected:
            return "its tests can't run protected here"
        finally:
            os.chdir(repo)


def compare(before: dict, now: dict) -> str:
    old = before["cases"]
    both = [case for case in now if case in old]
    right = [sum(cases[c]["got"] == cases[c]["expected"] for c in both) for cases in (old, now)]
    return "\n".join([f"Against the run of {before['date']} ({before['model']}, version {before['version']}): "
                      f"of {len(both)} cases in both, {right[0]} were right then, {right[1]} now.",
                      *(f"- {c}: {old[c]['got']} then, {now[c]['got']} now" for c in both if old[c]["got"] != now[c]["got"])])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name, options in (("--limit", {"type": int, "default": 20}), ("--model", {"default": ""}),
                          ("--prompt", {"help": "other instructions"}), ("--yes", {"action": "store_true"})):
        parser.add_argument(name, **options)
    args = parser.parse_args(argv)
    template = Path(args.prompt).read_text(encoding="utf-8") if args.prompt else ""
    running = run.only_one_at_a_time()  # noqa: F841 -- not during a job, and no job starts meanwhile
    file = lib.HARNESS_DIR / "review_cases.json"
    corrections = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    if wrong := [answer for answer in corrections.values() if answer not in ANSWERS]:
        raise SystemExit(f"{file}: use {', '.join(ANSWERS)}, not {wrong[0]!r}")
    logs = [(name, target, lib.issue_events(file=log)) for name, target, log in repos()]
    found = [{"repo": name, "target": target, "issue": issue, "expected": expected, "ts": ts}
             for name, target, events in logs
             for issue, own in stats._by_issue(events).items() for expected, ts in versions(own)]
    chosen, missing = choose(sorted(found, key=lambda c: (c["ts"], c["repo"], c["issue"])), args.limit, corrections)
    costs = [e["cost_usd"] for *_, events in logs for e in events
             if e.get("event") == "claude_call" and e.get("stage") == "verify" and "cost_usd" in e]
    about = f"about ${len(chosen) * sum(costs) / len(costs):.2f} at API prices" if costs else "cost unknown"
    print(f"{len(chosen)} reviews to do, {about} (from past reviews). Skipped, commit or issue not found: {missing}.")
    if not args.yes or not chosen:
        print("Nothing was reviewed. Add --yes to do it." if chosen else "There is nothing to review.")
        return 0

    calls, real = lib.HARNESS_DIR / "review_calls.jsonl", lib.LOG_FILE
    start = len(lib.issue_events(file=calls))
    done, unclear, config = {}, 0, lib.load_config(lib.CONFIG_FILE)
    lib.LOG_FILE = calls  # whatever a review logs stays out of the repos' logs
    try:
        for case in chosen:
            lib.reset_daily_counters_if_new_day()
            if lib.is_halted() or lib.is_paused() or lib.daily_limit_reached(config):
                print("Stopped: the daily limit or a usage limit is reached, or halt.lock is there.")
                break
            with inside(case["target"]):
                got = review(case, template, args.model)
            print(f"{case['id']}: expected {case['expected']}, got {got}", flush=True)
            if got in ("approve", "reject"):
                done[case["id"]] = {"expected": case["expected"], "got": got}
            else:
                unclear += 1
    finally:
        lib.LOG_FILE = real

    spent = [e for e in lib.issue_events(file=calls)[start:] if e.get("event") == "claude_call"]
    cost = sum(e.get("cost_usd", 0) for e in spent)
    for kind, name, verb in (("reject", "Bad", "rejected"), ("approve", "Good", "approved")):
        of = [c for c in done.values() if c["expected"] == kind]
        print(f"{name} versions {verb}: {sum(c['got'] == kind for c in of)} of {len(of)}")
    print(f"Cost: ${cost:.2f}. Without a verdict: {unclear}.")
    if done:
        results = lib.HARNESS_DIR / "review_results.jsonl"
        if earlier := lib.issue_events(file=results):
            print(compare(earlier[-1], done))
        record = {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), "version": lib.VERSION,
                  "model": ",".join(sorted({e["model"] for e in spent if e.get("model")})) or args.model,
                  "prompt": args.prompt or "", "cost": cost, "cases": done}
        with results.open("a", encoding="utf-8") as out:
            out.write(json.dumps(record) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
