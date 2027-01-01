# 0011. The local tools open no network port, send no telemetry and keep files private

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

Prompts, provider output and usage data can hold secrets. `docs/distributed/safe-defaults.md` gives the reasons: a tool that opens a TCP port is reachable by others, and usage data and mission text must not leave the machine unless the operator enrols a worker.

## Decision

- The Python tools listen on no network port. The usage sampler uses a Unix socket for its own user only. Workers connect outwards.
- There is no telemetry.
- The tools connect only to provider quota and sign-in services, to a coordinator the operator enrolled with, and to other destinations the operator configured.
- The worker and the remote client connect to a coordinator only over TLS and check its certificate and host name. An address without TLS is refused. No option turns the checks off.
- State, cache and log files are readable by the operator only.
- Credentials are not written to logs, events or diagnostic files. The provider CLI keeps its own sign-in.

## Consequences

- The coordinator is the only component with a network port. It binds to the local machine unless the operator changes that.
- The coordinator can check for a newer release. The setting `update_check` is off by default. When the operator turns it on, the coordinator asks the public GitHub releases API of this project once a day, or hourly after a failed request. It sends nothing that identifies the operator or the installation.
- A new host name in the source needs a review.

Not met yet:

- None found.

## How it is checked

`tests/test_safe_defaults.py` searches the package for network listeners and for unknown host names in URLs, and checks file permissions, the certificate checks and the refusal of addresses without TLS. A host name that is put together at run time is not found. `tests/test_bridge_bundle.py` covers the redaction of the diagnostic bundle. Secrets in new log lines depend on review.

## Links

- [Safe defaults](../distributed/safe-defaults.md)
- [Safe defaults test](../../tests/test_safe_defaults.py)
- [README](../../README.md), "Privacy and safety"
- [Worker TLS settings](../../llm_tools/bridge_worker.py), `tls_context`
- [Coordinator update check](../../coordinator/src/update_check.rs) and [its default](../../coordinator/src/config.rs)
- [Usage service](../../llm_tools/usage_service.py)
- [DECISIONS](../distributed/DECISIONS.md), D4, D6, D57
