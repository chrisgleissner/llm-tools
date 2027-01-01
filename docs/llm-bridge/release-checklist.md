# Release checklist

Back to [CONTRIBUTING](../../CONTRIBUTING.md). For the maintainer. A release tag is the plain
version number, for example `1.4.0`.

## Places that name the version

| File | Change |
| --- | --- |
| `pyproject.toml` | `version`. The release workflow refuses a tag that differs. |
| `CHANGELOG.md` | Rename `[Unreleased]` to `[x.y.z] - date`, add the upgrade command, and add a new empty `[Unreleased]` section above it. |
| `docs/site/index.html` | The four pinned install commands: `cmd-hero-pipx`, `cmd-hero-src`, `cmd-main-pipx`, `cmd-main-src` (`@x.y.z` and `--branch x.y.z`). Search the file for the old version. |
| `tests/test_release_hygiene.py` | Add the new version to the set of changelog headings that must exist. |

The README install command is not pinned and needs no change. Until the site is repinned, it
installs the previous release, which lacks what `[Unreleased]` lists.

## Before the tag

```bash
SPEC_RELEASE_CHECK=1 python -m pytest -q tests/test_release_hygiene.py tests/test_distributed_spec_status.py
python docs/site/check_site.py
```

The first command also compares the counts in
`docs/distributed/FINAL_REPORT.md` with the specification register.

## The release

Draft the release notes on GitHub and push the tag. `.github/workflows/release.yml` checks the
version and attaches the wheel, the source archive and their checksums;
`container-release.yml` builds the coordinator image. Afterwards check that the
[project site](https://chrisgleissner.github.io/llm-tools/) shows the new version.
