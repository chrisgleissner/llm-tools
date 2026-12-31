# 0011. The local tools open no network port, send no telemetry and keep files private

Date: 2026-12-31

Topic: Safety

Status: Proposed

## Context

Prompts, provider output and usage data can hold secrets. `docs/distributed/safe-defaults.md` gives the reasons: a tool that opens a TCP port is reachable by others, and usage data and mission text must not leave the machine unless the operator enrols a worker.

## Decision

- The Python tools listen on no network port. The usage sampler uses a Unix socket for its own user only. Workers connect outwards.
- There is no telemetry.
- The tools connect only to provider quota and sign-in services, to a coordinator the operator enrolled with, and to other destinations the operator configured.
- State, cache and log files are readable by the operator only.
- Credentials are not written to logs, events or diagnostic files. The provider CLI keeps its own sign-in.

## Consequences

- The coordinator is the only component with a network port. It binds to the local machine unless the operator changes that.
- A new host name in the source needs a review.

Not met yet:

- D57 decides an update check for the coordinator. It is off by default and does not exist yet.

## How it is checked

`tests/test_safe_defaults.py` searches the package for network listeners and for unknown host names in URLs, and checks file permissions. A host name that is put together at run time is not found. `tests/test_bridge_bundle.py` covers the redaction of the diagnostic bundle. Secrets in new log lines depend on review.

## Links

- [Safe defaults](../distributed/safe-defaults.md)
- [Safe defaults test](../../tests/test_safe_defaults.py)
- [README](../../README.md), "Privacy and safety"
- [Usage service](../../llm_tools/usage_service.py)
- [DECISIONS](../distributed/DECISIONS.md), D4, D6, D57
