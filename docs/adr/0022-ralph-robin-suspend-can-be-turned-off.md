# 0022. The suspend of ralph-robin can be turned off

Date: 2027-01-01

Topic: Safety

Status: Accepted

## Context

`ralph-robin` suspends the machine when every provider in its rotation is rate-limited (0014). On a machine that also does other work, such as a download, a server or a remote session, this interrupts that work. No option or setting turns it off. `LLM_RALPH_MAX_SUSPENDS` only limits how often it happens.

## Decision

`ralph-robin` gets an option and a setting that keep the machine awake while it waits. The suspend stays the default, so that existing unattended runs behave as before (0004). The option applies to one run and wins over the setting.

These names are approved for it. The change that builds them adds the `Covers` lines:

- Planned: `option ralph-robin --no-suspend`
- Planned: `setting ralph.suspend`

## Consequences

- With the suspend turned off, the tool waits awake, as it already does when no wake timer can be set.

Not met yet:

- The option and the setting do not exist. ([#140](https://github.com/chrisgleissner/llm-tools/issues/140))

## How it is checked

Nothing is checked yet. The change that builds it needs a test that all providers are limited, the option is set and no suspend is requested.

## Links

- [ralph-robin](../../llm_tools/ralph_robin.py), `suspend_block_reason`
- [README](../../README.md), "ralph-robin"
- [0014](0014-no-suspend-without-wake.md)
