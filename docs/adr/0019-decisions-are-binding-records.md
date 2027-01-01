# 0019. Important decisions are written as records, and every language model follows them

Date: 2026-12-31

Topic: Project

Status: Accepted

## Context

The maintainer gave this instruction on 2026-12-31: "Every important decision of this project is written down as an architecture decision record (ADR), those already applied included. Every language model has to read them and must not work against them." The Decision section repeats that instruction.

## Decision

- "every language model, subagents included, reads all ADRs before it proposes, writes or reviews a change."
- "At a conflict it stops, names the record and asks me. No workaround, and no change of a record to fit the change. Proposed records are treated the same way until I decide."
- "An accepted record is not rewritten; a new one supersedes it. Only I accept, reject or supersede."
- "Numbers are never changed or reused and say nothing about topic or importance."
- "Larger changes start with a spec from a template: need, evidence, what was tried and test scenarios come before the design."

## Consequences

- `README.md` in this folder holds the overview, the questions for each change and the format.
- Reading all records costs tokens in every session. The records are kept short for this reason.

Not met yet:

- The records other than 0018, 0019 and 0020 wait for the maintainer's decision.
- The documentation of Codex gives 32 KiB as the default limit for instruction files, and `AGENTS.md` is longer. How Codex cuts a longer file was not tested here. The section about the records is near the top for this reason.

## How it is checked

`tests/test_adr.py` checks numbering, format, overview and the references in the agent files. The following passes the tests and depends on review:

- a model that did not read the records;
- an agent that accepts a record, or sets an accepted record back to Proposed;
- an accepted record that was rewritten;
- the last record deleted together with its row in the overview;
- the interface baseline and its checksum in 0018 edited together;
- a check in `tests/test_adr.py` or `tests/adr_records.py` that was weakened.

## Links

- [AGENTS.md](../../AGENTS.md)
- [Overview and rules](README.md)
- [Record template](_TEMPLATE.md) and [spec template](_SPEC_TEMPLATE.md)
- [ADR tests](../../tests/test_adr.py)
