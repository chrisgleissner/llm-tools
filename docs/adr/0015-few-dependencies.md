# 0015. The Python tools use the standard library and one runtime dependency

Date: 2026-12-31

Topic: Project

Status: Accepted

## Context

D49 gives the reason for the exception: a Markdown renderer of our own would be more code to maintain than the dependency costs. The reason for "standard library first" itself is not documented.

## Decision

- Rich is the only Python runtime dependency. It is imported only where it renders, and every command works without it.
- A small own implementation on the standard library is preferred to a new package. The WebSocket client is an example.
- The web console has one runtime dependency, xterm.js, and loads nothing from other servers.
- Rust dependencies must pass the licence, source and advisory rules in `coordinator/deny.toml`.

A new runtime dependency needs an accepted record.

## Consequences

- The tools install quickly and have few advisories to follow.
- The project maintains some code that a package could provide.

Not met yet:

- One advisory of the Rust `rsa` crate is accepted with a written reason in `coordinator/deny.toml`.

## How it is checked

`tests/test_release_hygiene.py` fails on a second Python dependency and on an import of Rich at module level. `cargo deny` runs in CI. No test limits the dependencies of the web console or their licences.

## Links

- [pyproject.toml](../../pyproject.toml)
- [Dependency tests](../../tests/test_release_hygiene.py)
- [Rust dependency rules](../../coordinator/deny.toml)
- [Web package](../../web/package.json)
- [DECISIONS](../distributed/DECISIONS.md), D4, D49
