# 0012. Risky abilities are off until the operator turns them on

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

A person with a coordinator token could otherwise change missions, type into terminals or start commands on every worker. D5 gives the reason for the worker rule: a compromised coordinator cannot change anything on a read-only worker. D47 gives the reason for the verifier rule.

## Decision

- A worker is read-only for remote clients. Control, terminal view, mission creation, power operations and restore have a separate enrolment flag each. The worker itself enforces them.
- A command line is never accepted over the network. A remote client can only name a verifier that the worker's own configuration declares.
- The tools add no provider flag that skips permission prompts or the sandbox.
- Committing and pushing by Bridge are off by default. `group create` is the explicit request for commits: a group exists to combine the branches of its missions, and its help says that it commits. The commits belong on the branch that Bridge made for each mission, in its own worktree, and `group merge` combines them on a branch of the group. They are pushed only with `--push`. Bridge never uses a force push. It pushes to the default branch of a repository only when the mission was created with `--push-default-branch`.
- Suspending and waking the machine are off by default in `llm-scheduler` and Bridge. `ralph-robin` is the exception that 0014 describes.
- A tool answers a folder-trust question of a provider only when the operator turned that on, because trust lets files of the folder run commands. Where a tool still does it by default, the default changes, with a transition for unattended use (0004).

## Consequences

- The operator grants an ability on the machine that carries the risk.
- The administrator role of the coordinator does not replace a worker flag.

Not met yet:

- `llm-scheduler` and `ralph-robin` answer a recognised folder-trust question of a provider by default. `--no-auto-confirm` turns this off. The terminal capture of a Copilot usage read (`capture_copilot_screen` in `common.py`) also answers it, without a switch. A Bridge mission already does it only with `--trust-folder`. ([#148](https://github.com/chrisgleissner/llm-tools/issues/148))
- `commit_task` commits to the branch that is checked out in the worktree. It does not check that this is the mission's own branch. ([#162](https://github.com/chrisgleissner/llm-tools/issues/162))
- A remote client that may create missions can set `trust_folder`. No separate worker flag covers this. ([#163](https://github.com/chrisgleissner/llm-tools/issues/163))

## How it is checked

`tests/test_safe_defaults.py` reads the defaults from the code. For suspend it checks only the options, not what `ralph-robin` does. `tests/test_bridge_worker.py` checks the refusals of the worker. `tests/test_bridge_orch_commit_budget.py` checks that no git call forces and that the default branch is refused. A new ability without a test is noticed only by review.

## Links

- [Safe defaults](../distributed/safe-defaults.md)
- [Safe defaults test](../../tests/test_safe_defaults.py)
- [Worker](../../llm_tools/bridge_worker.py)
- [Commit and push rules](../../llm_tools/bridge_publish.py)
- [DECISIONS](../distributed/DECISIONS.md), D5, D9, D47, D55
