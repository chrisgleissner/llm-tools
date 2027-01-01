# 0006. Each rule has one owner, and transports add no rules

Date: 2026-12-31

Topic: Architecture

Status: Proposed

## Context

Bridge was built on top of `ralph-robin`, `llm-scheduler` and `llm-usage`. The coordinator is written in Rust and could have repeated their rules. D1 names the owners. D2 describes one command layer for local and remote use.

## Decision

- Provider selection, rotation and retries belong to `ralph_robin` and `scheduler`.
- Capacity decisions belong to `capacity`, `routes` and the provider readers.
- Mission and task transitions belong to `bridge_store`.
- An operation that is offered both locally and remotely is declared once, in `llm_tools/bridge_commands.py`.

Bridge calls these modules. The coordinator, the worker service and the web console transport and show results. They contain no second copy of a rule.

## Consequences

- A change of a rule is made in one Python module and applies to the CLI, the console, the worker and the web console.
- The coordinator may use a result that a worker calculated, such as "ready" in a usage snapshot when it places a mission. It does not calculate readiness itself.

Not met yet:

- Many Bridge modules read the database with their own SQL. Only transitions have one owner, not queries.

## How it is checked

`tests/test_bridge_commands.py` checks the operation registry. `tests/test_api_cli_parity.py` checks that every command and route has a parity entry. No test detects a copied rule; that depends on review.

## Links

- [DECISIONS](../distributed/DECISIONS.md), D1, D2, D55
- [Architecture](../llm-bridge/architecture.md), "Reuse and ownership"
- [Command layer](../../llm_tools/bridge_commands.py)
- [Coordinator HTTP code](../../coordinator/src/http.rs), `judge_usage`
