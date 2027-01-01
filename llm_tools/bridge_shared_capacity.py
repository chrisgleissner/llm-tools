"""What a controller does with regard to the other missions of this machine: group places, low providers, suspend.

``CapacityHooks`` is the part of ``bridge_runtime.BridgeMissionHooks`` that Ralph calls for it. There is no
process that decides: a place and the use of a low provider are checked inside the write transaction of
``BridgeStore.begin_operation``, and ``ralph_robin`` still chooses the provider. A mission without a group keeps
its selection; its runs count for the members of a group all the same.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable

from . import bridge_group_store, common

if TYPE_CHECKING:
    from .bridge_refresh import ProgressCounter
    from .bridge_store import BridgeStore

LOW_PERCENT = 20.0  # with less left in any window, one run at a time uses the provider; a judgement, not a measurement
PROVIDER_BUSY = "provider-busy"


def is_low(decision: dict[str, Any]) -> bool:
    """Whether less than ``LOW_PERCENT`` is left in any window that has not ended."""
    now = common.now_epoch()
    for window in decision.get("windows") or []:
        left, reset = common.num(window.get("remaining")), window.get("reset_epoch")
        if left is not None and left < LOW_PERCENT and not (isinstance(reset, int) and reset <= now):
            return True
    return False


def _station(decision: dict[str, Any]) -> str:
    return str(decision.get("route") or decision.get("provider") or "")


def rivals(selection: dict[str, Any], decision: dict[str, Any]) -> frozenset[str]:
    """The stations whose runs use the same capacity as ``decision``: its provider and every route of the rotation on it."""
    def capacity(item: dict[str, Any]) -> str:
        return str(item.get("capacity_provider") or item.get("provider") or "")

    shared = {_station(item) for item in selection.get("decisions") or [] if capacity(item) == capacity(decision)}
    return frozenset({_station(decision), capacity(decision), *shared} - {""})


class CapacityHooks:
    """Mixin of ``BridgeMissionHooks``."""

    mission_id: str
    progress: ProgressCounter
    _suspend_block_reason: str
    _pending_wake_cycle_id: str | None
    _wait_baseline: tuple[Any, ...] | None
    _should_interrupt_wait: Callable[[int], bool]
    on_wait: Callable[[dict[str, Any], int | None], None]
    wait_interrupted: Callable[[], bool]
    hard_fail_limit = 0  # see failure_limits

    if TYPE_CHECKING:
        @property
        def store(self) -> BridgeStore: ...

    def low_rivals(self, selection: dict[str, Any]) -> frozenset[str]:
        """The stations that must be idle before a group member may launch the selected provider; empty when it is not low."""
        decision = selection.get("decision") or {}
        if selection.get("rotation_reason") == "operator-handoff" or not is_low(decision) or not bridge_group_store.is_member(self.store.db, self.mission_id):
            return frozenset()
        return rivals(selection, decision)

    def busy_providers(self, selection: dict[str, Any]) -> set[str]:
        """The low providers that another mission uses now, when the selected one is among them; Ralph then selects without them."""
        if (selection.get("decision") or {}).get("usable") is not True or not self.low_rivals(selection):
            return set()
        gone, _absent = bridge_group_store.stale(self.store, self.mission_id)
        used = bridge_group_store.used_stations(self.store.db, self.mission_id, gone)
        busy = {_station(item) for item in selection.get("decisions") or [] if item.get("usable") is True and is_low(item) and used & rivals(selection, item)}
        return busy if _station(selection["decision"]) in busy else set()

    def wait_for_busy_provider(self, selection: dict[str, Any], busy: set[str], until: int) -> None:
        """Nothing else is usable: wait awake, with the task READY, until the provider is free; at most until ``until``."""
        decisions = [{"provider": item.get("provider"), "route": item.get("route"), "usable": False, "reason": PROVIDER_BUSY} if _station(item) in busy else item
                     for item in selection.get("decisions") or []]
        self.on_wait({**selection, "all_rate_limited": False, "decision": {"usable": False, "reason": PROVIDER_BUSY}, "decisions": decisions}, None)
        try:
            while common.now_epoch() < until and not self.wait_interrupted() and self.busy_providers(selection):
                self.progress.tick()
                time.sleep(1.0)
        finally:
            self._wait_baseline = None

    def _await_group_place(self, task_id: int) -> None:
        """Wait, with the task READY and no operation open, until the mission's group has a place."""
        while not self._should_interrupt_wait(task_id):
            self.progress.tick()
            if bridge_group_store.place_free(self.store.db, self.mission_id, *bridge_group_store.stale(self.store, self.mission_id)):
                return
            time.sleep(1.0)
        self.store.give_up_group_turn(self.mission_id)

    def suspend_allowed(self) -> bool:
        """Suspend only when this mission opted in and every other mission of the machine only waits."""
        mission = self.store.get_mission(self.mission_id)
        if mission["status"] != "RUNNING" or not mission["config"].get("suspend_when_rate_limited"):
            self._suspend_block_reason = "mission-not-running-or-suspend-disabled"
            return False
        from .bridge_power import suspend_block_reason

        self._suspend_block_reason = suspend_block_reason(self.store, mission_id=self.mission_id)
        return not self._suspend_block_reason

    def on_suspend_event(self, kind: str, data: dict[str, Any]) -> None:
        """Correlate Ralph's real suspend ledger cycle with this mission."""
        if kind not in {
            "suspend-decision", "suspend-intent", "suspend-outcome", "suspend-work-resumed",
        }:
            return
        self.store.record_runtime_event(self.mission_id, kind, data)
        if kind == "suspend-intent":
            self._pending_wake_cycle_id = None
        elif kind == "suspend-outcome":
            cycle_id = data.get("cycle_id")
            self._pending_wake_cycle_id = (
                str(cycle_id)
                if isinstance(cycle_id, str)
                and data.get("actual_sleep") is True
                and data.get("suspended") is True
                and data.get("simulated") is False
                else None
            )
        if kind == "suspend-outcome":
            from .bridge_power import reconcile_shared_wake

            try:
                reconcile_shared_wake()
            except common.WakePlannerBusy:
                pass  # its holder restores the plan at the end of its own cycle

    def prepare_suspend(self, target_epoch: int) -> tuple[int, common.WakeArm] | None:
        """Join the shared Bridge wake plan, with every other waiting mission, before Ralph enters its suspend cycle."""
        from .bridge_power import other_waits, shared_wake_target, update_wake_request

        try:
            for mission_id, other_target in other_waits(self.store, self.mission_id).items():
                update_wake_request(mission_id, other_target)
            arm = update_wake_request(self.mission_id, target_epoch)
            planned = shared_wake_target()
        except common.WakePlannerBusy:
            return None  # another controller is in its suspend cycle
        if not arm.armed or planned is None or arm.target_epoch != planned:
            return None
        return planned, arm


def failure_limits(store: BridgeStore, mission_id: str, entries: int) -> tuple[int, int]:
    """``(provider failures a task may have, failures in a row that end the run, 0 for Ralph's default)`` for a rotation of ``entries``.

    A launch of a single mission holds the scheduler's own retries; a group member has none, so that each attempt is
    checked. Its failures therefore count as attempts: as many per entry as the failure backoff needs to cover the
    time of those retries (5 for 14 minutes), and never more than a single mission's two launches hold.
    """
    single = max(2, entries * 2)
    if not bridge_group_store.is_member(store.db, mission_id):
        return single, 0
    from . import config
    from .ralph_robin import HARD_FAIL_ABORT_STREAK
    from .scheduler import SchedulerConfig

    delays = [int(delay) for delay in SchedulerConfig.retry_delays.split(",")]
    try:
        settings = config.merged_tool_config(config.load_config(), "ralph")
    except (SystemExit, OSError, ValueError):  # status and the worker read this too; an unreadable file means the defaults
        settings = {}
    policy = common.failure_backoff_policy(settings)
    failures = waited = 0
    while waited < sum(delays) and failures < 2 * (1 + len(delays)):
        failures += 1
        waited += policy.delay(failures)
    limit = max(single, failures * entries)
    return limit, HARD_FAIL_ABORT_STREAK + limit - single
