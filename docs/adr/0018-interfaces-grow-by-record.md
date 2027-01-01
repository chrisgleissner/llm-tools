# 0018. A new interface element needs an accepted record

Date: 2026-12-31

Topic: Project

Status: Accepted

## Context

The maintainer gave this instruction on 2026-12-31. The Decision section repeats it. How it is carried out was chosen by the author and is described under "How it is checked".

## Decision

"Where a schema, public interface or format exists: a new element fails until an accepted record covers it."

## Consequences

- A new command with five options needs a record that names six elements.
- A change with a new element waits until the maintainer has accepted its record.

Not met yet:

- Not covered: fields of JSON output, fields of API schemas, values of options and settings, environment variables, settings whose allowed keys are declared outside `llm_tools/config.py` (except `bridge.retention`), MCP tools that are not shared operations, such as `wait`, and the coordinator database. ([#145](https://github.com/chrisgleissner/llm-tools/issues/145))

## How it is checked

`docs/adr/interface-baseline.txt` lists the elements that existed at the start: commands and options, configuration keys, mission template keys, tables and columns of the Bridge database, event kinds, shared operations with their parameters, worker protocol messages with their fields, and coordinator routes. `tests/test_adr.py` compares the code with it.

- A new element fails until an accepted record names it in its Decision section, on a line `- Covers:` followed by the element in backticks.
- An element of the baseline that disappears fails until an accepted record names it on a line `- Removes:`.
- Only records with a higher number than this one may have such lines. A record that supersedes another one repeats the lines that stay valid.
- The baseline can be written with the test helper only until it is on `main`. Its checksum is recorded here, so a later change of the baseline also changes this record.

Baseline SHA-256: 3663b174166e3fb72ba65dfac9b869b730116fc1d3c81486dd091b7e5e621c9e

An agent that edits both passes the test. That depends on review.

## Links

- [Baseline](interface-baseline.txt)
- [ADR tests](../../tests/test_adr.py)
- [Parity test of commands and routes](../../tests/test_api_cli_parity.py)
- [Bridge parser](../../llm_tools/bridge_cli_parser.py)
