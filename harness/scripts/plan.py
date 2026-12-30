"""The Builder's short plan (#162). The Builder writes it to a file while it works, and
this passes it on: to the issue, and to .harness/plans.json for the page. It is kept out
of the log, and nothing reads it back as an instruction or as a person's words."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import lib

FILE = "factory-plan.tmp.md"  # in the project folder: the Builder can't write anywhere else
# The Builder's way to say it can't finish (#176). At the start of a line; markdown around it is fine.
_NEEDS_RE = re.compile(r"^[ \t>*_#-]*NEEDS A PERSON\b[ \t*_]*:(.*(?:\n.*){0,5})", re.MULTILINE)


def read(folder: Path) -> dict:
    """Per issue, the newest plan: {"text": ..., "ts": ...}."""
    try:
        return json.loads((folder / "plans.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _keep(issue: str, text: str) -> None:
    plans = read(lib.HARNESS_DIR)
    plans.pop(issue, None)
    if text:
        plans[issue] = {"text": text, "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    (lib.HARNESS_DIR / "plans.json").write_text(json.dumps(plans), encoding="utf-8")


class Watch:
    """For one run of the Builder. Call it while the Builder works, and close() after.
    Whatever goes wrong here is only logged: the job goes on."""

    def __init__(self, issue: str):
        self.issue, self.file, self.written = issue, None, False
        self.needs = None  # what it said a person has to do, or None when it didn't say so
        try:
            _keep(issue, "")  # an earlier try's plan is not this one's
            root = lib.run(["git", "rev-parse", "--show-toplevel"]).stdout.strip()
            exclude = Path(lib.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"]).stdout.strip())
            # So that it is never committed, and doesn't count as unsaved work.
            old = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
            if f"/{FILE}" not in old.splitlines():
                exclude.parent.mkdir(exist_ok=True)
                exclude.write_text(f"{old.rstrip()}\n/{FILE}\n", encoding="utf-8")
            (Path(root) / FILE).unlink(missing_ok=True)
            self.file = Path(root) / FILE
        except Exception as error:
            self._failed("build_plan_failed", repr(error))

    def _failed(self, event: str, detail: str = "") -> None:
        lib.log_event(event, self.issue, {"detail": detail[-2000:]})
        print(f"{event}: {detail}")

    def _look(self, said: str) -> None:
        if found := _NEEDS_RE.search(said):
            self.needs = found[1].strip()[:1500]

    def __call__(self) -> None:
        if self.written or not self.file:
            return
        try:
            if not self.file.is_file() or lib.is_halted():  # nothing is posted after a stop
                return
            said = self.file.read_text(encoding="utf-8", errors="replace")
            text = "\n".join([line.rstrip() for line in said.splitlines() if line.strip()][:10])[:2000]
            if not text:
                return
            self.written = True  # one comment, also when posting it fails
            _keep(self.issue, text)
            shown = text.replace("@", "@\u200b")  # no one gets mentioned
            posted = lib.run(["gh", "issue", "comment", self.issue, "--body", f"{lib.PLAN_HEADING}\n\n{shown}"], timeout=30)
            if posted.returncode != 0:
                self._failed("build_plan_not_posted", posted.stderr or "gh failed")
        except Exception as error:  # an error here must not end the Builder
            self._failed("build_plan_not_posted", repr(error))

    def close(self) -> None:
        self()  # written in the last second
        try:  # read again: it can find out after the plan was posted
            if self.file and self.file.is_file():
                self._look(self.file.read_text(encoding="utf-8", errors="replace"))
        except OSError as error:
            self._failed("build_plan_failed", repr(error))
        if not self.written:
            self._failed("build_plan_missing")
        if self.file:
            self.file.unlink(missing_ok=True)


def compare(issue, changed: list[str]) -> str:
    """One line for the report: whether the changed files are the planned ones."""
    text = read(lib.HARNESS_DIR).get(str(issue), {}).get("text", "")
    if not text:
        return "No plan was written, so there are no planned files to compare with."
    named = re.search(r"^\W*files\b[^:\n]*:(.*)$", text, re.IGNORECASE | re.MULTILINE)
    planned = {re.sub(r"\s+\([^)]*\)$", "", part.strip().rstrip(".")).strip("`*'\" ").removeprefix("./")
               for part in (named[1].split(",") if named else [])} - {""}
    if not planned:
        return "The plan names no files, so the changed ones can't be compared with it."
    parts = [f"{what}: {', '.join(f'`{name}`' for name in sorted(names))}"
             for what, names in (("changed but not planned", set(changed) - planned),
                                 ("planned but not changed", planned - set(changed))) if names]
    return f"The changed files differ from the plan ({'; '.join(parts)})." if parts else "The changed files are the planned ones."
