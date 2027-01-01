"""``llm-bridge wait``: block until missions reach a condition, reading the store only.

A condition is a mission status name or one of two groups: ``needs-you`` (the rule behind the
``Needs you`` row of ``llm-bridge status``, :func:`bridge_format.operator_attention`) and
``finished`` (``bridge_states.FINISHED_MISSION_STATUSES``). The wait re-reads a mission only when
``bridge_redraw.StoreChangeProbe`` reports a commit, and every :data:`REFRESH_SECONDS` for facts
that are not in the database (a native provider's question on its screen, controller liveness).
A mission that has met a condition stays met; it is not read again.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from . import bridge_format
from .bridge_missions import resolve_mission_ref
from .bridge_redraw import StoreChangeProbe, probe_interval
from .bridge_states import FINISHED_MISSION_STATUSES, MISSION_STATES
from .bridge_store import store_path
from .bridge_publish import uncommitted_text
from .bridge_wording import controller_hint, finished_next

NEEDS_YOU = "needs-you"
FINISHED = "finished"
DEFAULT_CONDITIONS: tuple[str, ...] = (NEEDS_YOU, FINISHED)
CONDITIONS: tuple[str, ...] = (NEEDS_YOU, FINISHED, *sorted(status.lower() for status in MISSION_STATES))
REFRESH_SECONDS = 10.0
EXIT_TIMED_OUT = 124
CONFIRM_SECONDS = 1.0  # between the two looks a dead controller takes to be believed


@dataclass(frozen=True)
class Observation:
    mission: str
    name: str
    status: str
    needs_you: bool
    next_step: str | None
    controller_dead: bool = False


@dataclass
class WaitEntry:
    observation: Observation
    matched: str | None = None

    def to_json(self) -> dict[str, Any]:
        seen = self.observation
        return {"mission": seen.mission, "name": seen.name, "status": seen.status, "matched": self.matched, "next_step": seen.next_step}


@dataclass
class WaitResult:
    conditions: tuple[str, ...]
    met: bool
    timed_out: bool
    missions: list[WaitEntry] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"schema_version": 1, "met": self.met, "timed_out": self.timed_out, "conditions": list(self.conditions),
                "missions": [entry.to_json() for entry in self.missions]}


def parse_conditions(text: str | None) -> tuple[str, ...]:
    """The comma-separated ``--for`` value; ``None`` is the default pair."""
    if text is None:
        return DEFAULT_CONDITIONS
    names = tuple(dict.fromkeys(part.strip().lower() for part in text.split(",") if part.strip()))
    unknown = [name for name in names if name not in CONDITIONS]
    if unknown or not names:
        what = f"unknown condition {', '.join(unknown)}" if unknown else "no condition given"
        raise ValueError(f"{what}; use: {', '.join(CONDITIONS)}")
    return names


def observe(mission_id: str) -> Observation:
    from . import bridge

    snapshot = bridge.status_snapshot(mission_id, prompt_chars=200)
    mission = snapshot["mission"]
    status = str(mission["status"])
    attention = bridge_format.operator_attention(snapshot)
    if attention:
        next_step: str | None = str(attention["message"])
    else:
        short = bridge_format.short_id(mission_id)
        next_step = finished_next(status, "cli", short) or controller_hint(status, "cli", short)
        uncommitted = uncommitted_text(mission.get("config"))
        if uncommitted and status in FINISHED_MISSION_STATUSES:
            next_step = f"{uncommitted} · {next_step}"
    dead = attention is not None and attention.get("kind") == "controller"
    return Observation(mission_id, str(mission.get("name") or ""), status, attention is not None, next_step, dead)


def matched_condition(seen: Observation, conditions: Sequence[str]) -> str | None:
    """The first condition of ``conditions`` that ``seen`` meets."""
    for name in conditions:
        if name == NEEDS_YOU:
            met = seen.needs_you
        elif name == FINISHED:
            met = seen.status in FINISHED_MISSION_STATUSES
        else:
            met = seen.status.lower() == name
        if met:
            return name
    return None


def wait_for_missions(
    mission_ids: Sequence[str],
    conditions: Sequence[str],
    *,
    any_: bool = False,
    timeout: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], object] = time.sleep,
    cancelled: Callable[[], bool] = lambda: False,
) -> WaitResult:
    """Wait until every mission (with ``any_``, one of them) met a condition, or ``timeout`` seconds passed."""
    if timeout is not None and not (timeout >= 0 and math.isfinite(timeout)):
        raise ValueError("the timeout must be a number of seconds, 0 or more")
    started = clock()
    probe = StoreChangeProbe(store_path())
    entries: dict[str, WaitEntry] = {}
    seen_version: int | None = None
    read_at = started
    dead_once: set[str] = set()  # the status is read before the lock is probed: a run that just ended looks dead once
    confirmed: set[str] = set()
    late = False  # one more look was already taken after the timeout
    try:
        while True:
            version = probe()
            now = clock()
            if not entries or dead_once or version is None or version != seen_version or now - read_at >= REFRESH_SECONDS:
                seen_version, read_at = version, now
                for mission_id in mission_ids:
                    if mission_id not in entries or entries[mission_id].matched is None:
                        current = observe(mission_id)
                        wanted = conditions
                        if current.controller_dead and mission_id not in dead_once and mission_id not in confirmed:
                            dead_once.add(mission_id)
                            wanted = [name for name in conditions if name != NEEDS_YOU]
                        else:
                            if current.controller_dead:
                                confirmed.add(mission_id)
                            else:
                                confirmed.discard(mission_id)
                            dead_once.discard(mission_id)
                        entries[mission_id] = WaitEntry(current, matched_condition(current, wanted))
                        if entries[mission_id].matched is not None:
                            dead_once.discard(mission_id)  # it is not looked at again
            listed = list(entries.values())
            done = [entry.matched is not None for entry in listed]
            met = any(done) if any_ else all(done)
            expired = timeout is not None and clock() - started >= timeout
            if met or (expired and (late or not dead_once)) or cancelled():
                return WaitResult(tuple(conditions), met, expired and not met, listed)
            pause = CONFIRM_SECONDS if dead_once else probe_interval(clock(), started)
            if timeout is not None and not dead_once:
                pause = min(pause, max(0.01, started + timeout - clock()))
            late = expired
            sleep(pause)
    finally:
        probe.close()


def resolve_missions(refs: Sequence[str]) -> list[str]:
    """Full IDs for IDs, unique prefixes or unique names, each once; without any, the current folder's mission, as in ``status``."""
    from . import bridge

    with bridge.open_store(readonly=True) as store:
        if not refs:
            return [resolve_mission_ref(store, None, read_only=True, notify=lambda text: print(text, file=sys.stderr))]
        return list(dict.fromkeys(resolve_mission_ref(store, ref, read_only=True) for ref in refs))


def format_result(result: WaitResult) -> str:
    lines = []
    for entry in result.missions:
        seen = entry.observation
        parts = [bridge_format.short_id(seen.mission), seen.status, entry.matched or ("timed out" if result.timed_out else "not met")]
        if seen.next_step:
            parts.append(seen.next_step)
        lines.append("  ".join(parts))
    return "\n".join(lines)


def run_wait(args: argparse.Namespace) -> int:
    """The command: 0 when the condition is met, 124 on timeout."""
    conditions = parse_conditions(args.conditions)
    group = getattr(args, "group", None)
    if group and args.mission_refs:
        raise ValueError("name the missions to wait for, or a group with --group GROUP, not both")
    if group:
        from .bridge_groups import member_ids

        args.mission_refs = member_ids(group)
    try:
        result = wait_for_missions(resolve_missions(args.mission_refs), conditions, any_=args.any, timeout=args.timeout)
    except KeyboardInterrupt:
        return 130
    print(json.dumps(result.to_json(), ensure_ascii=False, indent=2, sort_keys=True) if args.json else format_result(result))
    return 0 if result.met else EXIT_TIMED_OUT
