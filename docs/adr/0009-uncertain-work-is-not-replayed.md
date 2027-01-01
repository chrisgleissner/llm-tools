# 0009. Work that ended without a recorded exit is marked uncertain and is not repeated silently

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

A provider run can change files, push commits and use paid capacity. After a crash nobody knows how far it came. `docs/llm-bridge/architecture.md` calls this work potentially non-idempotent.

## Decision

- The intent to start a provider is stored before the start.
- When a run ends without a recorded exit, for example after a crash of the controller, its operation becomes `UNCERTAIN` and its task `BLOCKED`. An explicit act of the operator starts it again.
- A run with a recorded exit may be repeated automatically. After a provider failure the task goes to the next provider, up to the failure budget of the mission. A run that the watchdog stopped (status 75) is handed on once per task; a second stop blocks the task. A run that ended at a confirmed usage limit counts neither against the failure budget nor as the one stop by the watchdog.
- A changing request carries an identifier. A second delivery returns the stored result and does not repeat the effect.
- A failure in the middle of a change is reported as `uncertain`, not as `failed`.

## Consequences

- An automatic repeat after a failure starts from the files that the failed run left behind.
- Some missions wait for the operator after a crash although the work was complete.
- `stop --force` followed by `start` runs the interrupted task again. This is the operator's explicit act.

Not met yet:

- A worker that crashes after an effect and before recording it can run a command a second time after its restart. D52 and `docs/distributed/protocol.md` state this window. ([#142](https://github.com/chrisgleissner/llm-tools/issues/142))

## How it is checked

`tests/test_bridge_store.py` and `tests/test_bridge_status_honesty.py` cover recovery. `tests/test_bridge_worker.py` delivers every changing operation twice. The chaos tests interrupt real processes.

## Links

- [Architecture](../llm-bridge/architecture.md), "State and interruption contracts"
- [Handover after a failure](../../llm_tools/bridge_runtime.py), `after_iteration`
- [Counting of failed runs](../../llm_tools/bridge_store.py), `continue_task_after_provider_failure`
- [Command layer](../../llm_tools/bridge_commands.py)
- [Worker tests](../../tests/test_bridge_worker.py)
- [Status tests](../../tests/test_bridge_status_honesty.py)
- [DECISIONS](../distributed/DECISIONS.md), D2, D52
