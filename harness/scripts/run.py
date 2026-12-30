#!/usr/bin/env python3
"""Daemon loop tying scan/triage/build/verify/tune together. Each stage
runs on its own configurable interval (SCAN_INTERVAL_SECONDS,
TRIAGE_INTERVAL_SECONDS, BUILD_INTERVAL_SECONDS, TUNER_INTERVAL_SECONDS)
rather than all being gated behind one shared per-iteration cadence -- the
loop wakes on a short LOOP_TICK_SECONDS heartbeat and checks which stages
are actually due.

Usage: run.py. With settings files in harness/repos/ it takes turns between
those repos; without them it works on the repo it was started in.
run.py --job my-site 7 works on issue 7 of repos/my-site.env only, then stops
(without repos/ files: run.py --job 7).
(--labels and --round are how it calls itself, once per repo.)"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows

import lessons
import lib
import live
import publish
import stats
import tryit

SCRIPTS_DIR = Path(__file__).parent
REPOS_DIR = SCRIPTS_DIR.parent / "repos"
JOB_MINUTES = 40
DAILY_LIMIT = "daily limit of Claude calls reached, the count starts again at midnight UTC"


def run_stage(name: str, *args: str) -> subprocess.CompletedProcess:
    """Runs a stage as a subprocess with output streamed live (not captured),
    matching how the bash daemon let each sub-script print straight through."""
    return subprocess.run([sys.executable, str(SCRIPTS_DIR / name), *args], text=True)


def extract_branch(build_result: subprocess.CompletedProcess) -> str | None:
    """Parses build.py's captured stdout for the branch name it prints as
    its final line -- only trustworthy when the subprocess succeeded and
    actually printed something."""
    lines = build_result.stdout.strip().splitlines()
    return lines[-1] if build_result.returncode == 0 and lines else None


def run_build_stage(issue: str, build_runner, verify_runner=run_stage) -> int:
    """Decides whether to hand a ready issue to the Builder and, if it
    produced a branch, chain into the Verifier. Pulled out of main()'s
    `while True` loop so the ready/no-ready and branch/no-branch paths can
    be exercised without running the daemon (see issue #76). Returns the
    Builder's exit code, or lib.CANT_START when there was nothing to build."""
    if issue:
        lib.log_event("work_started", issue)  # ends the time it waited for a person
        print(f"=== work: issue #{issue} ===")
        build_result = build_runner(issue)
        print(build_result.stdout + build_result.stderr)
        branch = extract_branch(build_result)
        if branch:
            verify_runner("verify.py", issue, branch)
        return build_result.returncode
    print("no ready issues")
    return lib.CANT_START


def named_after(body: str) -> list[str]:
    """The numbers on lines like "After: #7, #12"."""
    lines = re.findall(r"^[ \t]*after:?[ \t]*(#\d.*)$", body, re.IGNORECASE | re.MULTILINE)
    return re.findall(r"#(\d+)", " ".join(lines))


def waiting_for(body: str) -> list[str]:
    """Issues named there that aren't closed yet. One that can't be read counts
    as open, so a typo holds the work back instead of rushing it."""
    return [f"#{n}" for n in named_after(body)
            if lib.run(["gh", "issue", "view", n, "--json", "state", "-q", ".state"]).stdout.strip() not in ("CLOSED", "MERGED")]


def queue_order(issue: dict) -> tuple[bool, int]:
    return all(label["name"] != lib.FIRST for label in issue.get("labels", [])), issue["number"]


def next_issue(state: str, only: str = "") -> str:
    """The oldest open issue in this state that isn't waiting for another one, or "".
    One a person put first goes before the older ones."""
    listed = lib.run(["gh", "issue", "list", "--state", "open", "--label", f"state:{state}",
                      "--limit", "200", "--json", "number,body,labels"])
    for issue in json.loads(listed.stdout or "[]") if state == "ready" and listed.returncode == 0 else []:
        tryit.approve(str(issue["number"]), issue["body"])  # all of them, before one is chosen
    for issue in sorted(json.loads(listed.stdout or "[]") if listed.returncode == 0 else [], key=queue_order):
        number = str(issue["number"])
        if only and number != only:
            continue
        blockers = waiting_for(issue["body"]) if state == "ready" else []
        if not blockers:
            return number
        print(f"issue #{number} waits for {', '.join(blockers)}")
    return ""


def resume_review(issue: str, verify_runner=run_stage) -> bool:
    """Stages run one at a time, so an issue still in review here was
    interrupted (usage limit, crash). Finish it before building anything new."""
    if not issue:
        return False
    lib.log_event("work_started", issue)
    verify_runner("verify.py", issue, f"auto/issue-{issue}")
    return True


def create_labels() -> None:
    for name in ("type:auto-detected", lib.FIRST, "risk:low", "risk:medium", "risk:high", *(f"retry:{n}" for n in range(1, 10)),
                 *(f"state:{s}" for s in lib._STATES)):
        lib.run(["gh", "label", "create", name])  # fails harmlessly when it already exists


def tidy_merged() -> None:
    """A person merged (or closed) what was waiting for them: clear the label."""
    listed = lib.run(["gh", "issue", "list", "--state", "closed", "--label", "state:awaiting-merge", "--json", "number"])
    for issue in json.loads(listed.stdout or "[]") if listed.returncode == 0 else []:
        number = str(issue["number"])
        lib.run(["gh", "issue", "edit", number, "--remove-label", "state:awaiting-merge"])
        lib.log_event("closed_by_person", number, {})


def repo_targets() -> list[dict]:
    """Where and with which settings to run each repo in harness/repos/*.env."""
    targets = []
    for file in sorted(REPOS_DIR.glob("*.env")):
        config = lib.load_config(file, own_on_top=False)  # also read while working on another repo
        folder = Path(config.get("REPO_DIR", "")).expanduser()
        if not config.get("REPO_DIR") or not (folder / ".git").exists():
            raise SystemExit(f"{file}: REPO_DIR must be the folder of a git clone")
        env = {**os.environ, "HARNESS_DIR": str(folder / ".harness"), "HARNESS_SHARED": str(lib.HARNESS_DIR),
               "HARNESS_REPO_CONFIG": str(file.resolve())}
        if config.get("GH_CONFIG_DIR"):
            env["GH_CONFIG_DIR"] = str(Path(config["GH_CONFIG_DIR"]).expanduser())
        targets.append({"cwd": folder, "env": env})
    return targets


def due(stage: str, interval_seconds: int) -> bool:
    """A stage is due once its own interval has elapsed since its own last
    run. Last-run times are persisted in .harness/state.json (via
    lib.get_last_run/set_last_run), not an in-process counter -- so cadence
    survives a daemon restart (see issue #37: the old Tuner cycle counter
    didn't)."""
    if interval_seconds <= 0:
        return False
    return (time.time() - lib.get_last_run(stage)) >= interval_seconds


def one_round(config: dict, only: str = "") -> int:
    """Run whichever stages are due on one repo, or just build and verify one issue.
    Returns lib.CANT_START when that one issue can't be started, else 0."""
    if run_stage("overseer.py").returncode != 0:
        lib.halt_daemon("overseer.py crashed, so no limits were being checked")
    if lib.is_halted():
        return 0

    if not only:
        live.check()  # no Claude call, so no usage limit holds it up

    if lib.is_paused():
        print("paused: usage limit reached")
        return 0
    if lib.daily_limit_reached(config):
        print(DAILY_LIMIT)
        return 0

    if not only and due("scan", lib.cfg_int(config, "SCAN_INTERVAL_SECONDS")):
        print("=== scan ===")
        run_stage("scan.py")
        lib.set_last_run("scan")

    if not only and due("triage", lib.cfg_int(config, "TRIAGE_INTERVAL_SECONDS")):
        print("=== triage ===")
        run_stage("triage.py")
        lib.set_last_run("triage")

    code = 0
    if only or due("build", lib.cfg_int(config, "BUILD_INTERVAL_SECONDS")):
        tidy_merged()
        started = time.time()
        ready = next_issue("ready", only)  # first: it records what every ready issue says
        worked =next_issue("in-review", only)
        if not resume_review(worked):
            worked = ready
            # Captured (not streamed) like the old run.sh, which relied on
            # command substitution to grab build.sh's final printed line.
            code = run_build_stage(
                worked,
                lambda issue: lib.run([sys.executable, str(SCRIPTS_DIR / "build.py"), issue]),
            )
        if worked and code != lib.CANT_START:
            lib.log_event("job_worked", worked, {"seconds": round(time.time() - started)})
            lessons.learn(worked, config)
            stats.ask_after_ten(worked, config)
        lib.set_last_run("build")

    if not only and due("tune", lib.cfg_int(config, "TUNER_INTERVAL_SECONDS")):
        print("=== tune ===")
        run_stage("tune.py")
        lib.set_last_run("tune")
    return code if only and code == lib.CANT_START else 0


def only_one_at_a_time():
    """Two runs at once would build in the same clones. The lock ends with the process."""
    if not fcntl:
        return None  # shortcut: no guard on Windows, add msvcrt.locking if it ever runs there for real
    lock = open(lib.SHARED_DIR / "running.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("the factory is already running from this folder")
    return lock


def issue_status(number: str, target: dict) -> str:
    """"closed", its state label without "state:", or "" when it has none or can't be read."""
    seen = lib.run(["gh", "issue", "view", number, "--json", "state,labels"], **target)
    if seen.returncode != 0:
        raise SystemExit(f"can't read issue {number}: {(seen.stderr or '').strip()}")
    issue = json.loads(seen.stdout)
    states = [label["name"][6:] for label in issue["labels"] if label["name"].startswith("state:")]
    return "closed" if issue["state"] == "CLOSED" else states[0] if states else ""


def run_job(args: list[str], config: dict, targets: list[dict]) -> int:
    """Work on one issue until it needs a person or is done. 0 means there is something to merge, or it is merged."""
    repos = {Path(t["env"]["HARNESS_REPO_CONFIG"]).stem: t for t in targets}
    name, number = args if targets and len(args) == 2 else ("", args[0] if not targets and len(args) == 1 else "")
    if not re.fullmatch(r"[1-9]\d*", number) or (targets and name not in repos):
        raise SystemExit(f"usage: run.py --job {'<' + '|'.join(repos) + '> ' if repos else ''}<issue number>")
    target = repos.get(name, {})
    if lib.is_halted():
        raise SystemExit(f"the factory is stopped: {lib.HALT_FILE.read_text(encoding='utf-8')}\nTo allow it to run again: rm {lib.HALT_FILE}")

    status = issue_status(number, target)
    if status not in ("ready", "in-review"):
        raise SystemExit(f"issue {number} is not queued ({status or 'no state label'}); add the label state:ready")
    # Through the stop button, so it also ends an agent that hangs.
    timer = threading.Timer(JOB_MINUTES * 60, lib.halt_daemon, [f"issue {number} took longer than {JOB_MINUTES} minutes"])
    timer.daemon = True
    timer.start()
    try:
        while status in ("ready", "in-review"):
            lib.reset_daily_counters_if_new_day()
            lib.bump_counter("daily_cycles")
            code = subprocess.run([sys.executable, str(SCRIPTS_DIR / "run.py"), "--round", number], **target).returncode
            if lib.is_halted():
                print(f"stopped: {lib.HALT_FILE.read_text(encoding='utf-8')}")
                return 1
            if code == lib.CANT_START:
                print(f"issue {number} was not started, see above")
                return 1
            if code != 0:
                print("stopped: the round crashed")
                return 1
            status = issue_status(number, target)
            if status in ("ready", "in-review"):
                if lib.daily_limit_reached(config):  # waiting would run into the time limit, which stops everything
                    print(f"stopped: {DAILY_LIMIT}")
                    return 1
                time.sleep(lib.cfg_int(config, "LOOP_TICK_SECONDS"))
    finally:
        timer.cancel()
    pull = lib.run(["gh", "pr", "list", "--state", "all", "--head", f"auto/issue-{number}", "--json", "url", "-q", ".[0].url"], **target).stdout.strip()
    print(f"issue {number} is done: {status or 'no state label'} {pull}")
    return 0 if status in ("awaiting-merge", "closed") else 1


def main() -> int:
    config = lib.load_config(Path(__file__).parent.parent / "config.env")
    if sys.argv[1:] == ["--labels"]:
        create_labels()
        return 0
    if sys.argv[1:2] == ["--round"]:
        return one_round(config, *sys.argv[2:3])

    running = only_one_at_a_time()  # noqa: F841 -- held until this process ends
    targets = repo_targets()
    if sys.argv[1:2] == ["--job"]:
        return run_job(sys.argv[2:], config, targets)
    if sys.argv[1:]:
        raise SystemExit(__doc__)
    for target in targets:
        subprocess.run([sys.executable, str(SCRIPTS_DIR / "run.py"), "--labels"], **target)
    if not targets:
        create_labels()

    while True:
        if lib.is_halted():
            print(f"Daemon halted: {lib.HALT_FILE.read_text(encoding='utf-8')}")
            print(f"Fix the issue, then: rm {lib.HALT_FILE}")
            return 1

        lib.reset_daily_counters_if_new_day()
        lib.bump_counter("daily_cycles")

        for target in targets:
            if lib.is_halted():
                break
            print(f"--- {target['cwd'].name} ---", flush=True)
            if subprocess.run([sys.executable, str(SCRIPTS_DIR / "run.py"), "--round"], **target).returncode != 0:
                lib.halt_daemon(f"{target['cwd'].name}: its round crashed")
        if not targets:
            one_round(config)
        publish.daily(config, targets)

        if not lib.is_halted():
            time.sleep(lib.cfg_int(config, "LOOP_TICK_SECONDS"))


if __name__ == "__main__":
    sys.exit(main())
