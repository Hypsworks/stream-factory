# Take over from the factory

`N` is the issue's number. Run `factory` and `systemctl` as root. Run `git` and `gh` as the factory's user
(`runuser -u factory -- bash`), in the repo's folder. To find that folder:
`grep REPO_DIR /opt/test-harness/harness/repos/*.env` (no such files: it is `/home/factory/factory`).
If that file also has `GH_CONFIG_DIR=...`, first run `export GH_CONFIG_DIR=...` with the same value.

## 1. Stop everything
```bash
factory off                            # the factory, for all repos
systemctl stop stream-factory-page     # the web page, which can still merge while the factory is off
```
**Check that it stopped:**
```bash
factory status                # first line: The factory is OFF: turned off by hand
ps -u factory -o pid,args     # no run.py, build.py, verify.py, page.py or claude (your own shell is fine)
```
- `The factory is stopping.`: wait and ask again. Still there after a minute: `systemctl stop stream-factory`.
- `The factory is OFF.` with no reason: there is no stop file, so it can start again by itself. Make one:
  `echo "turned off by hand" > /home/factory/factory/.harness/halt.lock`
- `OFF:` with another reason: it had already stopped itself. That reason is worth reading.
- Somebody started `run.py` by hand: `touch .harness/halt.lock` in the folder they started it from.

**What stopping does and does not do**
- A running agent or test run is killed. Nothing is pushed or merged afterwards, **except a merge already on
  its way** to GitHub. People can still merge on GitHub, or with the page if it runs.
- A job being built goes back to `state:ready`. Its unsaved edits are put in a git stash named
  `harness: leftovers from issue N`, and its commits stay on the local branch `auto/issue-N`.
- A job being reviewed stays `state:in-review`. Both kinds **start again when the factory does** (see 6).
- After `systemctl stop` during a build, the edits stay in the folder and the label stays `state:in-progress`.

## 2. Find out what it was doing
```bash
factory status                                       # its last log lines
journalctl -u stream-factory -n 200 --no-pager       # more; look for "=== work: issue #N ==="
grep work_started .harness/log.jsonl | tail -n 1     # in the repo's folder: the last job ("issue": "N")
gh issue view N --comments                           # the request, the Builder's plan, reports
```
Page (needs `repos/*.env`): `systemctl start stream-factory-page`, open http://localhost:8791, see
**Latest events** and **Waiting for you** (**Working on** is empty once stopped). Its buttons still work.

## 3. Find the half-finished work
```bash
gh issue list --label state:in-progress
gh issue list --label state:in-review
gh issue list --label state:awaiting-merge   # finished, waiting for you
gh pr list
git status                                   # unsaved edits
git stash list                               # look for: harness: leftovers from issue N
git branch --list "auto/issue-*"
git log --oneline main..auto/issue-N         # the commits made for job N
```
**Before the factory starts again,** keep a copy of unsent commits: `git branch keep-N auto/issue-N`.
A job on its first try starts over from `main` and resets its branch.

## 4. Finish it yourself, or drop it
First keep the factory from taking it again (removing a label the issue doesn't have is fine):
```bash
gh issue edit N --remove-label state:ready --remove-label state:in-progress --remove-label state:in-review --add-label state:needs-approval
```
**Finish it.** No safety check or reviewer looks at what you do here.
```bash
git status                     # if it lists changes now: git stash push -u -m "by hand"
git checkout auto/issue-N      # no such branch: nothing was committed or sent, so: git checkout -b auto/issue-N main
git stash list                 # this job's stash ("by hand" or "leftovers from issue N"), if any
git stash pop "stash@{0}"      # with that number
# edit and test, then:
git add -A
git commit -m "Finish #N"      # "nothing to commit" is fine if the work was already committed
git push -u origin auto/issue-N
gh pr create --base main --head auto/issue-N --fill     # skip if gh pr list already shows one
gh pr merge auto/issue-N --squash                       # puts it in main; a website may go live
gh issue close N
git checkout main
```
**Or drop it.** This throws the work away. An error saying something doesn't exist is fine.
```bash
gh issue close N --reason "not planned"
gh pr close auto/issue-N
git push origin --delete auto/issue-N
git status                     # if it lists changes: git stash push -u -m "by hand"
git checkout main
git branch -D auto/issue-N
git stash list                 # then, only for this job's entry: git stash drop "stash@{0}"
```
If git says the branch is used by a worktree: `git worktree list`, then
`git worktree remove --force` with the `factory-review-` folder shown.

## 5. Take back what was already merged
**On the page** (needs `repos/*.env`): open `http://localhost:8791/issue/<repo>/N` (`<repo>`: the file's name
without `.env`). Tick **Prepare a pull request that takes this change back out**, press **Undo this change**.
You see **The pull request that undoes this change**; merge it on GitHub. If it refuses, nothing was pushed:
undo by hand.

**By hand:**
```bash
gh pr list --state merged --head auto/issue-N                 # gives the pull request's number, P
gh pr view P --json mergeCommit -q .mergeCommit.oid           # gives the commit, C
git fetch origin main
git checkout -b undo-N origin/main
git revert C                   # if git says C is a merge: git revert -m 1 C
git push -u origin undo-N
gh pr create --base main --head undo-N --fill                 # read it, then merge it
git checkout main
```
If it was rebased rather than squashed or merged, C is only the last commit: revert each one (`git log`).
An undo brings back no data and undoes no database change, upload or outside setting. Do not reopen the old
issue: reopening one the factory merged itself stops the factory. File a new one.

**Go back to the factory's version before the last update:**
```bash
factory back      # Went back. It was off, so this version has not been started yet.
```
`There is no earlier version here.` means nothing was changed. Run it again to return to the newer one.
It keeps today's settings, undoes no merged work and also starts the page again.

## 6. Start again
Every `state:ready` or `state:in-review` job starts again, and a review may merge if `AUTO_MERGE=true`. To
prevent that, hold each one with the command at the top of 4 (or close it). A job left `state:in-progress`
is not picked up: give it `state:ready` if you want it done. Leave the folder clean and on `main`.
```bash
factory on                             # The factory is ON.
systemctl start stream-factory-page
factory status
```

## If a login may have leaked
Stop everything (1). Agents and tests run as one user, so assume all of these leaked together. Revoke or
delete each old one **in the account where it was made**; signing out here may not disable a stolen copy.

| Login | Replace it |
|---|---|
| GitHub sign-in (`gh`), one more per `GH_CONFIG_DIR` | revoke on github.com, then `gh auth logout` and `gh auth login` |
| SSH key, if `git remote -v` shows `git@` | delete it on github.com, make a new one |
| Claude sign-in | revoke in your Claude account, then run `claude`, `/logout`, `/login` |
| TypeSafe key (`TYPESAFE_API_KEY`) | delete and remake at console.typesafe.ai, put it in `/opt/test-harness/harness/config.env` |
| Discord (`DISCORD_WEBHOOK`) | delete and remake in channel settings > Integrations > Webhooks, then `bash /opt/test-harness/harness/service/set-discord-webhook.sh` |
| Login in front of the page (`PAGE_HOST`), if any | at the service that provides it |

Do the `gh` and `claude` steps as the factory's user. Then look on GitHub for commits, pull requests and
settings changes you don't recognise.

## Practice run
Use a repo with `AUTO_MERGE=false`. It costs a few Claude calls.
1. `factory status` says `The factory is ON.`
2. `gh issue create --title "Practice" --body "Add the line: Practice run. to the end of README.md" --label "type:feature,state:ready"`
3. Run `factory status` until it shows `=== work: issue #N ===`.
4. Stop everything (1).
5. Check that it stopped (1).
6. Find the job and what it left (2 and 3).
7. Hold it (top of 4).
8. Start again (6). After two minutes, `gh issue view N` still shows `state:needs-approval`.
9. Drop it (4).
10. Write below what was unclear.

| Date | Who | What was unclear |
|---|---|---|
|  |  |  |
