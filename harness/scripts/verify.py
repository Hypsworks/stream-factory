#!/usr/bin/env python3
"""Verifier agent driver. Usage: verify.py <issue_number> <branch>"""
from __future__ import annotations

import base64
import contextlib
import http.client
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import gate
import jev
import lib
import live
import plan
import tryit
from build import get_sent_back_feedback, render
from lib import npm_scripts

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

COPY_PREFIX = "factory-review-"  # names a review's temporary copy, so no one else's is ever removed
PROMPTS_DIR = Path(__file__).parent.parent / "prompts"
SCREENSHOT_DIR = ".harness-screenshots"
TESTS, CHECK, PROVE = "the tests", "`npm run check`", "`npm run prove`"
NO_FETCH = "main could not be fetched from GitHub"
# How gate.py's reasons start when another try can fix the work. Any other reason goes to a person.
GATE_RETRY = ("no test file changed", "diff too large (", "binary files too large (", "lint failed: ")


def _shallow_glob(pattern: str, max_depth: int = 4):
    for candidate in Path(".").glob(f"**/{pattern}"):
        parts = candidate.parts
        if "node_modules" in parts or ".git" in parts:
            continue
        if len(parts) <= max_depth:
            yield candidate


def _python_test_folders() -> list[Path]:
    """Every folder with test_*.py files, without those that discovery from a
    folder above already runs: it goes down through packages only."""
    found = {candidate.parent for candidate in _shallow_glob("test_*.py")}

    def reached_from_above(folder: Path) -> bool:
        while folder != folder.parent and (folder / "__init__.py").is_file():
            folder = folder.parent
            if folder in found:
                return True
        return False

    return sorted(folder for folder in found if not reached_from_above(folder))


def detect_test_cmd() -> list[list[str]]:
    """The commands that run the tests. Prefer an npm "test" script if present,
    else a run_tests.sh entrypoint, else one Python unittest run per folder with
    test_*.py files, searched a few levels deep to allow a nested harness/
    layout."""
    if "test" in npm_scripts():
        return [["npm", "test"]]
    for candidate in _shallow_glob("run_tests.sh"):
        return [["bash", str(candidate)]]
    return [["python", "-m", "unittest", "discover", "-s", str(folder), "-p", "test_*.py"]
            for folder in _python_test_folders()]


def run_test_cmd(cmds: list[list[str]]) -> tuple[bool, str]:
    """Run every command; the tests pass only when all of them do."""
    if not cmds:
        return False, "no test runner detected (checked package.json scripts.test, run_tests.sh and test_*.py)"
    runs = [(cmd, tryit.project_run(cmd)[0]) for cmd in cmds]
    if len(runs) == 1:
        result = runs[0][1]
        return result.returncode == 0, result.stdout + result.stderr
    # Failures go last: only the end of this is shown when the work is sent back.
    runs.sort(key=lambda run: run[1].returncode != 0)
    parts, failed = [], []
    for cmd, result in runs:
        folder = cmd[cmd.index("-s") + 1]
        parts.append(f"--- {folder} ---\n{result.stdout + result.stderr}")
        if result.returncode != 0:
            failed.append(folder)
    if failed:
        parts.append(f"Tests failed in: {', '.join(failed)}")
    return not failed, "\n".join(parts)


def run_repo_check(changed: list[str]) -> tuple[int, str, dict[str, bytes]]:
    """Run the target repo's own "check" script on the changed files, if it has
    one. Returns its exit code (0 fine, 1 the work is broken, anything else the
    check could not run), its output, and the pictures it saved."""
    if "check" not in npm_scripts():
        return 0, "", {}
    result, pictures = tryit.project_run(["npm", "run", "--silent", "check", "--", *changed], shots=SCREENSHOT_DIR)
    # Into this copy, for the reviewer. Never through a link the branch brought along.
    folder = tryit.fresh_folder(Path(SCREENSHOT_DIR))
    for name, data in pictures.items():
        if not (folder / name).is_dir():
            (folder / name).unlink(missing_ok=True)  # a link is replaced, not written through
            (folder / name).write_bytes(data)
    return result.returncode, result.stdout + result.stderr, pictures


def run_prove() -> str | None:
    """Run the target repo's own "prove" script, which breaks the project on purpose
    to show that its check notices. None without one, "" when it passes, else the
    last lines of its output."""
    if "prove" not in npm_scripts():
        return None
    # One stream, so the last lines really are the last ones printed.
    result, _ = tryit.project_run(["npm", "run", "--silent", "prove"], merge=True)
    if result.returncode == 0:
        return ""
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    return "\n".join(output.splitlines()[-20:])[-1500:] or "(it printed nothing)"


def newest_main() -> tuple[str, str]:
    """The commit main is at on GitHub, or "" and why it can't be fetched."""
    fetched = lib.run(["git", "fetch", "origin", "main"])
    if fetched.returncode != 0:
        return "", (fetched.stderr or fetched.stdout or "git fetch failed").strip()
    return lib.run(["git", "rev-parse", "FETCH_HEAD"]).stdout.strip(), ""


def switch_to(commit: str) -> None:
    """Put the review's temporary copy on this commit, without moving any branch."""
    switched = lib.run(["git", "checkout", "-q", "-f", "--detach", commit])
    if switched.returncode != 0:  # testing whatever is there instead would prove nothing
        raise RuntimeError(f"can't check out {commit}: {switched.stderr}")
    lib.run(["git", "clean", "-fdq", "-e", "node_modules"])


def run_checks(names: list[str], changed: list[str]) -> tuple[str, int, str]:
    """The first of these that does not pass here: (name, exit code, output), else ("", 0, "")."""
    for name in names:
        if name == TESTS:
            passed, output = run_test_cmd(detect_test_cmd())
            code = 0 if passed else 1
        elif name == CHECK:
            code, output, _ = run_repo_check(changed)
        else:
            output = run_prove() or ""
            code = 1 if output else 0
        if code:
            return name, code, output
    return "", 0, ""


def test_together(branch_sha: str, main_sha: str, changed: list[str], prove: bool) -> tuple[str, str, str]:
    """Combine the branch with the newest main, only to test it: nothing is committed or pushed.
    Returns ("", "", "") when fine, else ("reject" or "stop", why, output)."""
    newest = f"{lib.TOGETHER} (`{main_sha[:7]}`)"
    switch_to(branch_sha)
    merged = lib.run(["git", "merge", "--no-commit", "--no-ff", main_sha])
    if merged.returncode != 0:
        conflicts = lib.run(["git", "diff", "--name-only", "--diff-filter=U"]).stdout.splitlines()
        if not conflicts:
            return "stop", "main could not be combined with the branch", merged.stderr or merged.stdout
        return "reject", f"{newest}, these files are in conflict: {', '.join(conflicts)}", ""
    name, code, output = run_checks([TESTS, CHECK, PROVE] if prove else [TESTS, CHECK], changed)
    if not name:
        return "", "", ""
    if code != 1:
        return "stop", f"{name} could not run {newest}", output
    switch_to(main_sha)
    existing = [f for f in changed if Path(f).is_file()]  # the job's new files are not on main
    # Without any tests on main (this job adds the first), main is not what is broken.
    alone = "" if name == TESTS and not detect_test_cmd() else run_checks([name], existing)
    if alone and alone[0]:
        return "stop", f"main (`{main_sha[:7]}`) fails {name} by itself, so this is not the job's fault", alone[2]
    return "reject", f"{newest}, {name} failed, though the branch by itself passed", output


def publish_pictures(pr: str, issue, sha: str, pictures: dict[str, bytes]) -> None:
    """Show the pictures on the pull request. gh can't attach images to a comment,
    so they go on a "screenshots" branch. Never blocks a merge."""
    if not pictures:
        return
    lib.run(["gh", "api", "repos/{owner}/{repo}/git/refs", "-f", "ref=refs/heads/screenshots", "-f", f"sha={sha}"])  # fails harmlessly when it exists
    lines = []
    for name, data in pictures.items():
        body = json.dumps({"message": f"Screenshot for #{issue}", "branch": "screenshots",
                           "content": base64.b64encode(data).decode()})
        sent = lib.run(["gh", "api", "-X", "PUT", f"repos/{{owner}}/{{repo}}/contents/issue-{issue}/{sha[:7]}/{name}",
                        "--input", "-", "-q", ".content.html_url"], input=body)
        if sent.returncode == 0:
            lines.append(f"**{name}**\n\n![{name}]({sent.stdout.strip()}?raw=true)")
        else:
            lib.log_event("screenshot_failed", issue, {"name": name, "detail": (sent.stderr or "")[-500:]})
    if lines:
        lib.run(["gh", "pr", "comment", pr, "--body", "What it looks like:\n\n" + "\n\n".join(lines)])


def approved(output: str) -> bool:
    """Exactly one verdict line, and it says APPROVE. A plain substring check
    would also merge a rejection that quotes the words."""
    return re.findall(r"^[`*]*VERDICT: (APPROVE|REJECT)\b", output, re.MULTILINE) == ["APPROVE"]


def ask_jev(issue, base: str, branch: str, issue_text: str, key: str) -> tuple[dict[str, float] | None, list[str]]:
    """Requirements Jev doubts are met (None when it gave no answer), and those it
    can't judge because they ask for tests. A doubt is a hint for the reviewer,
    not a verdict: Jev misses mistakes and can be wrong."""
    names = lib.run(["git", "diff", "--name-only", base, branch]).stdout.splitlines()
    code = [name for name in names if not lib.is_test_file(name)]
    change = lib.run(["git", "diff", base, branch, "--", *code]).stdout if code else ""
    no_answer = (OSError, http.client.HTTPException, ValueError, KeyError, TypeError)
    try:
        doubts = jev.unmet(issue_text, change, key)
    except no_answer as error:  # no answer is never a "yes"
        lib.log_event("jev_infra_failure", issue, {"detail": repr(error)[-2000:]})
        return None, []
    about_tests = {}
    for point in list(doubts):
        try:
            tests = jev.about_tests(point, key)
        except no_answer as error:  # the doubt stays
            lib.log_event("jev_infra_failure", issue, {"detail": repr(error)[-2000:]})
            continue
        if tests >= 0.5:
            about_tests[point] = {"met": doubts.pop(point), "tests": tests}
    lib.log_event("jev_review", issue, {"model": jev.MODEL, "doubts": doubts, "about_tests": about_tests})
    return doubts, list(about_tests)


def outside_checks(pr: str) -> tuple[list[str], list[str]]:
    """Checks other services run on the pull request, such as a Cloudflare test
    build: links to the ones that failed, and to the ones still running after two minutes."""
    failed, running = [], []
    for attempt in range(9):
        seen = lib.run(["gh", "pr", "view", pr, "--json", "statusCheckRollup", "-q", ".statusCheckRollup"])
        try:
            checks = json.loads(seen.stdout or "[]") or []
        except json.JSONDecodeError:
            checks = []
        failed, running = [], []
        for check in checks:
            result = check.get("conclusion") or check.get("state") or ""
            link = f"[{check.get('name') or check.get('context')}]({check.get('detailsUrl') or check.get('targetUrl')})"
            if result in ("", "PENDING", "EXPECTED"):
                running.append(link)
            elif result not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                failed.append(link)
        if not running or lib.is_halted():
            break
        if attempt < 8:
            time.sleep(15)
    return failed, running


def report(issue, base: str, branch: str, checked: bool, doubts: dict[str, float] | None, about_tests: list[str], proved: str | None, failed: list[str], running: list[str], tested: str, tried: str) -> str:
    """What was done and why (the Builder's words), what was checked, and what it took (from the log)."""
    events = lib.issue_events(issue)
    calls = [e for e in events if e.get("event") == "claude_call"]
    told = [e["report"] for e in events if e.get("event") == "build_complete" and e.get("report")]
    if not told:
        told = [lib.run(["git", "log", "--reverse", "--format=%B", f"{base}..{branch}"]).stdout.strip()]
    lines = [told[-1], "", "### Checked", "- The tests pass.", tested]
    if tryit.ran_open:
        lines.append("- ⚠️ **The tests ran without protection** (`OPEN_TESTS=true`), as did any `check` and `prove`: "
                     "they could use the network and whatever the factory's user can.")
    if checked:
        lines.append("- The project's own check (`npm run check`) passes.")
    lines.append("- A second agent, which only sees the result, approved it.")
    if proved == "":
        lines.append("- Breaking the project on purpose is still noticed (`npm run prove`).")
    elif proved:
        fence = "`" * 8
        lines += ["- ⚠️ **`npm run prove` failed**, so the project's check may no longer notice when something breaks. "
                  "Its last lines:", "", fence, proved, fence, ""]
    if doubts is None:
        lines.append("- Jev did not answer, so its check was skipped.")
    elif not doubts and not about_tests:
        lines.append("- Jev found every requirement met in the code.")
    else:
        lines += [f"- ⚠️ **Jev doubts this one, the reviewer does not:** {point}" for point in doubts]
    if about_tests:
        # An issue without a list is one requirement with line breaks in it.
        named = " · ".join(" ".join(point.split()) for point in about_tests)
        lines.append(f"- Jev can't judge these, as it doesn't see the tests: {named}")
    lines += [f"- ⚠️ **Failed outside the factory: {link}.** Look at it before merging." for link in failed]
    lines += [f"- Still running: {link}." for link in running]
    lines += ["", "### Tried for real", tried, "", "### Changed files"]
    for row in lib.run(["git", "diff", "--numstat", base, branch]).stdout.splitlines():
        added, removed, name = row.split("\t")
        lines.append(f"- `{name}` (+{added} −{removed})")
    changed = lib.run(["git", "diff", "--name-only", "--no-renames", base, branch]).stdout.splitlines()
    lines += ["", plan.compare(issue, changed)]
    models = ", ".join(sorted({e["model"] for e in calls if e.get("model")})) or "model not recorded"
    tries = [e for e in calls if e.get("stage") == "build"]
    builds, how = len(tries), f" with {models}"
    if len({e.get("asked", "") for e in tries}) > 1:  # not "model": helper models would make tries differ
        runs = [(name, len(list(same))) for name, same in
                itertools.groupby(e.get("asked") or e.get("model") or "model not recorded" for e in tries)]
        how = " (" + ", then ".join(name + {1: "", 2: " twice"}.get(n, f" {n} times") for name, n in runs) + ")"
    lines += ["", f"Built in {builds} {'try' if builds == 1 else 'tries'}{how}, about "
              f"${sum(e.get('cost_usd', 0) for e in calls):.2f} at API prices."]
    return "\n".join(lines)


def earlier_reasons(issue) -> str:
    """What earlier rounds were sent back for, by the factory or by a person, or "" on a first try."""
    reasons = [e["reason"] for e in lib.issue_events(issue)
               if e.get("event") in ("verify_reject_retry", "verify_reject_final") and e.get("reason")]
    person = get_sent_back_feedback(issue)
    for reason in reasons:  # our own rejections are comments too: once is enough
        person = person.replace(reason, "")
    if person.strip():
        reasons.append(f"Sent back by a person:\n{person.strip()}")
    return "\n\n".join(reasons)


def reject(issue, config: dict, reason: str) -> int:
    """Send the work back to the Builder, or to a person once retries run out."""
    new_retry, tries = lib.get_retry_count(issue) + 1, lib.cfg_int(config, "MAX_RETRIES")
    lib.run(["gh", "issue", "comment", str(issue), "--body", reason])
    if new_retry >= tries:
        lib.ask_person(issue, f"It was sent back {tries} times. The comment above has the last reason.", "")
        lib.log_event("verify_reject_final", issue, {"reason": reason})
    else:
        lib.set_retry_count(issue, new_retry)
        lib.set_state_label(issue, "ready")
        lib.log_event("verify_reject_retry", issue, {"reason": reason, "retry": str(new_retry)})
    print("REJECTED")
    return 1


def stop(issue, reason: str, detail: str) -> int:
    """Something other than the code went wrong: a person has to look."""
    lib.ask_person(issue, f"Something other than the code went wrong: {reason}.", detail)
    lib.log_event("verify_error", issue, {"reason": reason, "detail": detail[-2000:]})
    print(f"ERROR: {reason}: {detail}")
    return 1


def changed_test_files(base: str, branch: str) -> list[str]:
    names = lib.run(["git", "diff", "--name-only", base, branch]).stdout.splitlines()
    return [f for f in names if f and lib.is_test_file(f)]


def pre_fix_test_output(base: str, branch: str, test_files: list[str]) -> str:
    """Revert source to the pre-fix commit while keeping the new/changed test
    files at their post-fix content, then run just those test files. (The
    old bash version reverted the test files too via `checkout base -- .`,
    which made this check meaningless for anything but a brand-new test
    file -- see issue #2.)

    `git checkout base -- .` only *updates* paths that exist in `base`; it
    never deletes paths that are absent from `base` but present in the
    branch's working tree. So any file the fix newly added (e.g. a new
    module the fix's logic lives in) would survive the "revert to base"
    step untouched, leaving the pre-fix run still exercising post-fix
    source -- see issue #10. Explicitly remove those added paths before
    running the pre-fix tests.
    """
    if not test_files:
        return "pre-fix run skipped (no isolated test target configured)"

    lib.run(["git", "checkout", base, "--", "."])
    added = [
        f for f in lib.run(
            ["git", "diff", "--name-only", "--diff-filter=A", base, branch]
        ).stdout.splitlines()
        if f
    ]
    if added:
        lib.run(["git", "rm", "-f", "--ignore-unmatch", "--", *added])
    lib.run(["git", "checkout", branch, "--", *test_files])

    chunks = []
    for f in test_files:
        if not Path(f).is_file():
            continue
        if f.endswith(".sh"):
            result = tryit.project_run(["bash", f])[0]
        elif f.endswith(".py"):
            # Dispatch through unittest (matching detect_test_cmd()'s own
            # convention) instead of `python f`, which only executes tests
            # for files with an `if __name__ == "__main__"` guard -- a
            # discovery-style file (TestCase subclass, no guard) would
            # otherwise just get imported, run zero assertions, and exit 0
            # with no output (issue #52).
            module = f[:-len(".py")].replace("\\", "/").replace("/", ".")
            result = tryit.project_run(["python", "-m", "unittest", module])[0]
        else:
            # Use the repo's own test runner; not every JavaScript repo has Jest.
            result = tryit.project_run(["npm", "test", "--", f] if detect_test_cmd() == [["npm", "test"]] else ["npx", "jest", f])[0]
        chunks.append(f"--- {f} ---\n{result.stdout + result.stderr}")

    lib.run(["git", "checkout", branch, "--", "."])
    return "\n".join(chunks)


def ask_reviewer(issue, branch: str, base: str, issue_text: str, test_output: str, material: str,
                 pictures: dict[str, bytes], config: dict, earlier: str = "", template: str = "", model: str = ""):
    """The Verifier's answer on the checked-out branch, and what Jev said first. Also used by review_test.py."""
    pre_fix_output = pre_fix_test_output(base, branch, changed_test_files(base, branch))
    doubts, about_tests = ask_jev(issue, base, branch, issue_text, config.get("TYPESAFE_API_KEY", ""))
    values = {
        "ISSUE_NUMBER": str(issue), "BRANCH_NAME": branch, "BASE": base, "ISSUE_TEXT": issue_text,
        "TEST_OUTPUT": test_output, "PRE_FIX_TEST_OUTPUT": pre_fix_output, "GATE_RESULT": "PASS", "TRIED": material,
        "EARLIER": earlier,
        "DOUBTS": "\n".join(f"- {point}" for point in doubts or []) or "none",
        "SCREENSHOTS": ", ".join(f"{SCREENSHOT_DIR}/{name}" for name in pictures) or "none",
    }
    template = template or PROMPTS_DIR.joinpath("verifier.md").read_text(encoding="utf-8")
    verdict = lib.run_claude(
        render(template, values), "Bash(git diff:*),Bash(git log:*),Bash(git show:*),Read,Grep,Glob",
        "verify", issue, model=model,
    )
    return verdict, doubts, about_tests


@contextlib.contextmanager
def without_hooks():
    """No git command in here runs hooks: with a core.hooksPath inside the project (husky), they are the change's own."""
    before, n = dict(os.environ), int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    os.environ.update({"GIT_CONFIG_COUNT": str(n + 2), f"GIT_CONFIG_KEY_{n}": "core.hooksPath", f"GIT_CONFIG_VALUE_{n}": os.devnull,
                       f"GIT_CONFIG_KEY_{n + 1}": "core.fsmonitor", f"GIT_CONFIG_VALUE_{n + 1}": "false"})
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


@contextlib.contextmanager
def review_lock(branch: str):
    """Held while a review of this branch runs. Yields True when no other one does.
    The system releases it when the process ends, however it ends."""
    if not fcntl:
        yield False  # shortcut: no guard on Windows, so a copy that still exists is left alone there
        return
    folder = lib.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip()
    with open(Path(folder) / f"{COPY_PREFIX}{branch.replace('/', '-')}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def remove_copy(path: str) -> None:
    """Remove a review's temporary copy, and make git forget it, so its branch is free again."""
    # Forced twice: a copy cut off while git was making it is still locked.
    if lib.run(["git", "worktree", "remove", "--force", "--force", path]).returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        lib.run(["git", "worktree", "unlock", path])  # prune skips locked ones
        lib.run(["git", "worktree", "prune"])


def remove_leftovers(branch: str) -> None:
    """Remove what earlier, cut-off reviews of this branch left behind. Only safe
    while holding review_lock."""
    for entry in lib.run(["git", "worktree", "list", "--porcelain"]).stdout.split("\n\n"):
        lines = entry.splitlines()
        if f"branch refs/heads/{branch}" in lines:
            path = lines[0].removeprefix("worktree ")
            if Path(path).name.startswith(COPY_PREFIX):
                remove_copy(path)


def main() -> int:
    with without_hooks(), review_lock(sys.argv[2]) as alone:
        return review(alone)


def review(alone: bool) -> int:
    issue, branch = sys.argv[1], sys.argv[2]
    config = lib.load_config(Path(__file__).parent.parent / "config.env")

    main_sha, problem = newest_main()
    if problem:
        return stop(issue, NO_FETCH, problem)
    # Compare with the last of main the branch has, so newer work there isn't counted as part of it.
    base = lib.run(["git", "merge-base", main_sha, branch]).stdout.strip() or main_sha
    # The merge below is refused unless GitHub has exactly the commit tested here.
    tested_sha = lib.run(["git", "rev-parse", branch]).stdout.strip()

    lib.run(["git", "worktree", "prune"])  # forgets copies whose folder is gone, say after a restart
    if alone:
        remove_leftovers(branch)
    workdir = tempfile.mkdtemp(prefix=COPY_PREFIX)
    worktree_add = lib.run(["git", "worktree", "add", workdir, branch])
    if worktree_add.returncode != 0:
        shutil.rmtree(workdir, ignore_errors=True)
        return stop(issue, "git worktree add failed", (worktree_add.stderr or worktree_add.stdout or "").strip())

    old_cwd = os.getcwd()
    if Path("node_modules").is_dir():  # git leaves installed packages out of the new copy
        os.symlink(Path("node_modules").resolve(), Path(workdir) / "node_modules", target_is_directory=True)
    os.chdir(workdir)
    tests_passed, test_output, verdict, issue_text, checked = False, "", None, "", False
    check_code, check_output, pictures, doubts, proved = 0, "", {}, None, None
    about_tests: list[str] = []
    together, moved = ("", "", ""), False
    unapproved, material, tried = False, "", ""
    unprotected = ""
    try:
        gate_passed, gate_reason = gate.check_gate(issue, branch, base, config)
        if gate_passed:
            test_cmds = detect_test_cmd()
            tests_passed, test_output = run_test_cmd(test_cmds)
            if not test_cmds:
                gate_passed, gate_reason = False, test_output
        if gate_passed and tests_passed:
            changed = lib.run(["git", "diff", "--name-only", base, branch]).stdout.splitlines()
            check_code, check_output, pictures = run_repo_check(changed)
            checked = "check" in npm_scripts()
        if gate_passed and tests_passed and check_code == 0:
            issue_text = lib.run(
                ["gh", "issue", "view", str(issue), "--json", "title,body", "-q", '.title + "\\n\\n" + .body']
            ).stdout
            unapproved = tryit.changed(issue, issue_text)
        if gate_passed and tests_passed and check_code == 0 and not unapproved:
            material, tried = tryit.run(issue, issue_text, config)
            live.before_review(issue)
            verdict, doubts, about_tests = ask_reviewer(issue, branch, base, issue_text, test_output, material, pictures,
                                                        config, earlier_reasons(issue))
            # Last, because it breaks the files in this copy.
            if verdict.returncode == 0 and approved(verdict.stdout):
                proved = run_prove()
                if proved:
                    lib.log_event("prove_failed", issue, {"detail": proved})
                # Fetched again: the review takes a while.
                main_sha, problem = newest_main()
                if problem:
                    together = ("stop", NO_FETCH, problem)
                elif lib.run(["git", "merge-base", "--is-ancestor", main_sha, tested_sha]).returncode != 0:
                    moved = True
                    # A prove that already failed on the branch is only warned about.
                    try:
                        together = test_together(tested_sha, main_sha, changed, not proved)
                    except RuntimeError as error:
                        together = ("stop", "the combined version could not be tested", str(error))
    except tryit.Unprotected as error:
        unprotected = str(error)
    finally:
        os.chdir(old_cwd)
        remove_copy(workdir)

    if lib.is_halted():
        # Still labelled in-review, so run.py verifies it again once halt.lock is removed.
        print("VERIFY STOPPED: halt.lock found, nothing merged")
        return 1

    if unprotected:
        return stop(issue, "this machine can't run the project's code protected, so it was not run "
                           "(`OPEN_TESTS=true` in `config.env` allows it without protection)", unprotected)

    if not gate_passed:
        if gate_reason.startswith(GATE_RETRY):
            return reject(issue, config, f"REASON: gate check failed: {gate_reason}")
        lib.ask_person(issue, "A safety check does not allow this change:", gate_reason)
        lib.log_event("verify_reject_gate", issue, {"reason": gate_reason})
        print(f"REJECTED (gate): {gate_reason}")
        return 1

    if not tests_passed:
        return reject(issue, config, f"REASON: the test suite fails on this branch:\n{test_output[-2000:]}")

    if check_code == 1:
        return reject(issue, config, f"REASON: `npm run check` found a problem:\n{check_output[-2000:]}")
    if check_code != 0:
        return stop(issue, "npm run check could not run", check_output.strip())

    if unapproved:
        lib.ask_person(issue, "The `## Try it` part changed after the work was approved, so nothing in it was run. "
                              "Read it: adding `state:ready` again approves it as it is now.", "")
        lib.log_event("verify_try_changed", issue, {})
        print("STOPPED: the Try it part changed")
        return 1

    if lib.usage_limited(verdict):
        # Still labelled in-review, so run.py verifies it again after the pause.
        print("VERIFY PAUSED: usage limit reached")
        return 1
    if verdict.returncode != 0:
        return stop(issue, "verifier did not run", (verdict.stderr or verdict.stdout or "").strip())

    if not approved(verdict.stdout):
        found = re.search(r"^REASON:.*", verdict.stdout, re.MULTILINE | re.DOTALL)
        return reject(issue, config, found.group(0).strip() if found else "REASON: unspecified")

    action, why, output = together
    if action == "stop":
        return stop(issue, why, output.strip())
    if action == "reject":
        return reject(issue, config, f"REASON: {why}" + (f":\n{output[-2000:]}" if output else ""))
    tested = (f"- Combined with the newest main (`{main_sha[:7]}`), it merges cleanly and still passes." if moved
              else f"- Tested with the newest main (`{main_sha[:7]}`), which the branch already had.")

    pr = lib.run(
        ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number", "-q", ".[0].number"]
    ).stdout.strip()
    if not pr or pr == "null":
        created = lib.run(["gh", "pr", "create", "--head", branch, "--base", "main",
                           "--title", issue_text.split("\n")[0].strip() or f"Fixes #{issue}", "--body", f"Closes #{issue}."])
        if created.returncode != 0:
            return stop(issue, "gh pr create failed", (created.stderr or created.stdout or "").strip())
        pr = created.stdout.strip() or branch
    else:
        lib.run(["gh", "pr", "comment", pr, "--body", "Auto-verified by the Verifier agent."])
    publish_pictures(pr, issue, tested_sha, pictures)
    failed, running = outside_checks(pr)
    done = report(issue, base, branch, checked, doubts, about_tests, proved, failed, running, tested, tried)
    lib.run(["gh", "pr", "edit", pr, "--body", f"Closes #{issue}.\n\n{done}"])
    link = pr if pr.startswith("http") else f"#{pr}"

    if lib.is_halted():
        print("VERIFY STOPPED: halt.lock found, nothing merged")
        return 1

    if not lib.auto_merge(config):
        lib.keep_mark(issue, None)  # sent back and approved again, the text of then counts
        lib.run(["gh", "issue", "comment", str(issue), "--body",
                 f"{lib.READY_NOTE}: {link}\n\n{done}\n\nTo send it back, comment here with what to change, then add the `state:ready` label."])
        lib.set_state_label(issue, "awaiting-merge")
        lib.log_event("verify_awaiting_merge", issue, {"pr": pr})
        lib.tell_about(issue, "✅ **Ready for you to merge.**")
        print("APPROVED, waiting for a person to merge")
        return 0

    if failed or running:
        return stop(issue, "a check outside the factory did not pass, so it was not merged", "\n".join(failed + running))
    if doubts:
        return stop(issue, "Jev and the reviewer disagree on whether it does what was asked, so it was not merged", "\n".join(doubts))
    if proved:
        return stop(issue, "`npm run prove` failed, so it was not merged", proved)
    merged = lib.run(["gh", "pr", "merge", branch, "--squash", "--delete-branch", "--match-head-commit", tested_sha])
    if merged.returncode != 0:
        return stop(issue, "gh pr merge failed", (merged.stderr or merged.stdout or "").strip())
    # gh also exits 0 when it only queued the merge, so ask GitHub before saying it's done.
    pr_state = lib.run(["gh", "pr", "view", pr, "--json", "state", "-q", ".state"]).stdout.strip()
    if pr_state != "MERGED":
        return stop(issue, "merge not confirmed", f"pull request {pr} is {pr_state or 'unknown'}")

    # Its own command: merging already closed the issue, and then close --comment says nothing.
    lib.run(["gh", "issue", "comment", str(issue), "--body", f"Done and merged: {link}\n\n{done}"])
    lib.run(["gh", "issue", "close", str(issue)])
    lib.run(["gh", "issue", "edit", str(issue), "--remove-label", "state:in-review"])
    lib.log_event("verify_approve", issue, {})
    print("APPROVED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
