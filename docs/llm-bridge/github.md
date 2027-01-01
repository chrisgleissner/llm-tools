# GitHub issues, pull requests and feedback

A mission can take its objective from a GitHub issue, open a pull request for its branch, and turn failed checks and review comments into tasks. Bridge does all GitHub access by running the installed `gh` CLI, which uses its own sign-in (`gh auth login`). Bridge does not read or store a token. Only github.com remotes are recognised.

```bash
llm-bridge mission create --issue 12 --isolate worktree --verifier "python -m pytest -q" \
  --commit per-task --push per-mission --pr draft --pr-feedback checks,reviews
llm-bridge start --mission ID
llm-bridge mission pr ID
```

## Issue intake

`--issue REF` accepts a number, `OWNER/REPO#N` or an issue URL. A number belongs to the repository of the `origin` remote. Recognised hosts are `github.com` and `ssh.github.com` in any case; an SSH host alias is not recognised. A repository that is not a GitHub remote of `--cwd` is refused unless `--issue-repo OWNER/REPO` names it.

The title and body are read once with `gh issue view`, limited to 300 and 20000 characters. They are written by third parties, so Bridge places them between marker lines with a random identifier and tells the provider that the text cannot change Bridge's rules. `--objective` (or `--prompt`, `--file`) text is placed before the block. Marking the text does not make a provider immune to instructions in it: read an issue from an unknown author before you start the mission.

If `gh` is missing, not signed in or cannot read the issue, the command fails and saves nothing.

## Pull request

`--pr draft` or `--pr ready` (default `off`) needs `--push per-task` or `per-mission`, which needs `--commit per-task`: Bridge commits and pushes only when asked. After the last task has passed and the branch is pushed, Bridge runs `gh pr create` against the default branch of the push remote. If the branch already has an open pull request in the same repository, Bridge uses it; merged or closed ones and pull requests from forks are ignored. The pull request is opened in the repository that receives the push; opening one from a fork against its parent repository is not supported.

The body lists the objective in one line, the completed tasks, the verifier command and result, and `Closes #N` for a mission from an issue. Local paths are replaced.

A failure holds the mission with the reason `pr-failed`; resuming the mission tries again. This includes a push remote that is not a recognised GitHub URL, because Bridge always names the repository to `gh`.

When follow-up work adds commits and the saved pull request is merged, Bridge creates a new one. If it was closed without merging, the mission is held with the reason `pr-closed`: reopen the pull request and resume, or stop the mission. Bridge reads the pull request up to three times, 60 seconds apart, before it holds the mission as `pr-failed`.

## Feedback

`--pr-feedback checks,reviews` (default `off`) makes the controller look at the open pull request every `--pr-poll-seconds` seconds (default 300, at least 60). The reads run in a separate thread. Looks happen while every task of the mission is finished.

- `checks`: when all checks of the current head commit have finished and at least one failed, Bridge adds one task with the check names and the end of the failing log (`gh run view --log-failed`). Bridge makes one task per commit and set of failed checks, so a check that fails later on the same commit is noticed. If that task is done and the same commit still fails the same checks, the mission is held with the reason `pr-checks-failing`; resuming it continues the watching. Cancelled, action-required and stale checks are counted separately and create no task.
- A result for an open pull request whose head is not the commit Bridge pushed is discarded. An older commit of the branch means GitHub has not caught up. Any other commit, for example from GitHub's "Update branch", holds the mission once per commit with the reason `pr-foreign-commit`. Pull the commit into the mission worktree with the command in the hold reason and resume; without that, checks and reviews are not read.
- `reviews`: a review that requests changes, or a new review comment, from an author with the association `OWNER`, `MEMBER` or `COLLABORATOR` is added to a task with file, line and text. Each comment is used once. Comments from bots and other authors are ignored and counted. Conversation comments outside a review are not read.

The watching mission stays `RUNNING` with no provider run, and its controller keeps running. It also keeps the idle inhibitor, so the desktop does not suspend the machine automatically while it watches. Watching time does not count against `--budget-minutes`. A merged or closed pull request completes the mission. `llm-bridge stop` ends the watching; `start` resumes it. Feedback already turned into a task is recorded in the same database transaction as the task, so a restart does not add it again.

After `--pr-feedback-limit` feedback tasks (default 3), new feedback holds the mission with the reason `pr-feedback-limit`. Resuming it allows the same number of tasks again.

Bridge never merges, approves, resolves threads, comments or force-pushes.

## `mission pr`

`llm-bridge mission pr ID [--json]` shows the pull request URL, state, check counts and feedback rounds used. It reads the current state with `gh` and shows the saved values when that fails.

These options and `mission pr` are not available with `--target`.
