# 0010. Bridge signals and removes only what it can prove it owns

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

The operator runs other tmux sessions and provider CLIs on the same machine. The kernel reuses process numbers, so a stored number can later belong to an unrelated process.

## Decision

- Bridge runs its terminals in its own tmux server on a private socket for each mission.
- It stores a process number together with the process start time. Except for the children named below, a process number alone never permits a signal.
- It signals nothing when the identity does not match or cannot be read.
- A child that the program started itself and has not yet waited for may be ended by its number alone. The kernel does not reuse that number before the program has waited for the child.
- It removes a socket only in its private directory and only when no server answers on it.
- Nothing is found or stopped by program name.

## Consequences

- Mission control needs `/proc` and therefore Linux.
- An orphaned process that cannot be identified is reported and left running.

Not met yet:

- The process in a tmux pane is a child of the tmux server. When recording it fails or a forced stop comes first, `_record_spawned_process` in `scheduler.py` and `_record_process` in `bridge_runtime.py` end it by number without comparing the start time. ([#143](https://github.com/chrisgleissner/llm-tools/issues/143))
- `run_pty_capture` in `common.py` still signals its child by number after it has waited for it, when the child itself ended with status 124 or 75. ([#143](https://github.com/chrisgleissner/llm-tools/issues/143))
- `_run_bounded_verifier` in `bridge_runtime.py` can signal the process group of a verifier by number after it has waited for the verifier. ([#143](https://github.com/chrisgleissner/llm-tools/issues/143))

## How it is checked

`tests/test_bridge_force_stop.py` presents a live process with a different identity. `tests/test_terminal_dead_station.py` presents foreign servers and sockets. New code that sends a signal depends on review.

## Links

- [Architecture](../llm-bridge/architecture.md), "Persistence and concurrency"
- [Runtime](../../llm_tools/bridge_runtime.py), `_signal_owned_process_tree`
- [Force-stop tests](../../tests/test_bridge_force_stop.py)
- [Station tests](../../tests/test_terminal_dead_station.py)
- [AGENTS.md](../../AGENTS.md), "Process hygiene"
