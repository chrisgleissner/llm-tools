# 0017. Tests use no live provider, no credentials and no real operator state

Date: 2026-12-31

Topic: Project

Status: Proposed

## Context

A test that starts a real provider CLI uses paid capacity. A test that writes to the real state directory changes the operator's missions. `tests/conftest.py` states the first reason.

## Decision

The test suite runs with fake provider commands, an empty home directory and private state, cache and runtime directories. It needs no network service outside the machine and never suspends the machine.

Checks against real providers and real hardware are separate scripts that a person starts.

## Consequences

- A provider change is tested with recorded or invented output. A changed real CLI is noticed only by a live probe.
- A manual experiment sets its own state directory.

Not met yet:

- None found.

## How it is checked

`tests/conftest.py` puts failing stand-ins for the provider CLIs first on the path and removes provider tokens. `tests/state_guard.py` fails the session when a test mission appears in the real database. `tests/process_hygiene.py` fails a test that leaves a process behind. No test blocks outgoing network connections in general.

## Links

- [Test setup](../../tests/conftest.py), `_no_live_provider_launch`
- [State guard](../../tests/state_guard.py)
- [Process hygiene](../../tests/process_hygiene.py)
- [AGENTS.md](../../AGENTS.md), "Test strategy"
