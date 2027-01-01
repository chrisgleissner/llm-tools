# 0014. The machine is never suspended without a wake timer

Date: 2026-12-31

Topic: Safety

Status: Accepted

## Context

`ralph-robin` and Bridge can suspend the machine until a provider limit resets. A machine that does not wake loses the night's work. `AGENTS.md` describes the failures that led to the rules.

## Decision

- `llm-scheduler` and Bridge suspend the machine only when the operator turned that on or gave the command. Starting `ralph-robin` counts as turning it on: waiting unattended for the next provider limit is what the tool is for, the README describes the suspend, and existing unattended runs depend on it. The operator must be able to turn it off (0022).
- A wake timer is set and checked first. If that fails, the machine stays awake and the tool waits.
- After waking, the time is compared with the target. After an unreliable wake `ralph-robin` stays awake for the rest of the run.
- Each cycle is written to a durable record before the machine suspends.
- Tests never suspend the machine.

## Consequences

- Suspend and wake work on Linux with systemd only. Elsewhere the tools wait awake.
- New code that suspends uses `common.suspend_with_wake`.

Not met yet:

- `ralph-robin` has no option that turns the suspend off (0022). ([#140](https://github.com/chrisgleissner/llm-tools/issues/140))
- `llm-scheduler --suspend-until-ready` has its own path in `scheduler.schedule_resume_and_suspend`. It sets a timer and checks that the timer is active, but it does not use `suspend_with_wake`, writes no cycle record and does not compare the wake time. ([#139](https://github.com/chrisgleissner/llm-tools/issues/139))
- CI cannot test a real suspend. `llm-sleep-soak` does this on real hardware, by hand.

## How it is checked

`tests/test_suspend_reliability.py` covers the shared path with a simulated machine, including a wake timer that fails. `tests/test_safe_defaults.py` checks that a Bridge mission does not suspend without the setting, and that the suspend, wake and watchdog options of the other tools are off by default. It does not cover the suspend that `ralph-robin` does without an option, although the name of the test suggests it ([#147](https://github.com/chrisgleissner/llm-tools/issues/147)).

## Links

- [Shared suspend code](../../llm_tools/common.py), `suspend_with_wake`
- [Scheduler path](../../llm_tools/scheduler.py), `schedule_resume_and_suspend`
- [ralph-robin](../../llm_tools/ralph_robin.py), `suspend_machine_until`
- [README](../../README.md), "ralph-robin"
- [Suspend tests](../../tests/test_suspend_reliability.py)
- [AGENTS.md](../../AGENTS.md), "Suspend/wake reliability"
