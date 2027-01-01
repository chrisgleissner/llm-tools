# 0016. Missions run on Linux; other platforms get the parts that work there

Date: 2026-12-31

Topic: Project

Status: Accepted

## Context

Mission control needs tmux, POSIX terminals and `/proc`. D8 gives the reason for the limit: a port would need a second terminal and locking implementation, and no operator asked for it.

## Decision

| Part | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Coordinator, web console, remote client | yes | yes | yes |
| `llm-usage`, `llm-scheduler`, `ralph-robin` | yes | yes, without suspend | no |
| Bridge console, missions, worker | yes | no | no |

Python 3.11 is the oldest supported version. A part that is not supported says so in one message and does not fail with a traceback. Code asks for an ability, not for the name of a distribution.

## Consequences

- CI runs on x86-64 and ARM64 for each of the three systems.
- A test is skipped on a platform only with a reason in `tests/conftest.py`.

Not met yet:

- Suspend and wake are not run in CI on any platform.

## How it is checked

`.github/workflows/test.yml` runs the platform matrix, and `tests/test_workflow_hardening.py` checks that it covers six platforms. `tests/test_windows_policy.py` checks the refusals. `tests/test_python311_syntax.py` checks the syntax.

## Links

- [DECISIONS](../distributed/DECISIONS.md), D8
- [CI workflow](../../.github/workflows/test.yml)
- [Windows policy test](../../tests/test_windows_policy.py)
- [Platform skips](../../tests/conftest.py)
- [README](../../README.md), "Distributed use (optional)"
