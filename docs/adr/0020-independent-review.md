# 0020. A change that touches a record needs an independent review before merge

Date: 2026-12-31

Topic: Direction

Status: Accepted

## Context

The maintainer gave this instruction on 2026-12-31. The Decision section repeats it. The project already asked for a reviewer that is not the implementing model, once per release (D45).

## Decision

- "no merge and no claim of success on a change that touches an ADR without such a review."
- The reviewer "works for me, not for the lead, and did not write the work."
- It checks: "does the code really follow each derived record; is a reason or rule invented; is an important decision missing; are my words weakened; can the tests be bypassed."
- "It writes PASS or BLOCK with commit, evidence and what was not checked. Only I overrule a BLOCK."
- "Nobody loosens a test, threshold or measure to reach a result. Unmeasured results are reported as unmeasured. A good figure that breaks an ADR is a failure."

## Consequences

- The review of a release under D45 does not replace the review of a single change.

Not met yet:

- Nothing in the repository blocks a merge without a review. The pull request template asks for the verdict.
- Earlier threshold increases, such as the addendum to D48, were made without this rule.

## How it is checked

No test checks this. The pull request template has a line for the verdict. It depends on the maintainer and the reviewer.

## Links

- [Pull request template](../../.github/pull_request_template.md)
- [Review findings](../distributed/review-findings.md)
- [DECISIONS](../distributed/DECISIONS.md), D45, D48
