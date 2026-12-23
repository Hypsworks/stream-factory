#!/usr/bin/env python3
"""Daemon loop tying scan/triage/build/verify/tune together. Each stage
runs on its own configurable interval (SCAN_INTERVAL_SECONDS,
TRIAGE_INTERVAL_SECONDS, BUILD_INTERVAL_SECONDS, TUNER_INTERVAL_SECONDS)
rather than all being gated behind one shared per-iteration cadence -- the
loop wakes on a short LOOP_TICK_SECONDS heartbeat and checks which stages
are actually due. Usage: run.py"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import lib

SCRIPTS_DIR = Path(__file__).parent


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


def due(stage: str, interval_seconds: int) -> bool:
    """A stage is due once its own interval has elapsed since its own last
    run. Last-run times are persisted in .harness/state.json (via
    lib.get_last_run/set_last_run), not an in-process counter -- so cadence
    survives a daemon restart (see issue #37: the old Tuner cycle counter
    didn't)."""
    if interval_seconds <= 0:
        return False
    return (time.time() - lib.get_last_run(stage)) >= interval_seconds


def main() -> int:
    config = lib.load_config(Path(__file__).parent.parent / "config.env")

    create_labels()

    while True:
        if lib.is_halted():
            print(f"Daemon halted: {lib.HALT_FILE.read_text(encoding='utf-8')}")
            print(f"Fix the issue, then: rm {lib.HALT_FILE}")
            return 1

        if run_stage("overseer.py").returncode != 0:
            lib.halt_daemon("overseer.py crashed, so no limits were being checked")
        if lib.is_halted():
            continue

        if lib.is_paused():
            print("paused: usage limit reached")
            time.sleep(lib.cfg_int(config, "LOOP_TICK_SECONDS"))
            continue

        lib.reset_daily_counters_if_new_day()
        lib.bump_counter("daily_cycles")

        if due("scan", lib.cfg_int(config, "SCAN_INTERVAL_SECONDS")):
            print("=== scan ===")
            run_stage("scan.py")
            lib.set_last_run("scan")

        if due("triage", lib.cfg_int(config, "TRIAGE_INTERVAL_SECONDS")):
            print("=== triage ===")
            run_stage("triage.py")
            lib.set_last_run("triage")

        if due("build", lib.cfg_int(config, "BUILD_INTERVAL_SECONDS")):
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

        time.sleep(lib.cfg_int(config, "LOOP_TICK_SECONDS"))


if __name__ == "__main__":
    sys.exit(main())
