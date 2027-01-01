# 0023. The notes about the state of the project in an accepted record are kept current

Date: 2027-01-01

Topic: Project

Status: Accepted

## Context

An accepted record is not rewritten (0019). A record also lists the places that do not follow it yet, names tests and links files. These statements become false when a gap is closed or a file is moved. A new record for each of them would bury the decisions, and leaving them would mislead every reader.

## Decision

In an accepted record a change may do only this:

- add a gap under "Not met yet:", or remove one that is closed, with evidence in the change;
- under "How it is checked", name a test or check that was added, renamed or removed, with what it covers;
- correct a link after a move;
- set the status to `Superseded by NNNN` when the maintainer has accepted the new record;
- add the `Covers` line of an element that the record already names on a `Planned` line, in the change that builds the element.

Everything else stays, in particular the Context and Decision sections, the rules of 0018 about the interface check, and the checksum of its baseline. A decision does not belong under "Not met yet:". A listed gap permits no new violation of the record.

This adds to 0019 and does not replace it.

## Consequences

- A planned name is approved, but the interface check counts only `Covers` lines and expects their elements in the code.
- Such a change touches a record and needs the review of 0020.

Not met yet:

- None found.

## How it is checked

No test compares a record with its earlier text. This depends on the review.

## Links

- [Overview and rules](README.md)
- [0018](0018-interfaces-grow-by-record.md), [0019](0019-decisions-are-binding-records.md) and [0020](0020-independent-review.md)
- [Checks of the records](../../tests/adr_records.py)
