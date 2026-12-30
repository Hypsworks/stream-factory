"""Looks whether a project's live site still works after a factory pull request of it is merged.
It opens only the LIVE_URLS of its repos/ settings file, without login or key, and undoes nothing.
Waiting is written to live.json, not slept through: other projects carry on, a restart loses nothing."""
from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import lib

CHECK_SECONDS = 15 * 60  # after the merge, for the checks on the merged commit
SETTLE_SECONDS = 120  # GitHub takes a moment to show them, and too early the old site still answers
TRIES, RETRY_SECONDS = 3, 60
STATE = lib.HARNESS_DIR / "live.json"


def addresses(file: str = "") -> tuple[dict[str, int], list[str]]:
    """{address: expected answer} from a project's settings file, and the entries that can't be used."""
    try:
        value = lib.load_config(file or lib.REPO_CONFIG, own_on_top=False).get("LIVE_URLS", "")
    except OSError:  # no settings file
        return {}, []
    good, bad = {}, []
    for entry in value.split():
        # https only, and no name or password in the address.
        found = re.fullmatch(r"(https://[^/?#@]+(?:[/?#]\S*)?)=([1-5]\d\d),?", entry)
        if found:
            good[found[1]] = int(found[2])
        else:
            bad.append(entry)
    return good, bad


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # a redirect is an answer of its own


def answer(url: str) -> str:
    """The status code the address answers with, or "no answer (...)"."""
    request = urllib.request.Request(url, headers={"User-Agent": "stream-factory"})
    try:
        with urllib.request.build_opener(_Stay).open(request, timeout=10) as response:
            return str(response.status)
    except urllib.error.HTTPError as error:
        error.close()
        return str(error.code)
    except (OSError, http.client.HTTPException, ValueError) as error:
        return f"no answer ({type(error).__name__})"


def before_review(issue) -> None:
    """Note what is wrong already, to tell it from what the change breaks."""
    urls, _ = addresses()
    if not urls:
        return
    wrong: dict[str, str] = {}
    for attempt in range(TRIES):
        if attempt:
            time.sleep(RETRY_SECONDS)
        got = {url: answer(url) for url in (wrong if attempt else urls)}
        wrong = {url: seen for url, seen in got.items() if seen != str(urls[url])}
        if not wrong or lib.is_halted():
            break
    lib.log_event("live_before", issue, {"wrong": wrong})


def read(file: Path) -> dict:
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _gh(*args: str):
    done = lib.run(["gh", *args], timeout=60)
    if done.returncode != 0:
        raise OSError((done.stderr or "gh failed").strip())
    return json.loads(done.stdout)


def _checks(job: dict) -> str | None:
    """None: wait longer. "": the checks on the merged commit are fine. Else what is wrong with them."""
    age = time.time() - job["merged"]
    commit = f"repos/{{owner}}/{{repo}}/commits/{job['sha']}"
    try:
        results = [(c["name"], c["conclusion"] if c["status"] == "completed" else "pending")
                   for c in _gh("api", f"{commit}/check-runs?per_page=100")["check_runs"]]
        results += [(s["context"], s["state"]) for s in _gh("api", f"{commit}/status?per_page=100")["statuses"]]
    except Exception as error:
        print(f"can't read the checks of {job['sha'][:7]}: {error}")
        return "The checks on the merged commit could not be read." if age >= CHECK_SECONDS else None
    running = [name for name, result in results if result == "pending"]
    if age < CHECK_SECONDS and (running or age < SETTLE_SECONDS):
        return None
    failed = [name for name, result in results if result not in ("pending", "success", "neutral", "skipped")]
    said = [f"Checks on the merged commit {what}: {', '.join(names)}."
            for what, names in (("failed", failed), ("did not finish in 15 minutes", running)) if names]
    return " ".join(said)


def _find_merged(state: dict) -> None:
    for pull in _gh("pr", "list", "--state", "merged", "--limit", "100",
                    "--json", "number,headRefName,isCrossRepository,mergedAt,mergeCommit"):
        issue = re.fullmatch(r"auto/issue-(\d+)", pull["headRefName"])
        number = str(pull["number"])
        if not issue or pull["isCrossRepository"] or number in state["done"] or number in state["pending"]:
            continue
        merged = datetime.fromisoformat(pull["mergedAt"].replace("Z", "+00:00")).timestamp()
        if merged >= state["since"]:  # nothing from before the setting was there
            state["pending"][number] = {"issue": issue[1], "sha": pull["mergeCommit"]["oid"], "merged": merged, "tries": 0, "next": 0, "got": {}}


def _step(number: str, state: dict, urls: dict[str, int]) -> None:
    """One merged pull request, as far as it can go without waiting."""
    job = state["pending"][number]
    if time.time() < job["next"]:
        return
    if "checks" not in job:
        checks = _checks(job)
        if checks is None:
            return
        job["checks"] = checks
    got = job["got"]
    for url, code in urls.items():
        if got.get(url) != str(code):  # what was right once stays right
            got[url] = answer(url)
    wrong = [url for url, code in urls.items() if got[url] != str(code)]
    job["tries"] += 1
    if wrong and job["tries"] < TRIES:
        job["next"] = time.time() + RETRY_SECONDS
        return
    issue, checks = job["issue"], job["checks"]
    del state["pending"][number]
    state["done"].append(number)
    ok = not wrong and not checks
    before = [e["wrong"] for e in lib.issue_events(issue) if e.get("event") == "live_before"]
    lines = [f"- {url} : expected {code}, got {got[url]}"
             + (f" (already wrong before the review: {before[-1][url]})" if before and url in before[-1] else "")
             for url, code in urls.items() if url in wrong or not wrong]
    state["last"] = {"at": time.time(), "ok": ok, "text": " ".join([checks, *(line[2:] for line in lines if wrong)]).strip()}
    STATE.write_text(json.dumps(state), encoding="utf-8")  # first, so it is never said twice
    lib.log_event("live_ok" if ok else "live_wrong", issue, {"pr": number, "got": got, "checks": checks})
    if ok:
        return
    text = "\n".join([f"After merging pull request #{number}:", *([checks] if checks else []), *lines, "",
                      "The factory undid nothing. If the change broke it, you can undo it on the factory's page: "
                      f"open issue {issue} and press \"Undo this change\"."])
    lib.run(["gh", "issue", "comment", issue, "--body", f"{lib.LIVE_HEADING}\n\n{text}"], timeout=60)
    lib.tell_about(issue, f"🔴 **Look at the live site.** {text}")


def check() -> None:
    """Carries on with what was merged. Called every round; a failure never stops the factory."""
    urls, bad = addresses()
    if not urls and not bad:
        STATE.unlink(missing_ok=True)  # set again later, it starts from then
        return
    state = {"since": time.time(), "done": [], "pending": {}, **read(STATE)}
    state["bad"] = bad
    try:
        if urls:
            _find_merged(state)
            for number in list(state["pending"]):
                _step(number, state, urls)
    except Exception as error:
        print(f"the live site was not checked: {error!r}")
    STATE.write_text(json.dumps(state), encoding="utf-8")
