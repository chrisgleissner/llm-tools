# 0002. Quality limits are numbers that a test or a soak run measures

Date: 2026-12-31

Topic: Direction

Status: Accepted

## Context

The maintainer asks for tools that are "highly stable, easy to use, and sophisticated" and says that "quality expectations remain high" (2026-12-31). No numbers were given. The numbers below are the ones the project already enforces, and they are proposals.

The reasons for 85% and 90% coverage and for 3000 lines are not documented. The memory limits come from measurements in `docs/distributed/soak-and-chaos.md`.

## Decision

A quality limit is a number with an automatic check. The limits are:

| Subject | Limit |
| --- | --- |
| Coverage of `llm_tools` | at least 85% |
| Coverage of `llm_tools/bridge*.py` and `llm_tools/terminal.py` | at least 90% |
| Size of one `llm_tools/bridge*.py` file | at most 3000 lines |
| Resident memory of the coordinator | at most 96 MiB |
| Resident memory of one worker or one mission controller | at most 56 MiB |
| Coordinator API, 99th percentile | 250 ms for reads, 500 ms for submitting a command |
| Web console, first load | the `initial` caps of `web/budget.json` |
| Web console, accessibility | no axe violation on the checked screens |

A limit is changed by a decision of the maintainer, not to make a change pass.

## Consequences

- A change that exceeds a limit is reduced or split.
- A value that was not measured is reported as not measured.

Not met yet:

- Web limits were raised after code had exceeded them: the addendum to D48 raised the route JavaScript cap from 94000 to 99000 bytes because `main` was already over it. On 2027-01-01 the maintainer approved a raise from 114900 to 123200 bytes, and from 47000 to 49700 compressed, for the diagnostics view, the alerts and the command palette, and then to 132200 and 52800 bytes for the sign-in pages (D58).
- "Easy to use" has no limit beyond accessibility and page load.
- The console input latency target of 250 ms is not a gate. The CI limit is 750 ms. ([#149](https://github.com/chrisgleissner/llm-tools/issues/149))

## How it is checked

The coverage limits, module size, web budget and axe checks run in `.github/workflows/test.yml`. Memory and latency limits are checked by the soak: 5 minutes on a pull request, longer at night. No test notices that somebody raised a limit; that depends on review.

## Links

- [CI workflow](../../.github/workflows/test.yml)
- [Module size test](../../tests/test_module_size.py)
- [Web budget](../../web/budget.json) and [accessibility test](../../web/e2e/screenshots.spec.ts)
- [Soak bounds](../../scripts/dist_harness.py), `DEFAULT_CEILINGS` and `DEFAULT_LATENCY_BUDGET_MS`
- [Soak and chaos](../distributed/soak-and-chaos.md)
- [DECISIONS](../distributed/DECISIONS.md), D17, D18, D48, D51
