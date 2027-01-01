# Groups of missions

A group runs several issues, or several parts of a plan, at the same time. Each one is an ordinary mission in its own git worktree and on its own
branch. The group adds a shared limit on provider runs and one view. There is no group process: each mission's controller takes a place before it
starts a provider.

## Three issues at once

```text
$ llm-bridge group create --issue 12,13,14 --verifier "python -m pytest -q"
Created group 7c1e22ab · 3 missions · 3 at once
Next  llm-bridge group start 7c1e22ab
$ llm-bridge group start 7c1e22ab
Group 7c1e22ab: started
  1  5824e214  Issue 12  started
  2  ff233a12  Issue 13  started
  3  debd9508  Issue 14  started
Next  llm-bridge group status 7c1e22ab
$ llm-bridge wait --group 7c1e22ab
$ llm-bridge group status 7c1e22ab
Group 7c1e22ab · finished · 3 of 3 passed the verifier
  1  5824e214  Issue 12  COMPLETED  claude  done
  2  ff233a12  Issue 13  COMPLETED  claude  done
  3  debd9508  Issue 14  COMPLETED  codex   done
Next  llm-bridge group merge 7c1e22ab
$ llm-bridge group merge 7c1e22ab
Group 7c1e22ab · merging into bridge/issues-12-13-14-7c1e22ab
  1  Issue 12  merged, verifier passed
  2  Issue 13  merged, verifier passed
  3  Issue 14  merged, verifier passed
Next  git -C /home/you/project merge --no-edit bridge/issues-12-13-14-7c1e22ab
```

`wait` without `--for` ends when every mission is finished or needs you. `--for finished` alone keeps waiting while a mission is held or waits for
your review; `group status` names what it needs.

When the group is finished, `group status` names `llm-bridge group merge GROUP` instead of the separate branches (see [Merge](#merge)). Add
`--push per-mission --pr draft` to `create` to get one draft pull request per mission instead. `--push` needs a push remote for new branches (`git config remote.pushDefault origin`); `create` checks this before it saves anything.

## Create

`llm-bridge group create` takes exactly one of:

- `--issue 12,13,14`: the same references as `mission create --issue`, read with `gh` before anything is saved.
- `--file PLAN.md`: each `## ` heading outside a code block starts a mission (the heading is its name, the text its objective). Text before the first
  heading is added to every objective. Code blocks follow the CommonMark fence rules. `-` reads standard input.

A group has 2 to 8 missions. `--at-once N` (1 to 8, default 3) is the number of provider runs at the same time. All other options are those of
`mission create` and apply to every mission. Three are fixed: each mission has its own worktree, commits per task, and needs a verifier (`--verifier`
or `--verifier-name`). Git needs a `user.name` and `user.email` for the commits: `group create` and `group start` refuse without them, before any
provider runs. A single `mission create` commits only with `--commit per-task`; a group always does, because `group merge` combines the branches, and
`group create --commit none` is refused. A budget applies to each mission, so three missions may use three times the budget.

If any step fails, `create` removes what it made. If the process is killed, `group status` shows for example `2 of 3 created`; `group start` refuses
and `llm-bridge group delete GROUP` removes the rest. That includes the worktree and branch of a member whose creation was cut off, unless they
hold commits or files beyond the start commit; those are kept and named. For a single `mission create`, the branch name ends in the ID that
`llm-bridge mission delete ID` takes, and every `mission delete` also removes such leftovers.

## A new worktree needs setup

A worktree has no git-ignored files, so `node_modules`, `.venv` or `.env` are missing. `--setup COMMAND` runs once in each new worktree before its
first provider run:

```bash
llm-bridge group create --issue 12,13 --setup "npm ci" --verifier "npm test"
llm-bridge mission create --isolate worktree --setup "uv sync" --prompt "Fix the parser"
```

There is no shell: the command is split into words. Unquoted `;`, `&`, `|`, `<` and `>`, a leading `cd` and a leading `NAME=value` are refused
(use `sh -c '...'` for a shell). It has 600 seconds (`--setup-timeout`), and its output
is in `runtime/mission-<id>/setup.log` under the Bridge state directory. While it runs, `status` shows `setting up`, `mission set --setup` is refused, and `stop` ends it with
its child processes. A process that the command detaches from itself (a daemon) is not stopped. When it fails, the mission is held: `status` shows the program, the exit status and the log path; events hold the program name
only, not its arguments. Fix the cause, or change the command with `llm-bridge mission set --mission ID --setup CMD`, and run
`llm-bridge resume --mission ID`, which runs the command again. Setup uses no place of the group, so
several can run at the same time. Like a verifier it can only be set by the local operator, not through a coordinator or MCP.

A setup command usually creates git-ignored files. When it ends, Bridge records the ignored paths that were not there before it. Once the branch
is merged, `group delete` and `mission delete` remove the worktree if it holds no other ignored file and no recorded single file that changed
since, and no recorded folder with a file added or changed after the run that made it (a deletion inside it is not noticed). Any other ignored file, an
uncommitted change, an untracked file or an unmerged commit keeps the worktree.

In every isolated mission, with or without `--setup`, git-ignored folders named `node_modules`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`,
`.mypy_cache`, `.ruff_cache`, `.tox` or `.nox` never keep the worktree and are removed with everything in them; no other name is treated this way. The question and the result name the worktree, the branch and what
is removed. `mission export` does not save the setup command.

## Status, stop and delete

| Command | Effect |
|---|---|
| `llm-bridge group start GROUP` | Starts every mission that is not running or finished. It does not attach. |
| `llm-bridge group status [GROUP]` | One line per mission, what needs you, the next command. Without an ID: the only unfinished group of this repository. |
| `llm-bridge group merge GROUP` | Combines the finished missions on one branch and verifies each merge. |
| `llm-bridge group stop GROUP` | Stops every mission. Safe to repeat; `group start` continues. |
| `llm-bridge group cancel GROUP` | Cancels the unfinished missions (asks first, or `--yes`). |
| `llm-bridge group delete GROUP` | Deletes the missions (asks first, or `--yes`). A mission with unmerged work is kept and named; exit status 4. |
| `llm-bridge wait --group GROUP` | Waits for every mission, with the same options as `wait`. |

`GROUP` is an ID or a unique prefix. The mission commands (`status --mission`, `attach`, `task approve`, `mission delete`) work on each member.
`mission list --json` shows `group` for each mission. `group status --json` returns `group`, `counts` and `members`.

`group stop` is the ordinary `stop` for every mission: a provider run in progress ends first, and its result then waits for you, as for a single
mission (`task approve` or `task reject`). Until then the group shows `stopping` and `group start` refuses those members with exit status 1.
To restart, wait first:

```bash
llm-bridge group stop GROUP
llm-bridge wait --group GROUP --for stopped,finished,failed,created,paused
llm-bridge group start GROUP
```

A mission that waits for a place shows `waiting for a place`; the one that waited longest is next. A mission that is blocked, failed, paused or
watching its pull request uses no place, and the others continue. If a controller is killed while its provider runs, the place stays taken until the
provider ends.

Each mission's events (`llm-bridge events --mission ID`) record that it joined the group, that its merge started and how it ended, and that the group was
deleted.

Exit status: 0 success, 1 a mission could not be started or stopped, 2 usage, 3 no such group, 4 wrong state or a mission was kept.

## Capacity

The missions of a group share what they learn about the providers:

- **Low provider.** When a provider has less than 20 % left in any window and another mission of this machine uses it, a group member takes the next
  ready provider. If there is none, it waits awake until that run ends; `group status` shows for example `claude is low and in use`. Missions outside
  a group keep their selection, but their runs count. `llm-bridge steer --kind handoff --to PROVIDER` overrides the rule once.
- **Limit.** When a provider reports its usage limit, or a member's run ends with an HTTP 429, the usage is read again. If it confirms the limit, no
  mission of this machine starts that rotation entry until the reset. An entry is the provider name or a declared route: a limit found by plain
  `claude` does not hold back a declared route on the same account, nor the other way round. If it cannot be read, the pause is 5 minutes, and longer when the limit repeats. Usage
  that shows more than 5 % left contradicts the limit, and nothing is blocked. After any other failure
  the mission selects again, and the provider that failed waits 30 seconds, then twice as long each time, up to 15 minutes. A task fails after 6 failed
  runs with one provider (about 15 minutes), 11 with two; a single mission makes its retries inside one run instead.
- **Reset.** After a reset that several members waited for, `--at-once` of them start and the others wait for a place. Until then `group status` shows
  `usage limit until 16:40`.
- **Suspend.** With `mission set --suspend-when-rate-limited on`, the machine sleeps only when every other running mission only waits for a reset too, and it wakes for the
  earliest one. After a wake, no mission suspends it again within 60 seconds.

In `group status --json`, `waiting_for` is `place`, `provider` or `capacity`, and `until_epoch` is the time of the reset when it is known.

## Merge

`llm-bridge group merge GROUP` creates the branch `bridge/<name>-<id>` at the tip of the branch the missions came from. Each call makes a fresh
worktree under the Bridge state directory at the last verified commit and removes it at the end, also after an error; do not keep files in it. After
a killed call, the next one removes that worktree. For each completed mission with commits, in order, the call runs `git merge --no-ff` and then the
verifier. `--setup` runs once in each call, and once more when the verifier fails after a merge, before the verifier is tried a second time. Before
every verifier run, git-ignored files that an earlier verifier run made are removed, and so is every file changed after `--setup` inside a folder that `--setup`
made. Dependency folders and the other files of `--setup` stay. Initialised submodules are updated after the checkout and after each merge; if that fails
or leaves changes, the call stops before the verifier. The group branch moves only when the verifier passed. Missions that are not completed or have
no commit are named and skipped.

Your checkout, index, branch and stash, your other worktrees, and the mission branches, are not changed, and nothing is pushed. The call ends with
the `git merge` command that brings the group branch into your branch; run it, then `llm-bridge group delete GROUP` removes the missions and the
group branch. A group branch with commits that are not in your branch is kept and named.

It stops at the first mission that fails, with exit status 1, and prints the next commands:

- Conflict, or a failing verifier: merge the group branch into the mission's worktree, fix and commit there, and run `group merge` again.
- A commit that git refuses (hook, signing, missing `user.name` or `user.email`): fix what git names and run it again.
- Verifier files that differ from those recorded at `create`: the verifier is not run. Read the diff, then add `--approve-verifier TOKEN` with the
  printed token (at least 16 characters), which is valid for that file content only.

Running the command again continues from the last verified commit, also after Ctrl-C (exit status 130), a killed process or a reboot. Ctrl-C lets a
running git step end first. It refuses, with exit status 4, while another `group merge` runs, when the group branch is checked out, when the branch
the missions came from is gone, or when the group branch has a commit that `group merge` did not make; the message names it and the command that
keeps it on another branch. If your branch moved on, the output says so, and the final `git merge` combines both or reports the conflicts.

## Limits of this version

- With unreadable usage, no provider counts as low. The rule compares rotation entries, so a run that
  uses a declared route does not hold back a member that selects plain `claude` on the same account.
- llm-bridge 1.4.0 and older cannot open the database of this version, with or without groups.
- Remote (`--target`) and MCP clients cannot create or control groups.
