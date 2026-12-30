# Stream Factory

**Experimental.** So far it has run on its own code and built one small fix
elsewhere. The Builder can run
tests, so it can run any code it writes: use a throwaway machine or container,
and a repo you can afford to break.

**Something went wrong?** [TAKEOVER.md](TAKEOVER.md): stop it and take over.

Five agents (Scanner, Triager, Builder, Verifier, Tuner) + one deterministic gate +
one Overseer circuit breaker, coordinated through GitHub Issue labels.

## Requirements
- Python 3.10+
- `gh` CLI, authenticated, run from inside the target repo
- `claude` CLI (Claude Code), authenticated
- For the Triager only: a TypeSafe API key in `config.env`

## Setup
```bash
cp config.env.example config.env          # edit thresholds
cd /path/to/target-repo                   # a clean clone, on main
python3 /path/to/harness/scripts/run.py   # creates the labels, starts the loop
```

It works on whichever repo you start it in. When the tests, the gate and the
Verifier all pass, it opens a pull request and waits for you, or merges it
itself if you set `AUTO_MERGE=true`. To send a waiting one back, comment on the
issue with what to change and add the `state:ready` label. The Builder may run git, npm and Python tests; for anything else, set
`BUILDER_TOOLS` in `config.env`, where `CLAUDE_MODEL` also picks the model (the format is `--allowedTools`). When Claude's
usage limit is reached it waits and carries on, instead of failing the work.

The Builder deletes files with `git rm`, not `rm`: git refuses anything outside
the project. To remove a file it has just made, it adds it to git first. It is
told to delete only its own files and ones its change makes useless, but that is
an instruction, not a lock: the gate blocks deleting a committed forbidden file,
but can't see a file git never committed. If you set `BUILDER_TOOLS` yourself,
include `Bash(git rm:*)`.

An agent that may change files can do that only inside the project folder it works
in, and never in `.harness/` there. A `Write` or `Edit` without a path in
`BUILDER_TOOLS` is limited the same way; an entry with a path stays as you wrote it
(outside `.harness/`), and only `Edit(path)` has an effect, not `Write(path)`. Reading is
not limited. **This is no sandbox**: a test or other command the Builder starts itself is **not closed off**
and runs any code it wrote with the rights of the factory's user.

When the factory itself runs the tests, `npm run check`, `npm run prove` or the gate's `npm run lint`, that is
closed off: on a throwaway duplicate, with no internet, logins, keys or environment variables, and nothing else of the factory's user. Only
PNGs in `$SCREENSHOTS` are kept; what one run builds is gone in the next. It works for:
- Linux with `unshare`, `setpriv`, seccomp (x86-64 or ARM64) and overlayfs, and `node`, `npm`, `python3` and `git` under `/usr`;
- an npm project with one `node_modules` at the top, or none. Caches written in it are thrown away afterwards;
- tests that build the site and start a server on `127.0.0.1` (Astro, `wrangler`), with an empty home folder;
- a headless browser the project starts from `/opt/chrome-headless-shell/chrome-headless-shell`, `/usr/bin/chromium`
  or `/usr/bin/google-chrome`. Nothing else in `/opt` is visible;
- tests that use git: they see a fresh repository with one commit, without remotes, sign-in or your settings.

Version managers, pnpm, yarn, workspaces, `pip install --user`, Puppeteer's and Playwright's own browser folders,
running as root, macOS and Windows need `OPEN_TESTS=true` or may not work. Where the protection can't be set up,
nothing runs and the work stops for you; with `OPEN_TESTS=true` in `config.env` it runs there unprotected, and the
report says so.

When the gate refuses work because no test file changed, the change is too large
(lines or binary files) or lint failed, it goes back to the Builder with the reason,
like a rejection by the Verifier, and counts toward `MAX_RETRIES`. A forbidden
path, going around in circles (oscillation) and any other reason go straight to a
person. The gate reports only the first problem it finds. Work it refused is never
reviewed or approved.

If the target repo's `package.json` has a `check` script, it runs on the changed
files after the tests. Exit code 1 sends the work back to the Builder, anything
else but 0 stops for a person. PNGs it saves in `$SCREENSHOTS` are shown to the
Verifier and posted on the pull request, from a `screenshots` branch.

The Builder is told to run the same script itself and, when its change is
visible, to look at the pictures before it finishes. Its `$SCREENSHOTS` is a
temporary folder outside the repo, deleted afterwards, so they are never
committed. This needs `npm run` and `Read` among its tools, as by default.

If it has a `prove` script, one that breaks the project on purpose to show that
its check notices, it runs after the Verifier approves, in the same fresh copy.
A failure doesn't send the work back, since the Builder may not be allowed to
change those files. The report warns about it with the last lines of its output,
and the work is never merged by itself.

An issue can ask for the change to be tried for real before the review:

````markdown
## Try it
```
python3 app.py --help
```
````

Each line is a command (10 at most, 2 minutes each), run on a throwaway duplicate of the branch with no
keys, GitHub sign-in or network; `gh` and `git push` only write down what
would be sent. The Verifier judges the results. If that part changes after approval, you are asked first.
This needs Linux with `unshare`, `setpriv` and seccomp on x86-64 or ARM64, else nothing is run. Seccomp
closes the channel from WSL or a virtual machine to its host (vsock); 32-bit programs are stopped.

If main has moved since a branch started, the approved work is also combined with the newest main in the
review's temporary copy and checked there; a conflict or a new failure goes back to the Builder, while a
main that fails by itself or can't be fetched stops for a person.

A command under `## Try it` can call `claude -p` from the top of the copy (3 per run, 90 seconds each, within its 2
minutes), behind that filter. The factory makes the call, counts it for the daily limit and logs its cost. It gets at most the
Builder's `Read`, `Glob`, `Grep`, `Edit` and `Write` (more is refused), keeps your deny rules and sees only the system and
the run's copy. The login stays outside: the factory adds it to requests, unless it expires within 5 minutes.

Agents run without your personal Claude settings: no plugins, no claude.ai
connectors and no MCP servers. The target repo's own `CLAUDE.md` still applies.

A retry resumes the Builder's previous Claude session, so it remembers what it
already tried. If that session is gone, it starts a new one with the rejection
reasons only. The Verifier always starts fresh, but on a retry it is told what
earlier rounds were sent back for, to check that each is really fixed. A rejection
lists every problem it found, the most serious first.

With `RETRY_MODEL` set, the Builder uses that model when it does work again; first tries and all other calls keep
theirs. The catch: a stronger model costs more, and its first message has to read the earlier session again.

To feed in a new feature request at any time:
```bash
gh issue create --title "Add CSV export" --body "..." --label "type:feature,state:ready"
```

## The Builder's plan
Before it changes its first file, the Builder writes a plan of ten lines at most: what it will do, which files it
expects to change, and what could go wrong or is unclear. While it still works, the factory posts it as a comment on
the issue, and the page shows it under "Working on" with when it was written. It doesn't wait for an answer: if you
disagree, stop it as usual (`halt.lock`). Work done again gets a new plan that says what is different. The finished
report says in one line whether the changed files differ from the planned ones.

The Builder gets no new rights and there is no extra call to Claude: it writes `factory-plan.tmp.md` in the project,
which the factory reads, keeps out of commits (through `.git/info/exclude`) and deletes. It is an instruction, so a
Builder can skip it or write it late. Without a plan, or when it can't be posted, the job goes on and the log says so
(`build_plan_missing`, `build_plan_not_posted`). The plan is never read back as an instruction or as your words.

**When the Builder can't finish without you** (a new package, a file it must not touch), it puts a line
`NEEDS A PERSON: what, and why` in the plan and stops. The factory throws away any changes and the issue's branch,
here and on GitHub (which closes a pull request still open for it), sets `state:needs-human`, says what you have to
do first, and sends the Discord message. No try is used, and nothing is reviewed. Do that, then add `state:ready`:
it starts from a fresh branch of the newest main. The text is only shown, never followed. `stats.py` counts these
stops per repo (`build_needs_person`), apart from rejections.

## What you find on the issue
Every job ends with a comment. Finished work gets a report: what changed, why,
what to know, what was checked, the files, and the model and cost. It also warns
when a check outside the factory fails, such as a Cloudflare test build; such work
is never merged by itself. Stopped work says what went wrong and how to try again.

## What the factory could learn
When a job did not go right the first time (the reviewer, a person or a safety
check sent it back, or it stopped), the factory asks Claude once, when the job
ends: what in the factory's instructions, settings or code would have prevented
this? The answer is a comment on that job's issue, with the label
`factory:lesson`, and links earlier lessons about the same thing. "Nothing" is
commented without the label. You decide whether it becomes an issue for the
factory; it is never sent there by itself, since that repo is public and yours
may not be.

It is one call per job, counted in the daily limit, and none for a job that went
right. A failure is only logged and not retried. No question is asked while the
daily limit, a usage limit or `halt.lock` is in the way.

## The numbers across jobs
`python3 /path/to/harness/scripts/stats.py`, in the folder you start `run.py` in, prints from the logs, per repo
and in total: finished jobs (approved or stopped), how many were right the first time, send-backs by the reviewer,
a person or a safety check (gate, tests, `npm run check`), cost and working minutes per job, hours waited for a
person, and the same per fingerprint of the factory's scripts and prompts ("before" for older jobs). Each tenth
finished job over all repos gets one question, counted in the daily limit: what one change to the factory would
help most? The answer goes on that job's issue with totals only, better or worse than the ten before, and
`factory:lesson` unless it is "Nothing". A limit, `halt.lock` or a failed call skips that ten.

`stats.py --reviews` shows whether the reviews are right, for all repos together and without any names: how many
the reviewer rejected and approved, with and without a doubt from Jev, and how much approved work a person sent
back later. It shows the same by the score of the strongest doubt (the lower, the stronger), how often Jev gave no
answer, and the average cost of the reviewer's call. From 30 reviews with Jev on, it says what they point to:
"approvals are often sent back" (one in five or more), else "doubts help" (at least half of the doubted reviews
were rejected or sent back), else "doubts are mostly noise". It only reads; you decide what to change. A person
sending work back is read from the job's log as a build after an approval, so older logs count too. A problem
reported in a new issue is not counted.

## Does a change to the Verifier help?
`python3 /path/to/harness/scripts/review_test.py`, in the folder you start `run.py` in, reviews old versions again
whose outcome is known, over all repos. Bad: rejected by the reviewer or sent back by a person, and then changed.
Good: approved, merged and never sent back. It says how many reviews that is and about what they cost, and does
them only with `--yes`. `--limit` sets how many (20 by default), `--model` tries another model and `--prompt <file>`
other instructions. It prints each case, how many bad ones were rejected and good ones approved, the cost, and what
differs from the run before. **A few cases only show big differences**: with 10 of each, one or two more right can be luck.
To correct a case, write `.harness/review_cases.json`: `{"my-site#7@1a2b3c4": "good"}` (or `"bad"`, `"leave out"`).
A version is the last commit before its review, copied without later history; its tests run as in a real review.
Unlike one, the issue text is today's and `## Try it` is not run. Nothing on GitHub or in the repos' logs changes.
Its calls count for the daily limit, and it refuses to start while the factory runs.

## Numbers for a website
Set both in `config.env` (without them nothing happens):
```bash
NUMBERS_REPO=owner/name              # the website's repo
NUMBERS_FILE=data/factory.json       # the file in it
```
While `run.py` keeps running (not with `--job`), it saves this file on that repo's `main` branch, at most once
a day: `{"date": "2026-12-24", "merged": 19, "repos": 4, "builds": 26, "sentBack": 4}`. **Saving may publish
that website**, if it deploys from `main`, and no review or pull request comes first, whatever `AUTO_MERGE` says.

The numbers are totals over all repos: the factory's pull requests that GitHub says are merged since its logs began, repos with at
least one, finished builds, and builds the reviewer sent back (from the logs). The file holds no name or other
text. Nothing is saved when no number changed, a number or the saved file can't be read, or a total is lower
than the saved one; the log says why (`numbers_not_saved`). After a failure it tries again the next day. A file
that is already there must hold these four numbers. It is written through GitHub with the sign-in `run.py`
itself has (not a repo's `GH_CONFIG_DIR`), without a clone or an AI call.

## Work in order
Put a line like `After: #7, #12` in an issue and it waits until those are closed.
The rest of the queue carries on, oldest first.

## Run one job
```bash
python3 /path/to/harness/scripts/run.py --job my-site 7   # or: --job 7, without repos/ files
```
Works on that one issue, retries included, then stops and prints the pull
request. The issue needs the `state:ready` label. It ends with exit code 0 when
the work waits for you to merge (or is merged), and 1 when it needs you for
anything else. After 40 minutes it gives up through `halt.lock`. On Linux and
macOS a second run from the same folder is refused.

## Keep it running (Linux with systemd)
`service/` has a systemd unit and a small `factory on|off|status|update|back` command. Check
the user and the paths in both, then as root:
```bash
cp service/stream-factory.service /etc/systemd/system/ && cp service/factory /usr/local/bin/
systemctl daemon-reload && systemctl enable stream-factory && factory on
```
For Discord messages when it stops, needs you or has something to merge, run
`service/set-discord-webhook.sh` as root and paste the address of a webhook you
made in your channel. It can't tell you about a power cut: nothing runs then.

It then picks up new issues by itself (see `scripts/triage.py`), and builds
whatever gets the `state:ready` label. After the daily limit of Claude calls it
waits, and carries on by itself when the count starts again at midnight UTC.
When anything else stops it, it stays off, also after a restart, until `factory on`. While it is on, `--job` is
refused. One agent or test run may take 30 minutes at most.

`factory update` installs the newest `main` of this repo. It waits for a running
job, keeps `config.env` and `repos/`, and keeps the version before it in
`/opt/test-harness/previous`. If the new version stops within 20 seconds, it puts
the previous one back and says so. If the factory was off, it stays off.

`factory back` returns to that previous version in the same careful way, for an update that starts but works
badly. Your settings stay as they are now. Doing it again returns to the newer one. Work the factory already
merged is not undone.

### See what it does
`service/stream-factory-page.service` serves a page on http://localhost:8791: what it is
working on, what waits for you, the queue, results, and tokens and their value per day,
repo and kind of work. On an issue's own page you can approve, hold, send back, merge or
close it, or put it first in its repo's queue (label `queue:first`). There is a form for
new issues, too. All of that happens on GitHub, with the factory's sign-in.

**Undo this change.** The page of an issue whose pull request was merged, by you or by the
factory, has this button. Tick the box and press it: it opens a pull request (branch
`undo/pr-<number>`) that takes exactly that change back out of the newest `main`, whether it
was merged by squash, merge commit or rebase. If it is not certain which commits in `main`
belong to the change, it says so and pushes nothing. Nothing changes until you merge that pull
request on GitHub. It works in a temporary copy, so a running job is not disturbed. If later
work touched the same lines, nothing is pushed and the page names the files that clash. Pressing
again shows the pull request that is there; if you closed it without merging, you can make a
new one. An undo does not bring back data, and does not undo database changes, uploads or
settings made outside the project. The pull request names the changed files that look like
database changes, going by their names only. It does not go back to an earlier version of the
factory itself: `factory back` does that.

It needs the settings files of "Several repos" below, and `factory update` keeps it up to
date. It has no login of its own, and whoever opens it can do all of the above, so only
this computer can. To reach it from elsewhere, put
something with a login in front, such as Cloudflare Access, and set `PAGE_HOST` in
`config.env` to the name it gets.

## Is the live site still right?
Add the addresses and the answer you expect to a project's `repos/<name>.env`; without it nothing changes:
```bash
LIVE_URLS="https://hypsworks.com/=200 https://hypsworks.com/old=303"   # https only, separated by spaces
```
After a pull request from `auto/issue-<number>` of that project is merged, by you or by itself, the factory waits until
the checks on the merged commit are done (at most 15 minutes after the merge, and at least 2), then opens each address.
It doesn't follow redirects and sends no login or key. A wrong or missing answer is tried three times, a minute apart.
If it stays wrong, or the checks failed, didn't finish or couldn't be read, you get one Discord message and one comment
on the issue. The addresses are also opened just before the review, so the message says what was wrong already.
**Nothing is undone by itself**; the issue's page has the "Undo this change" button. When all is right it is only
logged, and the page shows the last check of each project.

It looks between jobs, so later during a long one, and only while `run.py` runs (not with `--job`). A deploy that shows
no check can't be waited for. Earlier merges and `tuner/` or `undo/` pull requests are not looked at.

## Several repos
Make one settings file per repo, `repos/<name>.env`, next to `config.env`:
```bash
REPO_DIR=/home/me/my-site            # a clean clone, on main
AUTO_MERGE=false                     # merging this one puts a site live
FORBIDDEN_PATH_REGEX="^wrangler\.toml$|^migrations/"
GH_CONFIG_DIR=/home/me/.config/gh-my-site   # optional: its own GitHub sign-in
```
`config.env` holds the settings they share; a repo's file goes on top. Keep the
daily limits in `config.env`, since they count every repo together. Then start
`run.py` from a folder of its own, not from a repo. It takes turns, one job per
repo, and that folder's `.harness/halt.lock` stops all of them.

For a separate sign-in, run `GH_CONFIG_DIR=/home/me/.config/gh-my-site gh auth login`.
That limits mistakes, but it is not a wall: agents on one repo run as the same
user, so code they write could read another repo's sign-in.

## State machine (issue labels)
```
state:triage  -> new, not sorted yet
state:needs-approval -> read this one: nothing happens until you add state:ready
state:ready   -> queued for Builder
state:in-progress -> Builder actively working
state:in-review   -> Builder done, waiting on gate + Verifier
state:awaiting-merge -> approved, pull request waiting for a person to merge
state:needs-human -> stuck, retries exhausted, or oscillation detected
(closed)      -> Verifier approved, merged
```
Plus a `retry:N` label tracking attempt count per issue, and a
risk label from the Triager (see below). With the Triager on, a new issue needs no label:
- `risk:low` starts by itself.
- `risk:medium` also starts, with a comment on what to look at before merging: it
  touches logins, permissions, saved data or a security problem.
- `risk:high` gets a comment and `state:needs-approval`, and waits until you add `state:ready`: a person has
  to prepare it (a database, a password, or work outside the project's files, such as a domain, a DNS record
  or a setting in a hosting account), or it is about the factory's own rules. Settings kept in the project's
  files, such as security headers or redirects, are not a reason to wait. With `AUTO_MERGE=true` everything
  that isn't low waits.

If a project's code makes and changes its own database tables when it starts, nobody has to prepare
anything. Put `MAKES_OWN_TABLES=true` in that project's `repos/<name>.env`. Then "database" alone is
`risk:medium`: it starts like any other, and the comment names it, so look closely before merging.
Everything else still holds a request. Don't set it for a project where a person runs the migrations
(for example a `migrations/` folder). Only `true` counts, it does nothing with `AUTO_MERGE=true`, and
it is not read from `config.env`.

The Triager also holds an issue, whatever its risk, that leaves something open for you to
decide: it doesn't say what the result should be, or it names several options without
choosing one. It gets `state:needs-approval`, and the comment says which (and the risk, if
it may involve one). Only a clear yes holds it, so small details are left to the Builder.
Write your answer into the issue text, then add `state:ready`; it isn't held again.
Strangers' issues and the Scanner's findings wait anyway, and get no comment.

Put `state:needs-approval` on a new issue yourself to hold it, whatever its risk. If it is
already queued, take `state:ready` off as well.

## Files
- `prompts/*.md` — the actual instructions given to each agent. Only the
  Tuner is allowed to propose edits to these, and only via PR.
- `scripts/lib.py` — shared helpers: config loading, state/log I/O, the
  gh-backed issue state machine, and a non-shell subprocess wrapper (every
  git/gh/claude call uses argument lists, never a shell string).
- `scripts/gate.py` — deterministic pre-checks (no LLM). Must pass before
  the Verifier agent is even invoked. Importable (`check_gate()`) or
  runnable standalone.
- `scripts/scan.py`, `build.py`, `verify.py`, `tune.py` —
  one `claude -p` call each, scoped to a single job.
- `scripts/plan.py` — passes the Builder's plan on while it works, and compares it with what changed.
- `scripts/triage.py` — picks up new issues without a `state:` label, if their
  author works on the repo (strangers' issues are ignored, so it is safe on a
  public one). It asks Jev (TypeSafe) a few yes/no questions about each, such as
  "does it need a database change?". For a risk,
  anything but a clear no counts as a yes; for something left open, only a clear yes does. The issue's title and text
  are sent to TypeSafe. It is a hint, not a safety check: it reads only the
  issue, not the code. The gate still blocks forbidden paths.
- `scripts/jev.py` — the questions to Jev. Before the review, `verify.py` asks it
  about each requirement of the issue: does the changed code meet it? Doubts go
  to the reviewer, who must find the lines that prove them wrong, and into the
  report. Work with an open doubt is never merged by itself. Jev doesn't see the
  tests, so it is asked whether a doubted requirement asks for them; if so, the
  report says Jev can't judge it, and it is no doubt. The changed code is
  sent to TypeSafe. In a test with
  planted mistakes it caught 26 of 32 and doubted 1 of 10 correct changes, so it
  does not replace the reviewer.
- `scripts/overseer.py` — reads `.harness/log.jsonl`, enforces global
  thresholds (including the human-reopen check), can write
  `.harness/halt.lock` to pause everything.
- `scripts/run.py` — the daemon loop tying it all together.
- `scripts/page.py` — the page with what it is doing and what it used, and the forms to manage issues.
- `.harness/log.jsonl` — append-only event log every script writes to.
  Each `claude_call` entry has the stage, model, issue, session, tokens and
  `cost_usd` (Claude Code's estimate at API prices). Calls killed by
  `halt.lock` report no cost.
- `.harness/state.json` — running counters (daily cost, backlog size, etc).

## Exit conditions (see config.env)
- `MAX_RETRIES` per issue before `state:needs-human`, counting send-backs by the
  Verifier, the tests, `npm run check` and the gate's fixable reasons
- `MAX_OPEN_AUTO_ISSUES` — Scanner stops filing once backlog this large
- `MAX_REJECT_RATE` over the last N verdicts — Overseer halts daemon. Turned on again, it
  starts counting anew, so it needs N new verdicts to stop for this again
- `MAX_DAILY_CYCLES` — hard daily ceiling, Overseer halts daemon
- `MAX_DAILY_CLAUDE_CALLS` — hard daily ceiling, waits for the next day (midnight UTC)
- oscillation check in gate.py — same file touched by 3+ consecutive
  attempts across an issue's history with no net diff progress
