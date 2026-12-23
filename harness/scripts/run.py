#!/usr/bin/env python3
"""Daemon loop tying scan/triage/build/verify/tune together. Each stage
runs on its own configurable interval (SCAN_INTERVAL_SECONDS,
TRIAGE_INTERVAL_SECONDS, BUILD_INTERVAL_SECONDS, TUNER_INTERVAL_SECONDS)
rather than all being gated behind one shared per-iteration cadence -- the
loop wakes on a short LOOP_TICK_SECONDS heartbeat and checks which stages
are actually due.

Usage: run.py. With settings files in harness/repos/ it takes turns between
those repos; without them it works on the repo it was started in.
(--labels and --round are how it calls itself, once per repo.)"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import lib

SCRIPTS_DIR = Path(__file__).parent
REPOS_DIR = SCRIPTS_DIR.parent / "repos"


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


def run_build_stage(issue_result, build_runner, verify_runner=run_stage) -> None:
    """Decides whether to hand a ready issue to the Builder and, if it
    produced a branch, chain into the Verifier. Pulled out of main()'s
    `while True` loop so the ready/no-ready and branch/no-branch paths can
    be exercised without running the daemon (see issue #76)."""
    issue = issue_result.stdout.strip()
    if issue and issue != "null":
        print(f"=== work: issue #{issue} ===")
        build_result = build_runner(issue)
        print(build_result.stdout + build_result.stderr)
        branch = extract_branch(build_result)
        if branch:
            verify_runner("verify.py", issue, branch)
    else:
        print("no ready issues")


def next_issue(state: str):
    return lib.run([
        "gh", "issue", "list", "--state", "open", "--label", f"state:{state}",
        "--limit", "1", "--json", "number", "-q", ".[0].number",
    ])


def resume_review(issue_result, verify_runner=run_stage) -> bool:
    """Stages run one at a time, so an issue still in review here was
    interrupted (usage limit, crash). Finish it before building anything new."""
    issue = issue_result.stdout.strip()
    if not issue or issue == "null":
        return False
    verify_runner("verify.py", issue, f"auto/issue-{issue}")
    return True


def create_labels() -> None:
    for name in ("type:auto-detected", "risk:low", "risk:high", *(f"retry:{n}" for n in range(1, 10)),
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
        config = lib.load_config(file)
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


def one_round(config: dict) -> None:
    """Run whichever stages are due on one repo."""
    if run_stage("overseer.py").returncode != 0:
        lib.halt_daemon("overseer.py crashed, so no limits were being checked")
    if lib.is_halted():
        return

    if lib.is_paused():
        print("paused: usage limit reached")
        return

    if due("scan", lib.cfg_int(config, "SCAN_INTERVAL_SECONDS")):
        print("=== scan ===")
        run_stage("scan.py")
        lib.set_last_run("scan")

    if due("triage", lib.cfg_int(config, "TRIAGE_INTERVAL_SECONDS")):
        print("=== triage ===")
        run_stage("triage.py")
        lib.set_last_run("triage")

    if due("build", lib.cfg_int(config, "BUILD_INTERVAL_SECONDS")):
        tidy_merged()
        if not resume_review(next_issue("in-review")):
            # Captured (not streamed) like the old run.sh, which relied on
            # command substitution to grab build.sh's final printed line.
            run_build_stage(
                next_issue("ready"),
                lambda issue: lib.run([sys.executable, str(SCRIPTS_DIR / "build.py"), issue]),
            )
        lib.set_last_run("build")

    if due("tune", lib.cfg_int(config, "TUNER_INTERVAL_SECONDS")):
        print("=== tune ===")
        run_stage("tune.py")
        lib.set_last_run("tune")


def main() -> int:
    config = lib.load_config(Path(__file__).parent.parent / "config.env")
    if sys.argv[1:] == ["--labels"]:
        create_labels()
        return 0
    if sys.argv[1:] == ["--round"]:
        one_round(config)
        return 0

    targets = repo_targets()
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

        if not lib.is_halted():
            time.sleep(lib.cfg_int(config, "LOOP_TICK_SECONDS"))


if __name__ == "__main__":
    sys.exit(main())
