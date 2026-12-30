#!/usr/bin/env python3
"""A page with what the factory is doing and what it used, for the person who runs it.
They can also file, start, hold, send back and merge issues there: it changes GitHub,
never the factory's own files. Only this computer can open it, because whoever can
open it can do all that, and it shows private repos. To reach it from elsewhere, put a login
in front and set PAGE_HOST in config.env. Start it in the folder run.py runs in.
Usage: page.py [port]"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import lib
import live
import plan
import run

PORT = 8791
GITHUB_SECONDS = 60
STAGES = {"build.py": "Building", "verify.py": "Checking and reviewing"}
# The first one an issue has counts: sent back, it can carry two for a moment.
STATES = ["in-progress", "in-review", "ready", "needs-approval", "needs-human", "awaiting-merge", "triage"]
FOR_YOU = {"awaiting-merge": "Ready to merge", "needs-approval": "Needs your OK to start", "needs-human": "Stuck, needs you"}
# What a person can do in each state. While the factory works on it: nothing.
ACTIONS = {"triage": ("start", "close"), "needs-approval": ("start", "close"), "ready": ("hold", "first", "close"),
           "needs-human": ("back", "close"), "awaiting-merge": ("merge", "back", "close"), "": ("close",)}
TOKENS = {"input_tokens": "New input", "cache_write_tokens": "Saved for reuse", "cache_read_tokens": "Reused", "output_tokens": "Written"}
DONE = ("verify_awaiting_merge", "verify_approve")
EVENTS = {"build_complete": "Built", "verify_awaiting_merge": "Approved, waits for a person", "verify_approve": "Approved and merged",
          "verify_reject_retry": "Sent back by the reviewer", "verify_reject_final": "Gave up after the last try",
          "verify_reject_gate": "Stopped by a safety check", "verify_error": "Review failed", "build_infra_failure": "Build failed",
          "build_needs_person": "The Builder needs a person",
          "build_push_failed": "Could not push", "closed_by_person": "Merged or closed by a person", "triage_complete": "Sorted",
          "usage_limit_pause": "Paused: Claude usage limit", "halt": "Factory stopped"}

_github: dict = {"at": 0.0, "repos": {}}
_github_lock = threading.Lock()


# --- reading ---

def read_log(folder: Path) -> list[dict]:
    events = []
    try:
        lines = (folder / ".harness" / "log.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    for line in lines:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass  # half a line: it is being written right now
    return events


def ask_github(target: dict) -> dict | None:
    """Open issues, open pull requests and merged work of one repo. None when GitHub can't be read."""
    asked = (["issue", "list", "--json", "number,title,labels,url,body"],
             ["pr", "list", "--json", "number"],
             ["pr", "list", "--state", "merged", "--json", "headRefName"])
    answers = []
    for args in asked:
        try:
            seen = subprocess.run(["gh", *args, "--limit", "500"], capture_output=True, encoding="utf-8", timeout=20, **target)
            answers.append(json.loads(seen.stdout))
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return None
    issues, pulls, merged = answers
    return {"issues": issues, "open": {str(i["number"]) for i in issues + pulls},
            "merged": {pull["headRefName"].removeprefix("auto/issue-") for pull in merged}}


def github(repos: dict[str, dict]) -> dict:
    with _github_lock:  # two open pages ask once
        if time.time() - _github["at"] >= GITHUB_SECONDS:
            with ThreadPoolExecutor(8) as pool:
                _github["repos"] = dict(zip(repos, pool.map(ask_github, repos.values())))
            _github["at"] = time.time()
        return _github["repos"]


def running_now() -> list[tuple[str, str, str, int]]:
    """(repo, issue, stage, seconds) for each build or review that runs at this moment."""
    listed = subprocess.run(["ps", "-eo", "pid=,etimes=,args="], capture_output=True, text=True).stdout
    found = []
    for line in listed.splitlines():
        pid, seconds, *command = line.split()
        script = next((i for i, part in enumerate(command[:3]) if Path(part).name in STAGES), None)
        if script is None or len(command) < script + 2 or "python" not in command[0]:
            continue
        try:
            env = Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue  # it just ended, or is somebody else's
        repo = next((Path(v.partition("=")[2]).stem for v in env if v.startswith("HARNESS_REPO_CONFIG=")), "")
        found.append((repo, command[script + 1], STAGES[Path(command[script]).name], int(seconds)))
    return found


def factory_state(config: dict) -> tuple[bool, str]:
    """Whether it can work right now, and why not."""
    if lib.is_halted():
        return False, f"Off: {lib.HALT_FILE.read_text(encoding='utf-8')}"
    if subprocess.run(["systemctl", "is-active", "-q", "stream-factory"]).returncode != 0:
        return False, "Off"
    if lib.is_paused():
        return False, f"Paused until {clock(lib._read_state()['paused_until'])}: Claude usage limit reached"
    if calls_today() >= lib.cfg_int(config, "MAX_DAILY_CLAUDE_CALLS"):
        return False, "Paused: daily limit reached, it carries on at midnight UTC"
    return True, "On"


def calls_today() -> int:
    state = lib._read_state()  # the count of an earlier day stays there until the next round
    return state.get("daily_claude_calls", 0) if state.get("date") == f"{datetime.now(timezone.utc):%Y-%m-%d}" else 0


# --- counting ---

def usage(calls: list[dict]) -> dict:
    """Totals of some claude_call lines."""
    total = {key: sum(int(c.get(key) or 0) for c in calls) for key in TOKENS}
    return {**total, "calls": len(calls), "all": sum(total.values()), "cost": sum(float(c.get("cost_usd") or 0) for c in calls)}


def jobs(repo: str, events: list[dict]) -> list[dict]:
    """One entry per issue that was built, with how it went."""
    by_issue = defaultdict(list)
    for event in events:
        by_issue[str(event.get("issue"))].append(event)
    result = []
    for issue, own in by_issue.items():
        names = Counter(e["event"] for e in own)
        if not names["build_complete"]:
            continue
        told = [e["event"] for e in own if e["event"] in EVENTS and e["event"] != "triage_complete"]
        finished = sum(names[name] for name in DONE)
        result.append({"repo": repo, "issue": issue, "at": own[-1]["ts"], "builds": names["build_complete"], "finished": finished > 0,
                       "rejected": names["verify_reject_retry"] + names["verify_reject_final"], "by_person": max(0, finished - 1),
                       "last": EVENTS[told[-1]], "pr": next((e["pr"] for e in own if str(e.get("pr")).startswith("https://")), ""),
                       **usage([e for e in own if e["event"] == "claude_call"])})
    return result


# --- showing ---

def own_page(repo: str, issue: dict) -> str:
    return f'<a href="/issue/{escape(repo)}/{issue["number"]}">{issue["number"]}. {escape(issue["title"])}</a>'


def clock(when: float | str) -> str:
    moment = datetime.fromisoformat(when.replace("Z", "+00:00")) if isinstance(when, str) else datetime.fromtimestamp(when, timezone.utc)
    return f"{moment.astimezone():%d %b %H:%M}"


def short(number: int) -> str:
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if number >= size:
            return f"{number / size:.1f}{unit}"
    return str(number)


def link(text: str, url: str) -> str:
    return f'<a href="{escape(url)}">{escape(text)}</a>' if url.startswith("https://github.com/") else escape(text)


def table(head: list[str], rows: list[list[str]], empty: str = "Nothing yet.") -> str:
    """Cells are HTML: escape what goes in. Headings that start with # are for numbers."""
    if not rows:
        return f"<p>{empty}</p>"
    number = [h.startswith("#") for h in head]
    top = "".join(f'<th scope="col"{" class=n" if n else ""}>{h.lstrip("#")}</th>' for h, n in zip(head, number))
    body = "".join("<tr>" + "".join(f'<td{" class=n" if n else ""}>{cell}</td>' for cell, n in zip(row, number)) + "</tr>" for row in rows)
    return f'<div class="scroll" tabindex="0"><table><thead><tr>{top}</tr></thead><tbody>{body}</tbody></table></div>'


def tiles(items: list[tuple[str, str]]) -> str:
    return "<dl>" + "".join(f"<div><dt>{escape(label)}</dt><dd>{escape(value)}</dd></div>" for value, label in items) + "</dl>"


def usage_table(name: str, groups: dict[str, list[dict]], bars: bool = False) -> str:
    totals = {key: usage(calls) for key, calls in groups.items()}
    most = max((t["cost"] for t in totals.values()), default=0) or 1
    return table([name, "#Calls", *(f"#{label}" for label in TOKENS.values()), "#All tokens", "#Value"], [
        [escape(key), str(t["calls"]), *(short(t[k]) for k in TOKENS), short(t["all"]),
         (f'<i style="width:{t["cost"] / most * 6:.2f}rem"></i>' if bars else "") + f'${t["cost"]:.2f}'] for key, t in totals.items()])


def plan_note(written: dict | None) -> str:
    return f'<p><small>The plan, written {clock(written["ts"])}:</small></p><pre>{escape(written["text"])}</pre>' if written else ""


def live_part(repos: dict[str, dict]) -> str:
    """When each project's live site was last looked at, for those with LIVE_URLS."""
    rows = []
    for name, target in repos.items():
        urls, bad = live.addresses(target["env"]["HARNESS_REPO_CONFIG"])
        if not urls and not bad:
            continue
        state = live.read(target["cwd"] / ".harness" / "live.json")
        last = state.get("last")
        result = ("All right" if last["ok"] else f"Wrong: {last['text']}") if last else "Not checked yet"
        result += " Waiting after a newer merge." if state.get("pending") else ""
        result += f" Not usable in LIVE_URLS: {' '.join(bad)}" if bad else ""
        rows.append([escape(name), clock(last["at"]) if last else "-", escape(result)])
    return f'<h2>Live sites</h2>{table(["Repo", "Last checked", "Result"], rows)}' if rows else ""


def page() -> str:
    config = lib.load_config(lib.CONFIG_FILE)
    repos = {Path(t["env"]["HARNESS_REPO_CONFIG"]).stem: t for t in run.repo_targets()}
    logs = {name: read_log(target["cwd"]) for name, target in repos.items()}
    seen = github(repos)
    unread = [name for name in repos if not seen.get(name)]
    working, on = running_now(), factory_state(config)
    done = sorted((job for name, events in logs.items() for job in jobs(name, events)), key=lambda j: j["at"], reverse=True)
    calls = [{**e, "repo": name} for name, events in logs.items() for e in events if e["event"] == "claude_call"]
    for job in done:  # the log only knows that a person closed it
        job["merged"] = job["issue"] in (seen.get(job["repo"]) or {"merged": ()})["merged"]
    total, finished = usage(calls), [job for job in done if job["finished"]]
    issues = {(name, str(i["number"])): i for name in repos for i in (seen.get(name) or {"issues": []})["issues"]}
    pulls = {(job["repo"], job["issue"]): job["pr"] for job in done}

    you, queue = [], []
    for (name, number), issue in sorted(issues.items(), key=lambda item: (item[0][0], *run.queue_order(item[1]))):
        labels = [label["name"] for label in issue["labels"]]
        state = state_of(issue)
        risk = next((label[5:] for label in labels if label.startswith("risk:")), "")
        row = [escape(name), own_page(name, issue)]
        if state in FOR_YOU:
            url = pulls.get((name, number), "") if state == "awaiting-merge" else ""
            you.append([*row, link(FOR_YOU[state], url), risk])
        elif state in ("ready", "triage") and not any((name, number) == job[:2] for job in working):
            # shortcut: a number that doesn't exist counts as closed here, run.py waits for it
            waits = [n for n in run.named_after(issue["body"]) if n in seen[name]["open"]]
            queue.append([*row, f"After {', '.join(waits)}" if waits else "Next in line" if state == "ready" else "Being sorted", risk])

    plans = {name: plan.read(target["cwd"] / ".harness") for name, target in repos.items()}
    now = "".join(
        f'<p class="now"><b>{stage}</b> {escape(name)} {own_page(name, issues[name, n]) if (name, n) in issues else escape(n)}'
        f' <small>for {seconds // 60} min</small></p>{plan_note(plans.get(name, {}).get(n))}'
        for name, n, stage, seconds in working) or "<p>Nothing right now.</p>"
    first_time = sum(job["builds"] == 1 for job in finished)
    reviews = [e for events in logs.values() for e in events if e["event"] == "jev_review"]
    risks = Counter(e.get("label", "").split(",")[0].removeprefix("risk:") for events in logs.values() for e in events if e["event"] == "triage_complete")
    by = lambda key: {k: [c for c in calls if key(c) == k] for k in dict.fromkeys(map(key, calls))}  # noqa: E731
    days = dict(sorted(by(lambda c: c["ts"][:10]).items(), reverse=True)[:14])
    news = sorted(((e, name) for name, events in logs.items() for e in events if e["event"] in EVENTS), key=lambda x: x[0]["ts"], reverse=True)[:20]
    since = f"Since {clock(min(c['ts'] for c in calls))}. " if calls else ""
    share = f"{first_time / len(finished):.0%}" if finished else "-"

    return html("Working" if working else "Idle" if on[0] else "Off", f"""<h1>Stream <b>Factory</b></h1>
<p class="{'on' if on[0] else 'off'}">{escape(on[1])}</p>
<p><small>As of {clock(time.time())}. Refreshes every 30 seconds, GitHub every minute.</small></p>
<p><a href="/new">New issue</a></p>
{f'<p class="off">Could not read GitHub for: {escape(", ".join(unread))}. Their issues and merges are missing below.</p>' if unread else ''}
<h2>Working on</h2>{now}
<h2>Waiting for you</h2>{table(["Repo", "Issue", "What", "Risk"], you, "Nothing.")}
<h2>In the queue</h2>{table(["Repo", "Issue", "When", "Risk"], queue, "Empty.")}
{live_part(repos)}<h2>Results</h2>
{tiles([(str(sum(job["merged"] for job in done)), "changes merged"), (str(len(finished)), "jobs approved by the reviewer"), (share, "of those right the first time"),
        (str(sum(j["builds"] for j in done)), "builds"), (str(sum(j["rejected"] for j in done)), "sent back by the reviewer"), (str(sum(j["by_person"] for j in done)), "redone after an approval")])}
<h2>Token usage</h2>
<p><small>{since}Value is what the tokens would cost at API prices, not a bill.</small></p>
{tiles([(f'{calls_today()} of {config["MAX_DAILY_CLAUDE_CALLS"]}', "Claude calls today (UTC)"), (short(total["all"]), "tokens in all"), (short(total["output_tokens"]), "tokens written"),
        (f'${total["cost"]:.2f}', "value"), (f'${total["cost"] / len(done):.2f}' if done else "-", "value per job")])}
<h3>Per day (UTC)</h3>{usage_table("Day", days, bars=True)}
<h3>Per repo</h3>{usage_table("Repo", by(lambda c: c["repo"]))}
<h3>Per kind of work</h3>{usage_table("Work", by(lambda c: {"build": "Build", "verify": "Review"}.get(c.get("stage"), str(c.get("stage")))))}
<h2>Small checks by Jev</h2>
{tiles([(str(sum(risks.values())), "issues sorted"), *((str(risks[r]), f"{r} risk") for r in ("low", "medium", "high")),
        (str(len(reviews)), "reviews helped with"), (str(sum(bool(e.get("doubts")) for e in reviews)), "of those with a doubt")])}
<h2>Latest jobs</h2>
{table(["Repo", "Issue", "Last news", "#Builds", "#Tokens", "#Value", "#When"], [[escape(j["repo"]), link(j["issue"], j["pr"]), "Merged" if j["merged"] else j["last"], str(j["builds"]), short(j["all"]), f"${j['cost']:.2f}", clock(j["at"])] for j in done[:20]])}
<h2>Latest events</h2>
{table(["#When", "Repo", "Issue", "What"], [[clock(e["ts"]), escape(name), escape(str(e.get("issue"))), EVENTS[e["event"]]] for e, name in news])}""", refresh=True)


def html(title: str, content: str, refresh: bool = False) -> str:
    again = '<meta http-equiv="refresh" content="30">' if refresh else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">{again}
<title>{escape(title)} - Stream Factory</title><style>{STYLE}</style></head><body><main>{content}</main></body></html>"""


# --- one issue, and what a person can do with it ---

class Refused(Exception):
    """Something a person asked for can't be done. The text is shown to them."""


def gh(target: dict, *args: str, said: str = "") -> str:
    try:
        done = subprocess.run(["gh", *args], input=said, capture_output=True, encoding="utf-8", errors="replace", timeout=30, **target)
    except subprocess.TimeoutExpired:
        raise Refused("GitHub took too long. Look at the issue before trying again: it may have worked.") from None
    if done.returncode != 0:
        raise Refused(f"GitHub said no: {done.stderr.strip()[:500]}")
    return done.stdout


def state_of(issue: dict) -> str:
    labels = [label["name"] for label in issue["labels"]]
    return next((s for s in STATES if f"state:{s}" in labels), "")


def pull_of(target: dict, number: str) -> dict:
    return json.loads(gh(target, "pr", "view", f"auto/issue-{number}", "--json",
                         "number,url,state,headRefOid,mergeable,statusCheckRollup,additions,deletions,changedFiles"))


def why_not_merge(pull: dict) -> str:
    """What stands in the way of merging, or ""."""
    if pull["state"] != "OPEN":
        return "The pull request is not open."
    if pull["mergeable"] != "MERGEABLE":
        return "It clashes with newer changes, or GitHub is still working that out."
    results = {check.get("conclusion") or check.get("state") or "" for check in pull["statusCheckRollup"] or []}
    if results & {"", "PENDING", "EXPECTED"}:
        return "A check outside the factory, such as a test build, is still running."
    if results - {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        return "A check outside the factory failed, such as a test build. Look at it on GitHub."
    return ""


def button(action: str, label: str, state: str, inside: str = "", extra: str = "") -> str:
    return (f'<form method="post"><input type="hidden" name="action" value="{action}"><input type="hidden" name="seen" value="{state}">'
            f"{extra}{inside}<button>{label}</button></form>")


# --- undoing a merged change ---

CHANGED = "The issue changed since you opened the page, so nothing was done. Open it again."
DATABASE = re.compile(r"(^|/)(migrations?|db|database|prisma|drizzle)/|\.(sql|prisma)$|schema", re.IGNORECASE)


def pulls_from(target: dict, branch: str, state: str) -> list[dict]:
    """Pull requests from this branch of the repo itself. A fork can name its branch anything, so those are
    never the factory's. The limit is high so that many of them can't push the real one off the list."""
    listed = json.loads(gh(target, "pr", "list", "--head", branch, "--state", state, "--limit", "1000",
                           "--json", "number,url,state,isCrossRepository"))
    return [pull for pull in listed if not pull["isCrossRepository"]]


def merged_pull(target: dict, number: str) -> int:
    """The newest merged pull request of this issue, or 0."""
    return max((pull["number"] for pull in pulls_from(target, f"auto/issue-{number}", "merged")), default=0)


def undo_of(target: dict, pull: int) -> str:
    """Where the pull request that undoes this one is, or "". One closed without merging doesn't count."""
    return next((other["url"] for other in pulls_from(target, f"undo/pr-{pull}", "all") if other["state"] != "CLOSED"), "")


def git(target: dict, folder: str | Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    # No hooks: they belong to the folder the factory builds in.
    command = ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.quotePath=false", *args]
    try:
        done = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=60, cwd=folder, env=target["env"])
    except subprocess.TimeoutExpired:
        raise Refused("Git took too long. Look at the issue before trying again: it may have worked.") from None
    if check and done.returncode != 0:
        raise Refused(f"Git said no: {done.stderr.strip()[:500]}")
    return done


def merged_commits(target: dict, folder: str, number: int, oid: str) -> list[str]:
    """What to give `git revert` to take out exactly this pull request, which ended up in main as `oid`.
    Refused when that is not certain: a part of it left behind would go unnoticed."""
    git(target, folder, "fetch", "origin", f"refs/pull/{number}/head")  # GitHub keeps it when the branch is gone
    head = git(target, folder, "rev-parse", "FETCH_HEAD").stdout.strip()
    parents = git(target, folder, "rev-list", "--parents", "-n1", oid).stdout.split()[1:]
    if parents[1:] == [head]:
        return ["-m1", oid]  # a merge commit: compared with main as it was before
    # Rebasing leaves out merges, such as those of "Update branch", and keeps the time each commit was
    # written. A squash is one new commit with a time of its own.
    written = git(target, folder, "log", "--no-merges", "--format=%at", head, f"^{oid}").stdout.split()
    landed = git(target, folder, "log", "--first-parent", f"-n{len(written)}", "--format=%at", oid).stdout.split()
    if len(parents) == 1 and written:
        if sorted(written) == sorted(landed):
            return [f"{oid}~{len(written)}..{oid}"]
        if not set(written) & set(landed):
            return [oid]
    raise Refused("Nothing was pushed. It is not certain which commits in main belong to this change, so it has to be undone by hand.")


def prepare_undo(target: dict, number: str, issue_url: str, pull_number: int) -> None:
    """Open a pull request that takes this one back out of the newest main. It never merges."""
    if undo_of(target, pull_number):
        return  # the issue's page links to it
    pull = json.loads(gh(target, "pr", "view", str(pull_number), "--json", "url,title,mergeCommit"))
    branch, clone = f"undo/pr-{pull_number}", target["cwd"]
    git(target, clone, "fetch", "--no-write-fetch-head", "origin", "main")  # a review reads its own FETCH_HEAD there
    with tempfile.TemporaryDirectory(prefix="factory-undo-") as temporary:
        copy = str(Path(temporary) / "copy")
        git(target, clone, "worktree", "add", "--detach", copy, "origin/main")
        try:
            newest = git(target, copy, "rev-parse", "HEAD").stdout.strip()  # a job can fetch a newer main meanwhile
            done = git(target, copy, "revert", "--no-edit", *merged_commits(target, copy, pull_number, pull["mergeCommit"]["oid"]), check=False)
            if done.returncode != 0:
                clashing = git(target, copy, "diff", "--name-only", "--diff-filter=U").stdout.split("\n")
                if any(clashing):
                    raise Refused(f"Later work touched the same lines, so nothing was pushed. These files clash: {', '.join(filter(None, clashing))}")
                raise Refused(f"Nothing was pushed. Git could not undo it, perhaps main no longer has the change: {(done.stderr or done.stdout).strip()[:500]}")
            files = git(target, copy, "diff", "--name-only", newest, "HEAD").stdout.splitlines()
            if not files:
                raise Refused("Main no longer has this change, so there is nothing to undo.")
            # A closed, unmerged try may have left the branch behind.
            git(target, copy, "push", "--force", "origin", f"HEAD:refs/heads/{branch}")
        finally:
            git(target, clone, "worktree", "remove", "--force", copy, check=False)
    database = [f"- `{name}`" for name in files if DATABASE.search(name)]
    body = "\n".join([
        f"This takes one change back out of `main`: {pull['url']}", f"It was made for this issue: {issue_url}", "",
        "An undo does not bring back data, and does not undo database changes, uploads or settings made outside the project.", "",
        *(["These changed files look like database changes. Check them before merging:", *database] if database
          else ["No changed file looks like a database change, going by the names."]),
        "", "Nothing changes until a person merges this."])
    gh(target, "pr", "create", "--head", branch, "--base", "main", f"--title=Undo: {pull['title']}", "--body-file", "-", said=body)


def undo_part(target: dict, issue: dict, number: str) -> str:
    pull = merged_pull(target, number)
    if not pull:
        return ""
    there = undo_of(target, pull)
    if there:
        return f"<p>{link('The pull request that undoes this change', there)}</p>"
    tick = ('<label class="tick"><input type="checkbox" name="sure" value="yes" required> '
            "Prepare a pull request that takes this change back out. Data and database changes stay.</label>")
    return button("undo", "Undo this change", f"{issue['state']} {state_of(issue)}", tick, f'<input type="hidden" name="pull" value="{pull}">')


def issue_page(repo: str, number: str, target: dict) -> str:
    issue = json.loads(gh(target, "issue", "view", number, "--json", "number,title,body,state,labels,url,comments"))
    state, closed = state_of(issue), issue["state"] != "OPEN"
    can = () if closed else ACTIONS.get(state, ())
    first = any(label["name"] == lib.FIRST for label in issue["labels"])
    review, blocks, change = "", "", ""
    if state == "awaiting-merge" and not closed:
        pull = pull_of(target, number)
        change = gh(target, "pr", "diff", str(pull["number"]))
        blocks = why_not_merge(pull)
        review = f"""<h2>The change</h2><p>{link(f"Pull request {pull['number']} on GitHub, with pictures", pull["url"])}</p>
<p>{pull["changedFiles"]} files, {pull["additions"]} lines added, {pull["deletions"]} removed.</p>
<details><summary>Show the code</summary><pre tabindex="0">{escape(change[:200_000])}</pre></details>"""
    said = '<label>{}<textarea name="text" rows="4" {}></textarea></label>'
    forms = {
        "start": lambda: button("start", "Approve: let the factory build it", state),
        "hold": lambda: button("hold", "Hold it", state),
        "first": lambda: button("first", "Back to the normal order" if first else "Do this first in its repo", state),
        "merge": lambda: f"<p>{blocks}</p>" if blocks else button(
            "merge", "Merge", state, '<label class="tick"><input type="checkbox" name="sure" value="yes" required> I read the change. Merging a website puts it live.</label>',
            f'<input type="hidden" name="head" value="{escape(pull["headRefOid"])}">'),
        "back": lambda: button("back", "Send it back" if state == "awaiting-merge" else "Try again", state,
                               said.format("What should change?", "required") if state == "awaiting-merge" else said.format("What should change? (if anything)", "")),
        "close": lambda: button("close", "Close it without doing it", state)}
    names = {**FOR_YOU, "ready": "In the queue" + (", first in its repo" if first else ""), "triage": "Being sorted", "in-progress": "The factory is building it", "in-review": "The factory is reviewing it"}
    talk = "".join(f'<article><small>{escape((c.get("author") or {}).get("login", "?"))}, {clock(c["createdAt"])}</small><pre>{escape(c["body"])}</pre></article>'
                   for c in reversed(issue["comments"]))
    return html(f"{repo} {number}", f"""<p><a href="/">Back to the overview</a></p>
<h1>{escape(issue["title"])}</h1>
<p>{escape(repo)}, {link(f"issue {number} on GitHub", issue["url"])}. <b>{"Closed" if closed else names.get(state, "Not sorted yet")}</b></p>
{"".join(forms[action]() for action in can)}{undo_part(target, issue, number)}
{review}<h2>The request</h2><pre>{escape(issue["body"] or "No text.")}</pre><h2>Comments, newest first</h2>{talk or "<p>None.</p>"}""")


def act(target: dict, number: str, form: dict[str, str]) -> None:
    issue = json.loads(gh(target, "issue", "view", number, "--json", "state,labels,url"))
    state, action, text = state_of(issue), form.get("action", ""), form.get("text", "").strip()
    if action == "undo":  # the issue is usually closed by now
        pull = merged_pull(target, number)
        if form.get("seen") != f"{issue['state']} {state}" or form.get("pull") != str(pull) or not pull:
            raise Refused(CHANGED)
        if form.get("sure") != "yes":
            raise Refused("Tick the box first.")
        return prepare_undo(target, number, issue["url"], pull)
    if issue["state"] != "OPEN" or state != form.get("seen") or action not in ACTIONS.get(state, ()):
        raise Refused(CHANGED)

    def move(new: str) -> None:
        old = [f"--remove-label={label['name']}" for label in issue["labels"] if label["name"].startswith("state:")]
        gh(target, "issue", "edit", number, *old, f"--add-label=state:{new}")

    if action == "start":
        move("ready")
    elif action == "hold":
        move("needs-approval")
    elif action == "first":
        first = any(label["name"] == lib.FIRST for label in issue["labels"])
        gh(target, "issue", "edit", number, f"--{'remove' if first else 'add'}-label={lib.FIRST}")
    elif action == "back":
        if text:
            gh(target, "issue", "comment", number, "--body-file", "-", said=text)
        elif state == "awaiting-merge":
            raise Refused("Say what should change.")
        move("ready")
    elif action == "close":
        gh(target, "issue", "close", number, "--reason", "not planned")
    elif action == "merge":
        pull = pull_of(target, number)
        blocks = why_not_merge(pull)
        if form.get("sure") != "yes" or blocks:
            raise Refused(blocks or "Tick the box first.")
        # Only what was on the page: with newer code GitHub refuses.
        gh(target, "pr", "merge", str(pull["number"]), "--squash", "--match-head-commit", form.get("head") or "none")


def new_page(repos: dict[str, dict]) -> str:
    options = "".join(f"<option>{escape(name)}</option>" for name in repos)
    return html("New issue", f"""<p><a href="/">Back to the overview</a></p><h1>New issue</h1>
<p>The factory sorts it within a few minutes. Low and medium risk starts by itself, high risk waits for your OK.</p>
<form method="post"><label>Repo<select name="repo" required><option value="">Pick one</option>{options}</select></label>
<label>Title<input name="title" required maxlength="200"></label>
<label>What should change, and when is it done? A line like "After: #12" makes it wait.<textarea name="text" rows="14" required></textarea></label>
<button>File it</button></form>""")


def file_issue(repos: dict[str, dict], form: dict[str, str]) -> str:
    """Files it without a label, so that the factory sorts it. Returns where its page is."""
    repo, title, text = form.get("repo", ""), form.get("title", "").strip(), form.get("text", "").strip()
    if repo not in repos or not title or not text:
        raise Refused("It needs a repo, a title and a text.")
    url = gh(repos[repo], "issue", "create", f"--title={title}", "--body-file", "-", said=text).strip()
    return f"/issue/{repo}/{url.rsplit('/', 1)[-1]}"


STYLE = """
:root{color-scheme:dark;--bg:#0f141b;--text:#dfe5ee;--dim:#9aa7b8;--line:#2a3340;--accent:#ffb454}
body{margin:0;background:var(--bg);color:var(--dim);font:15px/1.55 ui-monospace,"Cascadia Mono",Consolas,monospace}
main{max-width:70rem;margin:auto;padding:2rem 1.25rem 4rem}
h1,h2,h3,dd,td,.now{color:var(--text)}h1{font-size:2.2rem;margin:0}b{color:var(--accent)}
h2{font-size:1.35rem;margin:2.5rem 0 .75rem;padding-top:1rem;border-top:2px solid var(--accent)}h3{font-size:1rem;margin:1.5rem 0 .5rem}
p{margin:.4rem 0}a{color:var(--accent)}.now{font-size:1.1rem}
.on::before{content:"● ";color:#5fd38d}.off{color:#ff9b8f}.off::before{content:"▲ "}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(9.5rem,1fr));gap:1rem;margin:.75rem 0}
dl div{display:flex;flex-direction:column-reverse;justify-content:flex-end}dd{margin:0;font-size:1.7rem;font-weight:700}dt{font-size:.85rem}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.9rem}
th,td{text-align:left;padding:.4rem .9rem .4rem 0;border-bottom:1px solid var(--line);vertical-align:top}td:first-child{white-space:nowrap}th{color:var(--dim);font-weight:400}
.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;color:var(--text);margin:.3rem 0}details pre{white-space:pre;overflow-x:auto;font-size:.85rem}
article{border-top:1px solid var(--line);padding:.8rem 0}form{margin:1rem 0}label{display:block;margin:.8rem 0}summary{cursor:pointer;color:var(--accent)}
input:not([type=checkbox]),select,textarea{display:block;box-sizing:border-box;width:100%;margin-top:.3rem;padding:.5rem;font:inherit;color:var(--text);background:#18202b;border:1px solid #66758a;border-radius:4px}
button{font:inherit;font-weight:700;padding:.5rem 1rem;color:var(--bg);background:var(--accent);border:0;border-radius:4px;cursor:pointer}
td i{display:inline-block;height:.6rem;background:var(--accent);border-radius:0 3px 3px 0;margin-right:.6rem}
"""


class Handler(BaseHTTPRequestHandler):
    acting = threading.Lock()  # a double click must not do it twice

    def do_GET(self) -> None:
        self.answer(self.show)

    def do_POST(self) -> None:
        self.answer(self.do)

    def answer(self, work) -> None:
        # Another website can point its own name at this computer. The name gives it away.
        names = {"localhost", "127.0.0.1", lib.load_config(lib.CONFIG_FILE).get("PAGE_HOST")}
        if self.headers.get("Host", "").rsplit(":", 1)[0] not in names - {"", None}:
            return self.reply(403, "Not under this name.")
        try:
            work({Path(t["env"]["HARNESS_REPO_CONFIG"]).stem: t for t in run.repo_targets()})
        except Refused as error:
            self.reply(409, html("Not done", f'<h1>Not done</h1><p class="off">{escape(str(error))}</p><p><a href="{escape(self.path)}">Open it again</a></p>'))
        except (Exception, SystemExit) as error:  # SystemExit: a repo's settings are wrong
            print(repr(error), file=sys.stderr)
            self.reply(500, f"The page could not be made: {escape(str(error))}")

    def issue_in(self, repos: dict[str, dict]) -> tuple[str, str] | None:
        found = re.fullmatch(r"/issue/([^/]+)/([1-9]\d{0,8})", self.path)
        return (found[1], found[2]) if found and found[1] in repos else None

    def show(self, repos: dict[str, dict]) -> None:
        issue = self.issue_in(repos)
        if issue:
            self.reply(200, issue_page(*issue, repos[issue[0]]))
        elif self.path in ("/", "/new"):
            self.reply(200, page() if self.path == "/" else new_page(repos))
        else:
            self.reply(404, "Not here.")

    def do(self, repos: dict[str, dict]) -> None:
        # A form on another website can post here too, but the browser says where it stood.
        if self.headers.get("Origin", "").partition("://")[2] != self.headers["Host"]:
            return self.reply(403, "Only from this page itself.")
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 <= size <= 200_000:
            return self.reply(413, "Too long.")
        form = {key: values[0] for key, values in parse_qs(self.rfile.read(size).decode("utf-8", "replace").replace("%0D%0A", "%0A")).items()}
        issue, there = self.issue_in(repos), self.path
        if not issue and self.path != "/new":
            return self.reply(404, "Not here.")
        with self.acting:
            try:
                if issue:
                    act(repos[issue[0]], issue[1], form)
                else:
                    there = file_issue(repos, form)
            finally:
                _github["at"] = 0.0  # the overview asks GitHub again
        self.send_response(303)
        self.send_header("Location", there)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def reply(self, code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        for name, value in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                            ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass  # a line every 30 seconds helps nobody


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else PORT), Handler).serve_forever()
