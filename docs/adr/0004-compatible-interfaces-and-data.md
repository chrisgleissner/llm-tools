# 0004. Published interfaces only grow, and stored data only migrates forward

Date: 2026-12-31

Topic: Direction

Status: Accepted

## Context

Scripts read the JSON output, workers and coordinators of different releases talk to each other, and mission data outlives a program version. The reason for the coordinator API rule is given in D11: a stable gate for later changes. The reason for the stable `llm-usage` JSON keys is not documented.

## Decision

- The top-level keys of `llm-usage --json` stay. A hidden provider keeps its key.
- Within coordinator API v1, paths, operations and fields are added, not removed, and no new field becomes required. A breaking change needs v2.
- Worker and coordinator agree on a protocol version that both support.
- A replaced option or stored word keeps working. Examples: `--window` for `--scope`, and the old mode name that is translated on read.
- A database migrates forward only. The Bridge database is backed up first. A program refuses a database that is newer than itself.

## Consequences

- An old spelling stays in the parser, hidden or marked as deprecated.
- Going back to an older version after a schema change means restoring the backup.

Not met yet:

- No stored baseline protects the fields of the `llm-bridge` JSON output against removal. Command names and options are in the baseline of 0018. ([#145](https://github.com/chrisgleissner/llm-tools/issues/145))
- The protocol error code `too-many-missions` was removed without a new version (D56), before the first release that contains the coordinator.

## How it is checked

`tests/test_openapi_compat.py` compares the API with the v1 baseline. `tests/test_contracts.py` checks the JSON keys. `tests/test_bridge_schema_migrations.py` migrates a database of every past version and checks the backup and the refusal. For everything else it depends on review.

## Links

- [API baseline](../distributed/openapi-v1-baseline.json) and [its test](../../tests/test_openapi_compat.py)
- [Migration tests](../../tests/test_bridge_schema_migrations.py)
- [JSON contract test](../../tests/test_contracts.py)
- [Protocol versions](../../llm_tools/bridge_protocol.py)
- [DECISIONS](../distributed/DECISIONS.md), D11, D53
