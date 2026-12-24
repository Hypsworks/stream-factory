"""Once a day, saves the factory's totals to one file on the main branch of NUMBERS_REPO,
for a website to show. The file holds a date and four numbers, never a name. No AI call."""
from __future__ import annotations

import base64
import json
import re
import urllib.parse
from collections import defaultdict
from datetime import datetime, timezone

import lib
import stats

FACTORY_BRANCHES = ("auto/issue-", "tuner/")  # what build.py and tune.py open pull requests from


def _gh(*args: str, target: dict | None = None, **kwargs):
    return lib.run(["gh", *args], timeout=60, **(target or {}), **kwargs)  # a hanging call must not hold up jobs


def totals(targets: list[dict]) -> dict[str, int]:
    """Over all repos. Raises when one of them can't be read, rather than counting too little."""
    logs = stats.logs().values()
    # Older pull requests have no builds in the logs, so counting them would not add up.
    start = min((event["ts"] for events in logs for event in events if "ts" in event), default="9999")
    merged = set()  # by address, so two settings files for one repo count it once
    for target in targets or [{}]:
        listed = _gh("pr", "list", "--state", "merged", "--limit", "100000",
                     "--json", "url,headRefName,isCrossRepository,mergedAt", target=target)
        if listed.returncode != 0:
            raise OSError(f"can't list merged pull requests: {(listed.stderr or '').strip()}")
        # A fork can name its branch anything, so those are never the factory's.
        merged |= {pull["url"] for pull in json.loads(listed.stdout)
                   if pull["headRefName"].startswith(FACTORY_BRANCHES) and not pull["isCrossRepository"]
                   and pull["mergedAt"] >= start}
    builds = sent_back = 0
    for events in logs:
        by_issue = defaultdict(list)
        for event in events:
            by_issue[str(event.get("issue"))].append(event)
        builds += sum(event.get("event") == "build_complete" for event in events)
        sent_back += sum(stats.measure(own)["reviewer"] for own in by_issue.values())
    return {"merged": len(merged), "repos": len({url.rsplit("/pull/", 1)[0] for url in merged}),
            "builds": builds, "sentBack": sent_back}


def _save(repo: str, path: str, targets: list[dict]) -> str:
    """Returns why nothing was saved, or "". Raises when something can't be read."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return "NUMBERS_REPO must be owner/name"
    numbers = totals(targets)
    address = f"repos/{repo}/contents/{urllib.parse.quote(path)}"
    seen = _gh("api", f"{address}?ref=main")
    sha = {}
    if seen.returncode == 0:
        file = json.loads(seen.stdout)
        saved = json.loads(base64.b64decode(file["content"]))
        if any(type(saved[key]) is not int for key in numbers):
            raise ValueError("the saved file holds something else than numbers")
        if all(saved[key] == value for key, value in numbers.items()):
            return "no number changed"
        lower = [f"{key} {saved[key]} -> {value}" for key, value in numbers.items() if value < saved[key]]
        if lower:
            return f"lower than saved before: {', '.join(lower)}"
        sha = {"sha": file["sha"]}
    elif "HTTP 404" not in (seen.stderr or ""):  # 404: the first time
        raise OSError(f"can't read the saved file: {(seen.stderr or '').strip()}")
    text = json.dumps({"date": f"{datetime.now(timezone.utc):%Y-%m-%d}", **numbers}) + "\n"
    body = {"message": "Update the factory's numbers", "branch": "main",
            "content": base64.b64encode(text.encode()).decode(), **sha}
    sent = _gh("api", "-X", "PUT", address, "--input", "-", input=json.dumps(body))
    return "" if sent.returncode == 0 else f"GitHub refused the file: {(sent.stderr or '').strip()}"


def daily(config: dict, targets: list[dict]) -> None:
    """Does nothing without both settings. Never gets in the way of jobs: a failure is logged."""
    repo, path = config.get("NUMBERS_REPO", ""), config.get("NUMBERS_FILE", "")
    if not repo or not path or lib.is_halted():
        return
    today = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    state = lib._read_state()
    if state.get("numbers_day") == today:
        return
    lib._write_state({**state, "numbers_day": today})  # first, so a failure waits for tomorrow too
    try:
        why = _save(repo, path, targets)
    except (Exception, SystemExit) as error:  # SystemExit: a settings file that can't be used
        why = f"a number can't be read: {error!r}"
    print(f"numbers not saved: {why}" if why else "numbers saved")
    lib.log_event("numbers_not_saved" if why else "numbers_saved", "-", {"reason": why[-2000:]} if why else {})
