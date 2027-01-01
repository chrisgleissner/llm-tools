---
title: The page must ignore a lost session while it is ending that session itself
author: Christian
date: 2027-01-01
branch: release/1.5.0
id: l-b63ccae0
scope: repo
status: active
src: agent
touches:
  - ".github/workflows/test.yml"
  - web/e2e/auth-ux.spec.ts
  - web/src/api.ts
---

## Decided
While a password change or sign-out request is running, the web console ignores every sign that the session is gone. The request's own message is shown, not "Your session expired".

In the code: `endSession` in `web/src/api.ts`; two tests in `web/e2e/auth-ux.spec.ts` hold the answer back until the page has noticed the closed stream.

## Tried and ruled out
Calling the failed browser test flaky: the coordinator closes the live stream before it answers, so a slow machine really shows the wrong message.

## Watch out
Any new request that ends the current session needs the same wrapper.
