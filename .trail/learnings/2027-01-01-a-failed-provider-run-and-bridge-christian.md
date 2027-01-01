---
title: "A failed provider run and Bridge's decision to retry it must be saved together"
author: Christian
date: 2027-01-01
branch: train/launch
id: l-deee8d46
scope: repo
status: active
src: agent
touches:
  - llm_tools/bridge_runtime.py
  - tests/test_bridge_failed_run_atomic.py
---

## Decided
The end of a provider run, its diagnosis and the decision to continue the task are written in one database transaction. Slow Git work runs after it. Readers such as status, wait and notifications therefore never see a failed task that Bridge is about to retry.

In the code: `BridgeMissionHooks.after_iteration` in `llm_tools/bridge_runtime.py`; `tests/test_bridge_failed_run_atomic.py` reads the state after every commit.

## Tried and ruled out
Treating the CI failure as a flaky test: a group retry test saw two needs-you flags too many only on slow runners, but the cause was a real window between two commits.

## Watch out
Nothing slow may run inside that transaction, because it holds the write lock. An error inside it rolls back the recorded end, so the handler records the end again before it raises.
