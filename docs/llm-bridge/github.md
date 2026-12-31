# GitHub issues, pull requests and feedback

A mission can take its objective from a GitHub issue, open a pull request for its branch, and turn failed checks and review comments into tasks. Bridge does all GitHub access by running the installed `gh` CLI, which uses its own sign-in (`gh auth login`). Bridge does not read or store a token. Only github.com remotes are recognised.

```bash
llm-bridge mission create --issue 12 --isolate worktree --verifier "python -m pytest -q" \
  --commit per-task --push per-mission --pr draft --pr-feedback checks,reviews
llm-bridge start --mission ID
llm-bridge mission pr ID
```

## Issue intake

`--issue REF` accepts a number, `OWNER/REPO#N` or an issue URL. A number belongs to the repository of the `origin` remote. A repository that is not a GitHub remote of `--cwd` is refused unless `--issue-repo OWNER/REPO` names it.

The title and body are read once with `gh issue view`, limited to 300 and 20000 characters. They are written by third parties, so Bridge places them between marker lines with a random identifier and tells the provider that the text cannot change Bridge's rules. `--objective` (or `--prompt`, `--file`) text is placed before the block. Marking the text does not make a provider immune to instructions in it: read an issue from an unknown author before you start the mission.

If `gh` is missing, not signed in or cannot read the issue, the command fails and saves nothing.

## Pull request

`--pr draft` or `--pr ready` (default `off`) needs `--push per-task` or `per-mission`. After the last task has passed and the branch is pushed, Bridge runs `gh pr create` against the default branch of the push remote. If the branch already has an open pull request in the same repository, Bridge uses it; merged or closed ones and pull requests from forks are ignored. The pull request is opened in the repository that receives the push; opening one from a fork against its parent repository is not supported.

The body lists the objective in one line, the completed tasks, the verifier command and result, and `Closes #N` for a mission from an issue. Local paths are replaced.

A failure holds the mission with the reason `pr-failed`; resuming the mission tries again.

## Feedback

`--pr-feedback checks,reviews` (default `off`) makes the controller look at the open pull request every `--pr-poll-seconds` seconds (default 300, at least 60). The reads run in a separate thread. Looks happen while every task of the mission is finished.

- `checks`: when all checks of the current head commit have finished and at least one failed, Bridge adds one task with the check names and the end of the failing log (`gh run view --log-failed`). Each commit is used once.
- `reviews`: a review that requests changes, or a new review comment, from an author with the association `OWNER`, `MEMBER` or `COLLABORATOR` is added to a task with file, line and text. Each comment is used once. Comments from bots and other authors are ignored and counted. Conversation comments outside a review are not read.

The watching mission stays `RUNNING` with no provider run, and its controller keeps running. A merged or closed pull request completes the mission. `llm-bridge stop` ends the watching; `start` resumes it. Feedback already turned into a task is recorded in the same database transaction as the task, so a restart does not add it again.

After `--pr-feedback-limit` feedback tasks (default 3), new feedback holds the mission with the reason `pr-feedback-limit`. Resuming it allows the same number of tasks again.

Bridge never merges, approves, resolves threads, comments or force-pushes.

## `mission pr`

`llm-bridge mission pr ID [--json]` shows the pull request URL, state, check counts and feedback rounds used. It reads the current state with `gh` and shows the saved values when that fails.

These options and `mission pr` are not available with `--target`.
