# 0008. A task completes only on evidence, never because a provider exited

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

A provider can exit with status 0 without having done the work. `docs/distributed/safe-defaults.md` gives the reason for the verifier guard: an agent must not edit the check that grades its own work.

## Decision

A task becomes `COMPLETED` only when the operator approves it or when a verifier that the operator configured passes. Exit status 0 only starts the verification. Without a verifier the task waits for approval.

If a file of the verifier changed after the mission was created, a pass does not complete the task. The operator has to approve it.

## Consequences

- Unattended completion needs a configured verifier.
- An amended task loses its earlier evidence.
- `llm-bridge mcp --allow-approval` lets an MCP client approve tasks. It is off by default and separate from `--allow-control`. An operator who turns it on hands the approval to that client.

Not met yet:

- The guard knows only files inside the mission folder that Bridge finds in the verifier command or that the operator names with `--verifier-file`. A change in another file that the verifier uses is not noticed. ([#146](https://github.com/chrisgleissner/llm-tools/issues/146))

## How it is checked

`tests/test_bridge_verifier_guard.py` lets a provider edit the verifier. `tests/test_bridge_store.py` and `tests/test_bridge_verifier.py` cover the transitions. `BridgeStore` refuses a completion without evidence or approval.

## Links

- [Architecture](../llm-bridge/architecture.md), "Verification, steering and sessions"
- [Verifier guard](../../llm_tools/bridge_verifier_guard.py) and [its test](../../tests/test_bridge_verifier_guard.py)
- [MCP server](../../llm_tools/bridge_mcp.py), `APPROVAL_OPERATIONS`
- [Safe defaults](../distributed/safe-defaults.md), "Changed verifier files"
- [README](../../README.md), "Privacy and safety"
