# 0007. Mission state is durable in SQLite, and every view is a projection

Date: 2026-12-31

Topic: Architecture

Status: Proposed

## Context

A mission must survive a crash, a closed terminal and a restart. `docs/llm-bridge/architecture.md` gives the reason for SQLite: JSON files would need a journal and a recovery procedure to keep task, command and event consistent.

## Decision

The Bridge database on the machine that runs the mission is the only source of truth.

- A state change and its event are written in one transaction, by `BridgeStore`.
- The database uses WAL and full synchronous commits.
- The console, the CLI, the JSON output and the coordinator show projections. They do not keep state that the database lacks.
- Mission data is in the state directory, not in the cache directory.

## Consequences

- Clients change a mission by a transition of the store or by a durable command, not by writing files.
- Read paths can open the database read-only.

Not met yet:

- `bridge_backup.py` writes to the event sequence table directly during a restore. The worker keeps its own small database of command outcomes.
- Creating an empty mission group and saving the progress of `group merge` write no event. Every change to a member mission writes one.

## How it is checked

`tests/test_bridge_store.py` covers transactions and rollback. `tests/test_bridge_missions.py` checks that one service module holds no SQL. No test forbids a write from another module; that depends on review.

## Links

- [Architecture](../llm-bridge/architecture.md), "Persistence and concurrency"
- [Store](../../llm_tools/bridge_store.py)
- [Store tests](../../tests/test_bridge_store.py)
- [Status projection](../../llm_tools/bridge_monitor.py)
