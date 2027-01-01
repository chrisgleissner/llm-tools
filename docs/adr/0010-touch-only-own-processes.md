# 0010. Bridge signals and removes only what it can prove it owns

Date: 2026-12-31

Topic: Safety

Status: Proposed

## Context

The operator runs other tmux sessions and provider CLIs on the same machine. The kernel reuses process numbers, so a stored number can later belong to an unrelated process.

## Decision

- Bridge runs its terminals in its own tmux server on a private socket for each mission.
- It stores a process number together with the process start time. A process number alone never permits a signal.
- It signals nothing when the identity does not match or cannot be read.
- It removes a socket only in its private directory and only when no server answers on it.
- Nothing is found or stopped by program name.

## Consequences

- Mission control needs `/proc` and therefore Linux.
- An orphaned process that cannot be identified is reported and left running.

Not met yet:

- When recording a new child process fails or a forced stop comes first, the program ends this child by number only, without comparing the start time. The places are `_record_process` in `bridge_runtime.py`, `_record_spawned_process` in `scheduler.py` and the terminal capture in `common.py`.
- After a timeout, `run_gh` in `bridge_github.py` and `_run` in `bridge_notify.py` also end their own child by number without comparing the start time. The child has not been waited for at that moment, so its number cannot belong to another process, but the rule asks for the start time.

## How it is checked

`tests/test_bridge_force_stop.py` presents a live process with a different identity. `tests/test_terminal_dead_station.py` presents foreign servers and sockets. New code that sends a signal depends on review.

## Links

- [Architecture](../llm-bridge/architecture.md), "Persistence and concurrency"
- [Runtime](../../llm_tools/bridge_runtime.py), `_signal_owned_process_tree`
- [Force-stop tests](../../tests/test_bridge_force_stop.py)
- [Station tests](../../tests/test_terminal_dead_station.py)
- [AGENTS.md](../../AGENTS.md), "Process hygiene"
