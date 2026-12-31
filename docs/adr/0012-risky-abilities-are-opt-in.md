# 0012. Risky abilities are off until the operator turns them on

Date: 2026-12-31

Topic: Safety

Status: Proposed

## Context

A person with a coordinator token could otherwise change missions, type into terminals or start commands on every worker. D5 gives the reason for the worker rule: a compromised coordinator cannot change anything on a read-only worker. D47 gives the reason for the verifier rule.

## Decision

- A worker is read-only for remote clients. Control, terminal view, mission creation, power operations and restore have a separate enrolment flag each. The worker itself enforces them.
- A command line is never accepted over the network. A remote client can only name a verifier that the worker's own configuration declares.
- The tools add no provider flag that skips permission prompts or the sandbox.
- Suspending the machine, waking it, committing and pushing are off by default.

## Consequences

- The operator grants an ability on the machine that carries the risk.
- The administrator role of the coordinator does not replace a worker flag.

Not met yet:

- The table in `docs/distributed/safe-defaults.md` does not cover the coordinator defaults.

## How it is checked

`tests/test_safe_defaults.py` reads the defaults from the code. `tests/test_bridge_worker.py` checks the refusals of the worker. A new ability without a test is noticed only by review.

## Links

- [Safe defaults](../distributed/safe-defaults.md)
- [Safe defaults test](../../tests/test_safe_defaults.py)
- [Worker](../../llm_tools/bridge_worker.py)
- [DECISIONS](../distributed/DECISIONS.md), D5, D9, D47, D55
