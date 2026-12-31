# 0001. llm-tools is a cross-provider orchestrator for one operator

Date: 2026-12-31

Topic: Direction

Status: Proposed

## Context

The maintainer describes the work as "creating LLM orchestration tools that are highly stable, easy to use, and sophisticated" and names the goal "some of the best cross provider orchestrators ever created" (2026-12-31). The README describes the product as tools that watch provider limits, move work to a provider that has capacity, and keep long runs alive.

The scope below is derived from the project. The maintainer has not approved it. The reason for one operator instead of several users is not documented; D43 states it as a fact.

## Decision

llm-tools runs and supervises the installed provider CLIs (Claude Code, Codex, Copilot, Kilo, OpenCode) for one operator, on machines that this operator controls.

It is not:

- an agent or a model of its own. The provider CLI does the work and keeps its own sign-in and permission settings.
- tied to one provider. A mission can move to another provider when one runs out of capacity.
- a multi-user service. There are no user roles and no single sign-on.

## Consequences

- A feature that works with one provider only states what the other providers do in the same place.
- Sharing one coordinator between several people needs a new record.

Not met yet:

- Native sessions, child agents and structured questions are not available for every provider. `docs/llm-bridge/provider-capabilities.md` lists the differences.

## How it is checked

No test checks the scope. `tests/test_bridge_capabilities.py` checks that the published capability matrix matches the provider registry. The rest depends on review.

## Links

- [README](../../README.md), "The toolbox" and "Privacy and safety"
- [DECISIONS](../distributed/DECISIONS.md), D43 (multi-user access rejected) and D56 ("Bridge has one operator")
- [Provider registry](../../llm_tools/bridge_providers.py)
- [Provider capabilities](../llm-bridge/provider-capabilities.md)
