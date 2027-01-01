# 0013. A value that is not known is shown as unknown

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

The operator plans paid work with these figures. Provider CLIs change their output, and reads fail. For money, `AGENTS.md` gives the reason "Conservative beats fabricated"; no general reason is documented.

## Decision

- A missing or failed reading is shown as `unavailable`, `unknown` or an empty cell that means "not applicable". It is never replaced by an estimate that looks measured.
- An old snapshot is refreshed or marked. It is not shown as current.
- One provider that fails does not block the others.
- An untested provider ability is listed as unverified, not as supported.

## Consequences

- A table can contain gaps.
- When capacity cannot be determined, the scheduler waits for a limited time and then starts. It does not wait forever and does not claim that capacity exists.
- When the operator starts a mission, Bridge launches an installed provider that is not known to be signed out at once, although its usage could not be read. It records this as an event that says the usage is unknown.

Not met yet:

- When the Copilot plan is unknown, the billing fallback assumes the Pro allowance of 300 requests and shows the resulting percentage with the source `github billing`. The output does not say that the allowance was assumed (`_copilot_monthly_allowance_for_plan` in `llm_tools/common.py`). ([#141](https://github.com/chrisgleissner/llm-tools/issues/141))

## How it is checked

`tests/test_contracts.py`, `tests/test_provider_parsers.py` and `tests/test_minimax.py` feed missing and broken provider data. `tests/test_bridge_capabilities.py` checks the unverified state. A new invented value depends on review.

## Links

- [AGENTS.md](../../AGENTS.md), "Hard invariants" and "Scheduler invariants"
- [Capacity model](../../llm_tools/capacity.py)
- [Copilot billing fallback](../../llm_tools/common.py)
- [Start with unknown usage](../../llm_tools/bridge_limit_watch.py), `_starts_with_unknown_usage`
- [Usage documentation](../llm-usage.md)
- [Capability matrix code](../../llm_tools/bridge_capabilities.py)
- [Provider parser tests](../../tests/test_provider_parsers.py)
