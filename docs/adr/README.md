# Architecture decision records

These records hold the decisions that apply to the whole project. Read all of them before you propose, write or review a change. A Proposed record binds like an accepted one until the maintainer decides.

## Overview

### Direction

| No. | Decision | Date | Status |
| --- | --- | --- | --- |
| [0001](0001-cross-provider-orchestrator.md) | llm-tools is a cross-provider orchestrator for one operator | 2026-12-31 | Accepted |
| [0002](0002-measured-quality-limits.md) | Quality limits are numbers that a test or a soak run measures | 2026-12-31 | Accepted |
| [0003](0003-providers-through-adapter-and-registry.md) | A provider is added through a capacity adapter and one registry record | 2026-12-31 | Accepted |
| [0004](0004-compatible-interfaces-and-data.md) | Published interfaces only grow, and stored data only migrates forward | 2026-12-31 | Accepted |
| [0020](0020-independent-review.md) | A change that touches a record needs an independent review before merge | 2026-12-31 | Accepted |

### Architecture

| No. | Decision | Date | Status |
| --- | --- | --- | --- |
| [0005](0005-standalone-without-coordinator.md) | Every tool works without a coordinator | 2026-12-31 | Accepted |
| [0006](0006-one-owner-per-rule.md) | Each rule has one owner, and transports add no rules | 2026-12-31 | Accepted |
| [0007](0007-sqlite-is-the-source-of-truth.md) | Mission state is durable in SQLite, and every view is a projection | 2026-12-31 | Accepted |

### Safety

| No. | Decision | Date | Status |
| --- | --- | --- | --- |
| [0008](0008-completion-needs-evidence.md) | A task completes only on evidence, never because a provider exited | 2026-12-31 | Accepted |
| [0009](0009-uncertain-work-is-not-replayed.md) | Work that ended without a recorded exit is marked uncertain and is not repeated silently | 2026-12-31 | Accepted |
| [0010](0010-touch-only-own-processes.md) | Bridge signals and removes only what it can prove it owns | 2026-12-31 | Accepted |
| [0011](0011-data-stays-with-the-operator.md) | The local tools open no network port, send no telemetry and keep files private | 2026-12-31 | Accepted |
| [0012](0012-risky-abilities-are-opt-in.md) | Risky abilities are off until the operator turns them on | 2026-12-31 | Accepted |
| [0013](0013-unknown-stays-unknown.md) | A value that is not known is shown as unknown | 2026-12-31 | Accepted |
| [0014](0014-no-suspend-without-wake.md) | The machine is never suspended without a wake timer | 2026-12-31 | Accepted |
| [0021](0021-provider-questions-are-shown-everywhere.md) | A provider's question is shown everywhere, and Bridge does not answer it by typing | 2027-01-01 | Accepted |
| [0022](0022-ralph-robin-suspend-can-be-turned-off.md) | The suspend of ralph-robin can be turned off | 2027-01-01 | Accepted |

### Project

| No. | Decision | Date | Status |
| --- | --- | --- | --- |
| [0015](0015-few-dependencies.md) | The Python tools use the standard library and one runtime dependency | 2026-12-31 | Accepted |
| [0016](0016-supported-platforms.md) | Missions run on Linux; other platforms get the parts that work there | 2026-12-31 | Accepted |
| [0017](0017-tests-use-no-live-provider.md) | Tests use no live provider, no credentials and no real operator state | 2026-12-31 | Accepted |
| [0018](0018-interfaces-grow-by-record.md) | A new interface element needs an accepted record | 2026-12-31 | Accepted |
| [0019](0019-decisions-are-binding-records.md) | Important decisions are written as records, and every language model follows them | 2026-12-31 | Accepted |

## Check a change

Answer these questions for every change. If an answer shows a conflict with a record, or a decision that no record covers, the maintainer decides before the change continues.

1. Which records does the change touch?
2. Does it conflict with an accepted or a proposed record? Then stop, name the record and ask.
3. Does it add or change a command, option, setting, table, event kind, message, route or file format? Then it needs a record (0018).
4. Does it remove or rename something that a script, an older version or stored data uses (0004)?
5. Does it add a runtime dependency, a network connection, a listener or a new place for data (0011, 0015)?
6. Does it let the tools do something risky without being asked, or treat an unknown state as success (0008 to 0014)?
7. Does it loosen a test, a threshold or a measure (0002, 0020)?
8. Which results were measured, and which were not?
9. If it touches a record: who reviewed it independently, at which commit, with which verdict (0020)?

## Write a record

Copy [_TEMPLATE.md](_TEMPLATE.md) to `NNNN-short-name.md`.

- **When:** a newcomer would break the decision without knowing it, and that would harm the project. Trivia and coding style need no record.
- **Number:** the next free one, whatever the topic. Numbers have no gaps and are never changed or reused.
- **Format:** the header lines and sections of the template, in that order. The title is the decision as a short sentence.
- **Topic:** one of Direction (what the product is, its limits, extension, compatibility, review), Architecture (how the parts are divided), Safety (what protects the operator's work, data and machine), Project (dependencies, platforms, tests, interfaces and records).
- **Status:** Proposed, Accepted, Rejected, or Superseded by NNNN. New records are Proposed. Only the maintainer accepts, rejects or supersedes.
- **Evidence:** link at least two places in the project. If the reason is not known, write "The reason is not documented."
- **Known gaps:** list them under "Not met yet:".
- **Overview:** add the record to the table of its topic.

An accepted record is not rewritten. To change a decision, write a new record that names the old one. When the maintainer accepts it, the old record gets the status `Superseded by NNNN`. These parts of an accepted record are kept up to date, because they describe the state of the project and not the decision:

- the list under "Not met yet:" and the section "How it is checked";
- links to files that were moved;
- a `Covers` line in place of a `Planned` line, in the change that builds the named element. A planned name is approved, but the interface check counts only `Covers` lines and expects their elements in the code.

If two branches took the same number, the one that merges later takes the next free number. The number was not on `main` yet, so nothing that was published changes.

A larger change starts with a spec. Copy [_SPEC_TEMPLATE.md](_SPEC_TEMPLATE.md).

## Relation to the decision log of the distributed Bridge

[DECISIONS.md](../distributed/DECISIONS.md) is the log of one programme. Its entries (D1, D2, ...) also hold release scope, budgets, waivers and defects, and `SPEC_STATUS.md` cites them. It stays, and its numbers stay.

The two exist side by side, for these reasons:

- A record is one decision in a fixed format with a status. `DECISIONS.md` is one file without a status for each entry.
- Most of its entries concern one programme and would not pass the question whether a newcomer would harm the project without them.
- Moving or renumbering the entries would break the citations and their tests.

The rules between them:

- A decision for the whole project becomes a record here and links to its D entry. A decision that only concerns the distributed programme becomes a D entry.
- If a D entry and an accepted record disagree, the record applies, and the conflict is reported to the maintainer.
- If a D entry and a Proposed record disagree, neither wins. The work on that point stops and the maintainer decides.
- D45 asks for one independent review of each release. Record 0020 asks for a review of each change that touches a record. Both apply, and neither replaces the other.

## Open decisions of the maintainer

None.
