# 0018. A new interface element needs an accepted record

Date: 2026-12-31

Topic: Project

Status: Proposed

## Context

The maintainer asks: "Where a schema, public interface or format exists: a new element fails until an accepted record covers it" (2026-12-31).

The rule is the maintainer's. The list of interfaces, the starting baseline and the moment when the test starts to fail are proposals. Several branches in review add commands and settings. If the test failed now, it would block them before the maintainer has accepted any record.

## Decision

`docs/adr/interface-baseline.txt` lists every element that existed at the start. It covers the commands and options, the configuration keys, the mission template keys, the Bridge database tables and columns, the event kinds, the shared operations with their parameters, the worker protocol messages with their fields, and the coordinator routes.

An element that is not in the baseline is allowed when an accepted record names it, on a line of its own in its Decision section:

    - Covers: `command llm-bridge example`

While this record is Proposed, the test reports new elements as a skipped test and does not fail. Right before the maintainer accepts it, the baseline is written once more from `main`, so that it holds what was merged until then. After acceptance a new element without an accepted record fails the test, and the test helper refuses to write the baseline.

Baseline SHA-256: 5a22cebecbb2c6f2adf183e8d16f924136992e119e89b20a77ee5fff111b7127

## Consequences

- A new command with five options needs a record with six `Covers` lines.
- A record that supersedes another one repeats the `Covers` lines that stay valid.
- A change of the baseline after acceptance also needs a change of the checksum in this accepted record, so a reviewer sees it.

Not met yet:

- The rule is not active before acceptance.
- Not covered: fields of JSON output, fields of API schemas, values of options and settings, environment variables, settings whose allowed keys are declared outside `llm_tools/config.py` (except `bridge.retention`), and the coordinator database.

## How it is checked

`tests/test_adr.py` compares the code with the baseline and the accepted records. It also adds an invented element to the real inventory and checks that the comparison reports it. An agent that edits both the baseline and this record passes the test; that depends on review.

## Links

- [Baseline](interface-baseline.txt)
- [ADR tests](../../tests/test_adr.py)
- [Parity test of commands and routes](../../tests/test_api_cli_parity.py)
- [Bridge parser](../../llm_tools/bridge_cli_parser.py)
