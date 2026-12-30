#!/usr/bin/env python3
"""Builder agent driver. Usage: build.py <issue_number>

Prints the branch name on success (matching the old build.sh contract so
run.py can capture it the same way).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import lib
import plan

PROMPTS_DIR = Path(__file__).parent.parent / "prompts"

# No push and no gh: the harness does those itself. This limits mistakes, it is
# not a sandbox -- test commands can run any code the Builder wrote.
# Deleting is `git rm` only: unlike `rm`, git refuses paths outside the repo.
DEFAULT_TOOLS = ",".join([
    "Read", "Write", "Edit", "Grep", "Glob",
    "Bash(git add:*)", "Bash(git commit:*)", "Bash(git diff:*)", "Bash(git status:*)", "Bash(git log:*)",
    "Bash(git rm:*)",
    "Bash(npm test:*)", "Bash(npm run:*)", "Bash(python -m unittest:*)", "Bash(python -m pytest:*)",
])

_COND_BLOCK_RE = re.compile(r"\{\{#(\w+)\}\}(.*?)\{\{/\1\}\}", re.DOTALL)
_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


def render(template: str, values: dict[str, str]) -> str:
    """Mustache-lite: {{KEY}} substitution plus {{#KEY}}...{{/KEY}} blocks
    that are kept (with the KEY substituted inside) when values[KEY] is
    truthy, and dropped entirely otherwise."""

    def _cond(match: re.Match) -> str:
        key, body = match.group(1), match.group(2)
        if values.get(key):
            return body
        return ""

    out = _COND_BLOCK_RE.sub(_cond, template)

    # Single-pass substitution: replacement text must never be re-scanned
    # for further {{KEY}} matches, or a placeholder token embedded in one
    # value (e.g. user-controlled ISSUE_BODY) could get expanded by a later
    # key's substitution (see issue #39).
    def _sub(match: re.Match) -> str:
        return values.get(match.group(1), match.group(0))

    return _PLACEHOLDER_RE.sub(_sub, out)


def commands(tools: str) -> str:
    """The Bash commands in an --allowedTools list, for the prompt."""
    return ", ".join(f"`{name}`" for name in re.findall(r"Bash\((.+?)(?::\*)?\)", tools)) or "nothing else"


def report_text(said: str) -> str:
    """The Builder's last message, from its report heading on if it has one."""
    said = said.strip()
    heading = re.search(r"^### What changed[ \t]*$", said, re.MULTILINE)
    # A headed report is cut at the end, so that the heading is never lost.
    return said[heading.start():][:4000] if heading else said[-4000:]


def get_prior_feedback(issue) -> str:
    result = lib.run(["gh", "issue", "view", str(issue), "--json", "comments"])
    if result.returncode != 0:
        return ""
    try:
        comments = json.loads(result.stdout).get("comments", [])
    except json.JSONDecodeError:
        return ""
    # Anyone can comment on a public repo, so only trust what this account wrote.
    reasons = [c["body"] for c in comments if c.get("viewerDidAuthor") and c["body"].startswith("REASON:")]
    return "\n".join(reasons[-3:])


def get_sent_back_feedback(issue) -> str:
    """What a person wrote after we told them it was ready to merge or stopped,
    or "" if this issue was never handed to them."""
    result = lib.run(["gh", "issue", "view", str(issue), "--json", "comments"])
    try:
        comments = json.loads(result.stdout or "{}").get("comments", [])
    except json.JSONDecodeError:
        return ""
    # Same rule as above: only this account, because anyone can comment on a public repo.
    own_notes = (lib.LESSON_HEADING, lib.NUMBERS_HEADING, lib.PLAN_HEADING, lib.LIVE_HEADING)  # the factory's, not a person's words
    ours = [c["body"] for c in comments if c.get("viewerDidAuthor") and not c["body"].startswith(own_notes)]
    handed = [i for i, body in enumerate(ours) if body.startswith((lib.READY_NOTE, lib.STOP_NOTE))]
    if not handed:
        return ""
    unsaid = "A person sent it back without saying why." if ours[handed[-1]].startswith(lib.READY_NOTE) else ""
    return "\n".join(ours[handed[-1] + 1:]) or unsaid


def sent_back_over_main(issue) -> bool:
    """Whether the latest review result was about the branch combined with main."""
    results = [e for e in lib.issue_events(issue) if str(e.get("event")).startswith("verify_")]
    return bool(results) and lib.TOGETHER in results[-1].get("reason", "")


def _back_to_main(issue) -> None:
    # verify.py's `git worktree add` refuses a branch that is checked out here.
    # Half-finished edits are stashed so they can't leak into the next issue.
    if lib.run(["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"]).returncode == 0:
        lib.run(["git", "reset", "-q"])  # git can't stash or switch away from unsolved conflicts
    if lib.run(["git", "status", "--porcelain"]).stdout.strip():
        lib.run(["git", "stash", "push", "-u", "-m", f"harness: leftovers from issue {issue}"])
    lib.run(["git", "checkout", "main"])


def _throw_away(branch: str) -> None:
    """Every change, and the branch here and on origin. sync_main made sure nothing
    was unsaved before the Builder started; ignored files (.harness/) stay."""
    lib.run(["git", "reset", "-q", "--hard"])
    lib.run(["git", "clean", "-qfd"])
    lib.run(["git", "checkout", "main"])
    lib.run(["git", "branch", "-q", "-D", branch])
    lib.run(["git", "push", "origin", "--delete", branch])  # fails harmlessly when it was never pushed


def main() -> int:
    issue = sys.argv[1]
    config = lib.load_config(Path(__file__).parent.parent / "config.env")

    problem = lib.sync_main()
    if problem:
        # The issue keeps its state:ready label, so it is picked up once this is sorted out.
        lib.log_event("build_sync_failed", issue, {"detail": problem[-2000:]})
        print(f"BUILD SKIPPED: could not update main: {problem}")
        return lib.CANT_START

    retry = lib.get_retry_count(issue)
    branch = f"auto/issue-{issue}"
    issue_body = lib.run(["gh", "issue", "view", str(issue), "--json", "body", "-q", ".body"]).stdout

    prior_feedback = get_sent_back_feedback(issue) or (get_prior_feedback(issue) if retry > 0 else "")

    # A person's words don't tell: they can answer a stop from before the Builder ever ran.
    ran = ("build_complete", "build_infra_failure", "build_push_failed")
    events = lib.issue_events(issue)
    again = retry > 0 or any(e.get("event") in ran for e in events)
    # Stopped for a person, and nothing built since: what was there before is not continued.
    fresh = [e["event"] for e in events if e.get("event") in (*ran, "build_needs_person")][-1:] == ["build_needs_person"]
    model = config.get("RETRY_MODEL", "") if again else ""  # "" is CLAUDE_MODEL

    session = ""
    # Retries continue on the existing branch so commits accumulate across
    # attempts (needed for gate.py's oscillation check). It is only made from
    # main if it is neither here nor on origin: a failed switch, or a fresh
    # clone, must not reset earlier work.
    def _exists(ref: str) -> bool:
        return lib.run(["git", "rev-parse", "--verify", "--quiet", ref]).returncode == 0

    switch = ["git", "checkout", "-B", branch, "main"]
    resume = False
    if fresh:
        lib.run(["git", "push", "origin", "--delete", branch])  # in case it could not be deleted then
    elif retry > 0 or prior_feedback:
        if _exists(f"refs/heads/{branch}"):
            switch, resume = ["git", "checkout", branch], True
        elif _exists(f"refs/remotes/origin/{branch}"):
            switch, resume = ["git", "checkout", "-b", branch, f"origin/{branch}"], True
    checkout = lib.run(switch)
    if checkout.returncode != 0:
        # An agent started now would work on whatever is checked out, which can be main.
        detail = (checkout.stderr or checkout.stdout or "").strip()
        lib.log_event("build_checkout_failed", issue, {"branch": branch, "detail": detail[-2000:]})
        lib.ask_person(issue, "The Builder could not switch to its branch, so it did not start.", detail)
        _back_to_main(issue)
        print(f"BUILD FAILED: git checkout failed: {detail}")
        return 1
    if resume:
        session = lib.last_build_session(issue)

    combined, conflicts = resume and sent_back_over_main(issue), []
    if combined:
        merged = lib.run(["git", "merge", "--no-edit", "main"])
        if merged.returncode != 0:
            conflicts = lib.run(["git", "diff", "--name-only", "--diff-filter=U"]).stdout.splitlines()
            if not conflicts:
                detail = (merged.stderr or merged.stdout or "").strip()
                lib.log_event("build_merge_failed", issue, {"branch": branch, "detail": detail[-2000:]})
                lib.ask_person(issue, "Main could not be combined with the Builder's branch, so it did not start.", detail)
                _back_to_main(issue)
                print(f"BUILD FAILED: git merge failed: {detail}")
                return 1

    # Outside the repo, so the pictures can never be committed.
    pictures = tempfile.mkdtemp(prefix="factory-screenshots-") if "check" in lib.npm_scripts() else ""

    template = PROMPTS_DIR.joinpath("builder.md").read_text(encoding="utf-8")
    prompt = render(
        template,
        {
            "ISSUE_NUMBER": issue,
            "BRANCH_NAME": branch,
            "RETRY_COUNT": str(retry),
            "FORBIDDEN_PATH_REGEX": config["FORBIDDEN_PATH_REGEX"],
            "MAX_DIFF_LINES": config["MAX_DIFF_LINES"],
            "COMMANDS": commands(config.get("BUILDER_TOOLS", DEFAULT_TOOLS)),
            "ISSUE_BODY": issue_body,
            "PRIOR_FEEDBACK": prior_feedback,
            "SCREENSHOTS": pictures,
            "COMBINED": "yes" if combined and not conflicts else "",
            "CONFLICTS": ", ".join(conflicts),
            "PLAN_FILE": plan.FILE,
            "AGAIN": "yes" if again else "",
        },
    )

    lib.set_state_label(issue, "in-progress")
    before_sha = lib.run(["git", "rev-parse", "HEAD"]).stdout.strip()
    # Set for the whole agent: a "SCREENSHOTS=... npm run" command is not one the Builder may run.
    env = {**os.environ, "SCREENSHOTS": pictures} if pictures else None
    planned = plan.Watch(issue)
    try:
        claude_result = lib.run_claude(prompt, config.get("BUILDER_TOOLS", DEFAULT_TOOLS), "build", issue, session,
                                       env=env, model=model, on_tick=planned)
    finally:
        planned.close()
        if pictures:
            shutil.rmtree(pictures, ignore_errors=True)
    after_sha = lib.run(["git", "rev-parse", "HEAD"]).stdout.strip()
    commits_made = after_sha != before_sha

    if lib.is_halted():
        # Nothing is pushed after a stop. The issue is rebuilt once halt.lock is removed.
        lib.set_state_label(issue, "ready")
        _back_to_main(issue)
        print("BUILD STOPPED: halt.lock found, issue is back in the queue")
        return 1

    if lib.usage_limited(claude_result):
        lib.set_state_label(issue, "ready")
        _back_to_main(issue)
        print("BUILD PAUSED: usage limit reached, issue is back in the queue")
        return 1

    # Not a rejection and no used try. What it wrote is only shown, in a code block.
    if planned.needs is not None:
        lib.log_event("build_needs_person", issue, {"branch": branch, "detail": planned.needs})
        _throw_away(branch)
        lib.ask_person(issue, "The Builder can't finish this without a person, so no changes were kept. "
                       "First do what it says is needed, below. Then add the `state:ready` label to start again.",
                       planned.needs.replace("```", "'''") or "It did not say what is needed.")
        print("BUILD STOPPED: the Builder needs a person")
        return 1

    # A crashed/errored claude invocation or one that made no commits at all
    # is an infrastructure failure, not a rejected fix -- don't hand it to
    # verify.py as a normal candidate (it would just burn a retry on the
    # unrelated "no test file changed" gate check) or spend a retry here.
    if claude_result.returncode != 0 or not commits_made:
        detail = (claude_result.stderr or claude_result.stdout or "").strip()
        lib.log_event(
            "build_infra_failure",
            issue,
            {
                "branch": branch,
                "retry": str(retry),
                "returncode": str(claude_result.returncode),
                "commits_made": str(commits_made),
                "detail": detail[-2000:],
            },
        )
        lib.ask_person(issue, "The Builder stopped with an error." if claude_result.returncode != 0
                       else "The Builder finished without changing anything. This is what it said:", detail)
        _back_to_main(issue)
        print(f"BUILD FAILED: claude exited {claude_result.returncode}, commits_made={commits_made}")
        return 1

    push = lib.run(["git", "push", "-u", "origin", branch])
    if push.returncode != 0:
        detail = (push.stderr or push.stdout or "").strip()
        lib.log_event("build_push_failed", issue, {"branch": branch, "detail": detail[-2000:]})
        lib.ask_person(issue, "The work was done, but could not be sent to GitHub.", detail)
        _back_to_main(issue)
        print(f"BUILD FAILED: git push failed: {detail}")
        return 1

    lib.set_state_label(issue, "in-review")
    lib.log_event("build_complete", issue, {"branch": branch, "retry": str(retry), "report": report_text(claude_result.stdout or "")})

    _back_to_main(issue)

    print(branch)
    return 0


if __name__ == "__main__":
    sys.exit(main())
