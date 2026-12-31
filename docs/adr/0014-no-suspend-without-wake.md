# 0014. The machine is suspended only on request and only with a wake timer set

Date: 2026-12-31

Topic: Safety

Status: Proposed

## Context

`ralph-robin` and Bridge can suspend the machine until a provider limit resets. A machine that does not wake loses the night's work. `AGENTS.md` describes the failures that led to the rules.

## Decision

- No tool suspends the machine unless the operator asked for it.
- A wake timer is set and checked first. If that fails, the machine stays awake and the tool waits.
- After waking, the time is compared with the target. After an unreliable wake `ralph-robin` stays awake for the rest of the run.
- Each cycle is written to a durable record before the machine suspends.
- Tests never suspend the machine.

## Consequences

- Suspend and wake work on Linux with systemd only. Elsewhere the tools wait awake.
- New code that suspends uses `common.suspend_with_wake`.

Not met yet:

- `llm-scheduler --suspend-until-ready` has its own path in `scheduler.schedule_resume_and_suspend`. It sets a timer and checks that the timer is active, but it does not use `suspend_with_wake`, writes no cycle record and does not compare the wake time.
- CI cannot test a real suspend. `llm-sleep-soak` does this on real hardware, by hand.

## How it is checked

`tests/test_suspend_reliability.py` covers the shared path with a simulated machine, including a wake timer that fails. `tests/test_safe_defaults.py` checks that suspend is off by default.

## Links

- [Shared suspend code](../../llm_tools/common.py), `suspend_with_wake`
- [Scheduler path](../../llm_tools/scheduler.py), `schedule_resume_and_suspend`
- [Suspend tests](../../tests/test_suspend_reliability.py)
- [AGENTS.md](../../AGENTS.md), "Suspend/wake reliability"
