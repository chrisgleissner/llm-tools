# 0003. A provider is added through a capacity adapter and one registry record

Date: 2026-12-31

Topic: Direction

Status: Accepted

## Context

Each provider CLI reports capacity, starts, resumes and exits in its own way. Before the registry, these facts were spread over the scheduler, the session code and the terminal code. The module text of `bridge_providers.py` gives the reason for one place: a change to a record changes every consumer.

## Decision

A provider has two parts:

- an adapter in `llm_tools/providers/` that returns a `ProviderSnapshot` with capacity scopes of the generic kinds in `llm_tools/capacity.py`;
- one `ProviderSpec` record in `llm_tools/bridge_providers.py` with launch arguments, session identity, resume form, exit command, limit notice and prompt channel.

Code that decides about readiness and rotation works with capacity kinds, not with provider names. There is no plug-in interface for third-party code.

## Consequences

- A new provider needs no change to the readiness decision.
- What a provider cannot do is stated in its record and appears in the capability matrix.

Not met yet:

- Most reader code for Codex, Claude Code and Copilot is still in `llm_tools/common.py`; their adapter modules call it.
- These modules still contain rules for single provider names: `bridge_agents.py`, `bridge_budget.py`, `bridge_doctor.py`, `bridge_glyphs.py`, `bridge_launcher.py`, `bridge_limit_watch.py`, `bridge_runtime.py`, `bridge_sessions.py`, `bridge_skill.py`, `bridge_usage.py`, `ralph_robin.py`, `scheduler.py` and `terminal.py`. ([#144](https://github.com/chrisgleissner/llm-tools/issues/144))
- "Adding a provider" in `AGENTS.md` still tells the author to add launch commands in the scheduler, not a registry record. ([#144](https://github.com/chrisgleissner/llm-tools/issues/144))

## How it is checked

`tests/test_bridge_providers.py` changes a registry record and checks that the consumers follow. `tests/test_bridge_capabilities.py` compares the generated capability document with the registry. No test forbids a new comparison with a provider name; that depends on review.

## Links

- [Provider registry](../../llm_tools/bridge_providers.py)
- [Capacity model](../../llm_tools/capacity.py)
- [Adapters](../../llm_tools/providers/__init__.py)
- [Registry tests](../../tests/test_bridge_providers.py)
- [AGENTS.md](../../AGENTS.md), "Adding a provider"
