# 0014. The machine is never suspended without a wake timer

Date: 2026-12-31

Topic: Safety

Status: Proposed

## Context

`ralph-robin` and Bridge can suspend the machine until a provider limit resets. A machine that does not wake loses the night's work. `AGENTS.md` describes the failures that led to the rules.

## Decision

- `llm-scheduler` and Bridge suspend the machine only when the operator turned that on or gave the command. `ralph-robin` is an exception: when every provider in its rotation is rate-limited, it suspends the machine without an option. The README describes this.
- A wake timer is set and checked first. If that fails, the machine stays awake and the tool waits.
- After waking, the time is compared with the target. After an unreliable wake `ralph-robin` stays awake for the rest of the run.
- Each cycle is written to a durable record before the machine suspends.
- Tests never suspend the machine.

## Consequences

- Suspend and wake work on Linux with systemd only. Elsewhere the tools wait awake.
- New code that suspends uses `common.suspend_with_wake`.

Not met yet:

- It is not decided whether starting `ralph-robin` counts as asking for the suspend. It has no option that turns the suspend off.
- `llm-scheduler --suspend-until-ready` has its own path in `scheduler.schedule_resume_and_suspend`. It sets a timer and checks that the timer is active, but it does not use `suspend_with_wake`, writes no cycle record and does not compare the wake time.
- CI cannot test a real suspend. `llm-sleep-soak` does this on real hardware, by hand.

## How it is checked

`tests/test_suspend_reliability.py` covers the shared path with a simulated machine, including a wake timer that fails. `tests/test_safe_defaults.py` checks that a Bridge mission does not suspend without the setting, and that the suspend, wake and watchdog options of the other tools are off by default. It does not cover the suspend that `ralph-robin` does without an option, although the name of the test suggests it.

## Links

- [Shared suspend code](../../llm_tools/common.py), `suspend_with_wake`
- [Scheduler path](../../llm_tools/scheduler.py), `schedule_resume_and_suspend`
- [ralph-robin](../../llm_tools/ralph_robin.py), `suspend_machine_until`
- [README](../../README.md), "ralph-robin"
- [Suspend tests](../../tests/test_suspend_reliability.py)
- [AGENTS.md](../../AGENTS.md), "Suspend/wake reliability"
