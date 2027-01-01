# 0005. Every tool works without a coordinator

Date: 2026-12-31

Topic: Architecture

Status: Accepted

## Context

The coordinator, the worker service and the web console were added to tools that already worked on one machine. The requirement is REV-007. The reason is not documented.

## Decision

The five command-line tools work completely on one machine without a coordinator, a worker or remote settings. Distributed use is optional and is started by an explicit enrolment or sign-in.

`--target` selects another machine. A target that is unknown or offline fails. It never falls back to local execution.

## Consequences

- A new Bridge feature works locally first. The coordinator adds access to it.
- Mission data stays on the machine that runs the mission. The coordinator holds an index and copies of events.

Not met yet:

- None found.

## How it is checked

`tests/test_standalone_compatibility.py` runs each of the five tools without any remote configuration. `tests/test_bridge_remote.py` covers target selection. Whether a new feature needs a coordinator without cause depends on review.

## Links

- [Standalone test](../../tests/test_standalone_compatibility.py)
- [README](../../README.md), "Distributed use (optional)"
- [DECISIONS](../distributed/DECISIONS.md), D3
- [Requirement REV-007](../distributed/spec/rev.md)
