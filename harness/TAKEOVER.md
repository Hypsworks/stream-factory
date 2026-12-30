# Take over from the factory
Type `factory`, `systemctl` and `journalctl` commands as root. Type the others as the factory's
user (`runuser -u factory -- bash`) in the repo's folder: `REPO_DIR` in
`/opt/test-harness/harness/repos/<repo>.env`, or `/home/factory/factory` without such files.
If that file has a line `GH_CONFIG_DIR=...`, first type `export` and that line.
Replace `N` by the issue's number.

## 1. Stop everything
```bash
factory off                           # the factory, for all repos
systemctl stop stream-factory-page    # its web page, which can merge even when it is off
factory status
ps -u factory -o pid,args             # what still runs
```
**You should see** `The factory is OFF: turned off by hand`, and no `run.py`, `build.py`,
`verify.py`, `page.py` or `claude` in the last list. If not:
- `The factory is stopping.`: ask again. After a minute: `systemctl stop stream-factory`.
- `OFF` with another reason: it had already stopped itself. Without a reason, it can start by
  itself. To prevent that, as root:
  `echo "turned off by hand" > /home/factory/factory/.harness/halt.lock`
- `run.py` was started by hand: `touch .harness/halt.lock` in the folder it was started in.

**What stopping does.** Agents and tests are killed. Nothing is pushed or merged after that,
except what was already on its way to GitHub. A job being built goes back to `state:ready`:
its commits stay on the branch `auto/issue-N`, unfinished edits go into a git stash. (After
`systemctl stop` they stay in the folder, and the job stays `state:in-progress`.) A job in
review stays `state:in-review`. **Both start again when the factory does**, and a first try
then starts from zero. To prevent that, hold the job (4).

## 2. Find out what it was doing
```bash
journalctl -u stream-factory -n 200 --no-pager     # a build: === work: issue #N ===
grep work_started .harness/log.jsonl | tail -n 1   # the repo's last job: "issue": "N"
gh issue view N --comments                         # the request, the plan, the reports
```
Or `systemctl start stream-factory-page` and open http://localhost:8791 (only with
`<repo>.env` files). **You should see** **Latest events** and **Waiting for you**.

## 3. Find the half-finished work
```bash
git status                              # clean, or edits still in the folder
git stash list                          # edits put aside: harness: leftovers from issue N
git log --oneline main..auto/issue-N    # one line per commit
gh pr list --head auto/issue-N          # its pull request, if there is one
```
**You should see** at least one of these. If all are empty, nothing was made yet.

## 4. Finish it yourself, or drop it
First, for both, **hold** it, so that the factory leaves it alone. Then free its branch:
```bash
gh issue edit N --add-label state:needs-approval \
  --remove-label state:ready,state:in-progress,state:in-review    # prints its address
git worktree list    # shows a factory-review- folder? git worktree remove --force <folder>
```
**Finish it.** Nobody checks this but you, and merging a website can put it live.
```bash
git checkout auto/issue-N
git stash pop "stash@{0}"      # only if 3 showed a stash of N; use its number
git add -A && git commit -m "Finish #N"    # after your own edits and tests
git push -u origin auto/issue-N
gh pr create --base main --head auto/issue-N --fill    # unless 3 showed one
gh pr merge auto/issue-N --squash
gh pr view auto/issue-N --json state    # you should see MERGED; only then go on
gh issue close N
git checkout main
```
**Or drop it.** This throws the work away. Errors about things that don't exist are fine.
```bash
git stash push -u              # edits still in the folder
git checkout main && git branch -D auto/issue-N
git push origin --delete auto/issue-N    # GitHub then closes its pull request
gh issue close N --reason "not planned"
git stash list                 # for each stash of N: git stash drop "stash@{0}"
```
**You should see** nothing of N when you repeat 3.

## 5. Take back what was already merged
**A change to a project.** `systemctl start stream-factory-page` (it can merge while
the factory is off), then open `http://localhost:8791/issue/<repo>/N`. Tick **Prepare a pull
request that takes this change back out** and press **Undo this change**. **You should see**
the link **The pull request that undoes this change**. No page or button, or it refuses? Open
the address from `gh pr view auto/issue-N --json url` and press GitHub's own **Revert**.
Either way you get a new pull request, number `U`. Read it (`gh pr diff U`), then merge it:
```bash
gh pr merge U --squash
gh pr view U --json state      # you should see MERGED
```
Data and database changes don't come back. Don't reopen the issue: that can stop the factory.

**An update of the factory.** `factory back` returns to the version before it. **You should
see** `Went back. It was off, so this version has not been started yet.` Your settings stay,
and the page starts again. Doing it twice returns to the newer version.

## 6. Start again
Hold (4) every job that must not go on. Edits left in the folder keep every job from starting,
and a job left `state:in-progress` is not picked up by itself:
```bash
git stash push -u              # only if git status shows edits; it puts them aside
gh issue edit N --add-label state:ready --remove-label state:in-progress    # to go on with N
factory on                     # as root
systemctl start stream-factory-page
```
**You should see** `The factory is ON.` If `run.py` was started by hand, don't use `factory on`.
In the folder it was started in, type `rm .harness/halt.lock` and then
`python3 /opt/test-harness/harness/scripts/run.py` (or the `run.py` it was started from).
**You should see** `OK` about every half minute.

## If a login may have leaked
Stop everything (1). Assume all of these leaked. Withdraw each **where it was made**, because
signing out here doesn't stop a copy. Then make a new one. (Sites change: names may differ.)
- GitHub, one per `GH_CONFIG_DIR`: revoke GitHub CLI at https://github.com/settings/applications
  (a token: https://github.com/settings/tokens). Then `gh auth login`.
- SSH key, if `git remote -v` shows `git@`: replace it at https://github.com/settings/keys.
- Claude: delete the authorization tokens at https://claude.ai/settings/claude-code (an API key:
  https://platform.claude.com/settings/keys). Then start `claude` and type `/login`.
- `TYPESAFE_API_KEY` (console.typesafe.ai): put it in `/opt/test-harness/harness/config.env`.
- `DISCORD_WEBHOOK` (channel settings, Integrations, Webhooks): as root,
  `bash /opt/test-harness/harness/service/set-discord-webhook.sh`
- The login in front of the page, if `PAGE_HOST` is set.

## Practice run
1. Pick a quiet moment and a repo with `AUTO_MERGE=false`. `factory status` says it is ON.
2. `gh issue create --title "Practice" --body "Add a line to README.md" --label state:ready`
3. Repeat `factory status` until it shows `=== work: issue #N ===`.
4. Stop everything and check it (1). Find the job (2) and what it left (3).
5. Hold it, then drop it (4).
6. Start again (6). After two minutes, `gh issue view N` still says it is closed.

Date: ____________ What was unclear: ______________________________________________
