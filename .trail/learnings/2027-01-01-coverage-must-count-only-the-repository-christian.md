---
title: "Coverage must count only the repository's own files, because tests run copies of the package"
author: Christian
date: 2027-01-01
branch: release/1.5.0
id: l-23a30294
scope: repo
status: active
src: agent
touches:
  - pyproject.toml
  - tests/conftest.py
---

## Decided
The coverage report includes only the package folder of the repository. The limits stay as they are.

In the code: `include = ["llm_tools/*"]` under `[tool.coverage.report]` in `pyproject.toml`.

## Tried and ruled out
Reading a sudden drop to 46 % as missing tests: every test passed and the real figure was 92 %. Child processes write their coverage data to the repository root since `COVERAGE_FILE` is set in `tests/conftest.py`, so the data of package copies in temporary folders (the built-wheel test has a full one) is combined as well and doubles the number of statements.

## Watch out
If the total falls by about half, look for temporary paths in the report before adding tests.
