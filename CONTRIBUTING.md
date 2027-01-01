# Contributing

Small, focused pull requests are welcome. Report a vulnerability as described in
[SECURITY.md](./SECURITY.md), not in a public issue. Participants follow the
[code of conduct](./CODE_OF_CONDUCT.md).

## Set up

You need Python 3.11 or newer, `git` and `tmux`.

```bash
git clone https://github.com/chrisgleissner/llm-tools.git && cd llm-tools
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e . pytest pytest-xdist coverage mypy
```

The Rust coordinator is in `coordinator/` and the web console in `web/`.

## Fast tests

These run in this process only: no tmux, terminals or child programs.

```bash
python -m pytest -q -m "not tmux and not pty and not subprocess and not slow and not fuzz"
```

## Full tests

```bash
python -m pytest -q -n 6
COVERAGE_PROCESS_START=$PWD/pyproject.toml python -m coverage run -m pytest -n 6
python -m coverage combine && python -m coverage report --fail-under=85
python -m mypy
```

Tests use fixtures and fake provider commands. They need no provider account, credentials or
network access.

## Rules for changes

- The [decision records](docs/adr/README.md) apply to every change. Answer the questions in
  ["Check a change"](docs/adr/README.md#check-a-change) first. If a change conflicts with a record, ask in an
  issue before you write it.
- Start a larger change with the [spec template](docs/adr/_SPEC_TEMPLATE.md).
- Add or update a test for changed behaviour. Total coverage stays at 85% or above, and 90% for
  the Bridge modules.
- Rich is the only runtime dependency. Prefer the standard library.
- Missing data shows as `unknown` or `unavailable`, never as a failure of the whole command.
- Never log or commit secrets, prompts, private addresses or home paths.
- A visible change to the console updates the golden screens in the same commit.
- Update the user documentation for user-visible changes, and add a line under `[Unreleased]` in
  [CHANGELOG.md](./CHANGELOG.md).

[AGENTS.md](./AGENTS.md) has the details: invariants, the implementation map, how to add a
provider and every environment variable. Coding agents read it too.

## Design records

- [Decision records](./docs/adr/README.md)
- [Distributed Bridge decisions](./docs/distributed/DECISIONS.md)
- [Specification status register](./docs/distributed/SPEC_STATUS.md) and the
  [specifications](./docs/distributed/spec/)
- [Bridge architecture](./docs/llm-bridge/architecture.md)
- [Release checklist](./docs/llm-bridge/release-checklist.md)
- [Archive](./docs/archive/README.md) of past plans and work logs
