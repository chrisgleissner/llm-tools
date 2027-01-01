# Open work before the next release

The register [SPEC_STATUS.md](SPEC_STATUS.md) is the source of truth for every requirement. This page only lists what is still open and where it is tracked. `python scripts/spec_open.py --release 1.5.0` prints the open rows.

## Coordinator sign-in and API

- Second factor (TOTP) with recovery codes, listing and revoking sessions, and renewed sign-in before sensitive actions (`SEC2-006` to `SEC2-011`, `SEC2-013`, `SEC2-019`). Source: pull request #64.
- Renaming and removing passkeys, and resetting them from the command line (`PK-006` to `PK-009`). Source: pull request #64.
- A limit on changes across all addresses and tokens, and server errors that carry only a correlation ID (`SEC2-010`, `SEC2-012`). Source: pull request #64.

## Needs a person or a physical device

- A 24-hour memory run on a Raspberry Pi Zero 2 W (`FIND-009`) and a 24-hour soak (`PRD-007`).
- A screen-reader run with Orca (`PRD-019`, `PRD-020`, `PRD-021`, `PRD-032`).
- A password reset over SSH on a real host (`PRD-036`).

## At the release

The steps are in the [release checklist](../llm-bridge/release-checklist.md).
