# 0009. Interrupted work is marked uncertain and is not repeated silently

Date: 2026-12-31

Topic: Safety

Status: Proposed

## Context

A provider run can change files, push commits and use paid capacity. After a crash nobody knows how far it came. `docs/llm-bridge/architecture.md` calls this work potentially non-idempotent.

## Decision

- The intent to start a provider is stored before the start.
- After a crash an unresolved operation becomes `UNCERTAIN` and its task `BLOCKED`. An explicit act of the operator starts it again.
- A changing request carries an identifier. A second delivery returns the stored result and does not repeat the effect.
- A failure in the middle of a change is reported as `uncertain`, not as `failed`.

## Consequences

- Some missions wait for the operator after a crash although the work was complete.
- `stop --force` followed by `start` runs the interrupted task again. This is the operator's explicit act.

Not met yet:

- A worker that crashes after an effect and before recording it can run a command a second time after its restart. D52 and `docs/distributed/protocol.md` state this window.

## How it is checked

`tests/test_bridge_store.py` and `tests/test_bridge_status_honesty.py` cover recovery. `tests/test_bridge_worker.py` delivers every changing operation twice. The chaos tests interrupt real processes.

## Links

- [Architecture](../llm-bridge/architecture.md), "State and interruption contracts"
- [Command layer](../../llm_tools/bridge_commands.py)
- [Worker tests](../../tests/test_bridge_worker.py)
- [Status tests](../../tests/test_bridge_status_honesty.py)
- [DECISIONS](../distributed/DECISIONS.md), D2, D52
