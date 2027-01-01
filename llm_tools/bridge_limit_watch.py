"""Watch the screen of a native provider for its usage-limit notice and decide when the notice ends the run.

A native Claude Code or Codex session at its limit only prints a notice and waits for input. Its session is
ended only when the provider waits at its input prompt, the notice is the last thing that happened, and the
usage confirms the limit or cannot be read; in the last case the screen must also be unchanged for a minute, the
usage is read once more, and no typed but unsent text may be in the input line. Usage with capacity left
contradicts the notice: the session stays, and the operator is told once. After that only usage that confirms the
limit ends the session.

``look`` is called from the scheduler's wait loop, so the usage is read in a thread of its own.
"""
from __future__ import annotations

import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from . import common
from .bridge_limit_notice import UsageLimitNotice, detect_usage_limit, waits_at_notice

if TYPE_CHECKING:
    from .bridge_store import BridgeStore
    from .scheduler import ReachedLimit
    from .terminal import TerminalHandle

# Decision reasons that say only that the usage could not be read. Every other reason is a fact
# about the provider (not signed in, not installed, a recorded block), so it is not in this list.
UNKNOWN_USAGE_REASONS = frozenset({
    "unavailable", "inconclusive-usage", "stale-usage", "no-local-data", "no local data", "unknown", "refresh-pending",
    "reader-error", "capture-error", "format-changed", "timeout", "network-error", "quota-error",
})

# How long the screen must not change before a limit that usage cannot confirm ends the run.
QUIET_SECONDS = 60.0
# Usage can lag behind the notice, so a contradicted notice that stays on the screen is checked again.
RECHECK_SECONDS = 600.0

END, REPORT, GONE = "end", "report", "gone"


class LimitWatch:
    """The usage-limit watch of one provider run."""

    def __init__(self, provider: str, judge: Callable[[UsageLimitNotice], ReachedLimit], has_draft: Callable[[], bool] = lambda: False) -> None:
        self._provider = provider
        self._judge = judge
        self._has_draft = has_draft
        self.seen_epoch: int | None = None  # the pane's activity time at the last look
        self._screen = ""
        self._changed = 0.0
        self._notice: UsageLimitNotice | None = None
        self._looks = 0
        self._checked = 0.0
        self._answer: list[ReachedLimit] | None = None  # of the running or last usage check
        self._reported: ReachedLimit | None = None
        self._contradicted: dict[str, ReachedLimit] = {}  # by the text of the notice

    def look(self, screen: str | None, moment: float) -> tuple[str, ReachedLimit] | None:
        """What to do after one look at the pane: ``screen`` is its text, or ``None`` when nothing changed."""
        if screen is not None and screen != self._screen:
            self._screen, self._changed = screen, moment
            notice = detect_usage_limit(self._provider, screen, now=common.now_epoch()) if waits_at_notice(self._provider, screen) else None
            if notice is None or self._notice is None or notice.notice != self._notice.notice:
                gone, self._reported = self._reported, None
                self._notice, self._looks, self._answer = notice, 0, None
                if gone is not None and notice is None:
                    return GONE, gone
        self._looks += 1
        if self._notice is None or self._looks < 2:
            return None  # a screen that is being drawn can show a notice for a moment
        if self._answer is None:
            self._check(self._notice, moment)
            return None
        if not self._answer:
            return None
        limit = self._answer[0]
        if limit.usage == "confirmed":
            return END, limit
        if limit.usage == "contradicted":
            self._contradicted[self._notice.notice] = limit
        elif self._notice.notice not in self._contradicted:
            if moment - self._changed < QUIET_SECONDS:
                return None
            if self._checked - self._changed < QUIET_SECONDS:
                self._check(self._notice, moment)  # the first read may have failed for a moment only
                return None
            return None if self._has_draft() else (END, limit)
        limit = self._contradicted[self._notice.notice]  # an unknown answer later does not take it back
        if moment - self._checked >= RECHECK_SECONDS:
            self._check(self._notice, moment)
        if self._reported is None:
            self._reported = limit
            return REPORT, limit
        return None

    def _check(self, notice: UsageLimitNotice, moment: float) -> None:
        answer: list[ReachedLimit] = []
        self._answer, self._checked = answer, moment
        threading.Thread(target=lambda: answer.append(self._judge(notice)), name="usage-limit-watch", daemon=True).start()


class LimitHooks:
    """Mixin of ``bridge_runtime.BridgeMissionHooks``: what a mission does at a usage limit, and a start with unknown usage."""

    mission_id: str
    handle: TerminalHandle | None
    native_tui: bool
    USAGE_LIMIT_LOOK_SECONDS: float
    _usage_limited: dict[str, ReachedLimit]
    _limit_watch: tuple[str, LimitWatch] | None
    _limit_next_look: float
    _end_provider_process: Callable[[str], bool]

    if TYPE_CHECKING:
        @property
        def store(self) -> BridgeStore: ...

    def _first_startable(self, selection: dict[str, Any]) -> dict[str, Any]:
        """For the operator's start with no usable provider: the first one that is signed in, although its usage is unknown."""
        from .scheduler import is_undetermined_reason

        decision = selection.get("decision") or {}
        if decision.get("usable") is not False or not is_undetermined_reason(str(decision.get("reason") or "")) or self._startable(str(selection.get("provider")), decision):
            return selection
        for index, other in enumerate(selection.get("decisions") or []):
            if self._startable(str(other.get("provider")), other):
                return {**selection, "index": index, "route": str(other.get("route") or ""), "provider": str(other["provider"]), "decision": other}
        return selection

    def _startable(self, provider: str, decision: dict[str, Any], template: str = "") -> bool:
        """Whether an installed and signed-in provider lacks nothing but readable usage data."""
        from . import bridge_doctor

        if str(decision.get("reason") or "") not in UNKNOWN_USAGE_REASONS:
            return False
        if template:  # it launches its own command
            return True
        check = bridge_doctor.provider_check(provider)
        return bool(check["installed"]) and check["logged_in"] is not False

    def _starts_with_unknown_usage(self, decision: dict[str, Any], scheduler_config: Any) -> bool:
        """Whether the operator's start launches this provider although its usage cannot be read; records it when so.

        The operator is there and asked for the run, so an installed and signed-in provider starts at
        once. A later launch of the same controller waits for the data as before.
        """
        provider, reason = str(scheduler_config.provider), str(decision.get("reason") or "")
        if not self._startable(provider, decision, getattr(scheduler_config, "command_template", "")):
            return False
        self.store.record_runtime_event(self.mission_id, "provider-usage-unknown", {
            "provider": provider, "route": str(getattr(scheduler_config, "route_id", "") or ""), "reason": reason,
        })
        return True

    def _observe_usage_limit(self, operation_id: str, provider: str, route_id: str, scheduler_config: Any = None) -> int | None:
        """End a native run that waits at its provider's usage-limit notice and keep it from being picked again.

        ``bridge_limit_watch`` decides. The run ends with the autonomy-abort status, which makes Ralph
        rotate away; ``after_iteration`` records the block that keeps the provider out of the rotation.
        """
        from . import bridge_runtime

        if self.handle is None or not self.native_tui or provider not in ("claude", "codex"):
            return None
        if operation_id not in self._usage_limited:
            if self._limit_watch is None or self._limit_watch[0] != operation_id:
                from .scheduler import SchedulerConfig, judge_usage_limit

                config = scheduler_config or SchedulerConfig(provider=provider, route_id=route_id)
                self._limit_watch = operation_id, LimitWatch(provider, lambda notice: judge_usage_limit(config, notice), self._pane_holds_draft)
                self._limit_next_look = 0.0
            watch = self._limit_watch[1]
            moment = time.monotonic()
            if moment < self._limit_next_look:
                return None
            self._limit_next_look = moment + self.USAGE_LIMIT_LOOK_SECONDS
            try:
                reading = bridge_runtime.TmuxTerminalBackend().pane_activity_screen(self.handle, pane="provider", seen_epoch=watch.seen_epoch)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                return None
            if reading is None:
                return None
            watch.seen_epoch, screen = reading
            found = watch.look(screen, moment)
            if found is None:
                return None
            action, limit = found
            self._record_usage_limit(operation_id, provider, route_id, limit, gone=action == GONE)
            if action != END:
                return None
            self._usage_limited[operation_id] = limit
        return common.AUTONOMY_ABORT_STATUS if self._end_provider_process(operation_id) else None

    def _record_usage_limit(self, operation_id: str, provider: str, route_id: str, limit: ReachedLimit, *, gone: bool = False) -> None:
        notice = limit.notice
        self.store.record_runtime_event(self.mission_id, "provider-usage-limit", {
            "operation_id": operation_id,
            "task_id": int(self.store.get_operation(operation_id)["task_id"]),
            "provider": provider,
            "route": route_id,
            "notice": notice.notice,
            "reset_text": notice.reset_text,
            "reset_epoch": limit.blocked_until if limit.usage == "confirmed" else notice.reset_epoch,
            "blocked_until": limit.blocked_until,
            "reset_known": limit.usage == "confirmed",
            "usage": "gone" if gone else limit.usage,
            "left_percent": limit.left,
            "model": limit.model,
        })

    def _pane_holds_draft(self) -> bool:
        """Whether the operator has typed text into the provider's input line that is not sent yet."""
        from . import bridge_runtime, bridge_task_notice

        try:
            return self.handle is not None and bridge_task_notice.holds_draft(bridge_runtime.TmuxTerminalBackend().capture(self.handle, pane="provider", ansi=True))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return True  # unreadable for now; the next look decides

    def unknown_limit_seconds(self) -> float:
        """Awake time for which every launch ended at a limit with unknown usage, kept over controller restarts."""
        return float(self.store.get_mission(self.mission_id)["config"].get("unknown_limit_seconds") or 0)

    def save_unknown_limit_seconds(self, seconds: float) -> None:
        self.store.set_mission_config_values(self.mission_id, {"unknown_limit_seconds": int(seconds)}, event_kind="unknown-limit-time")

    def hold_at_limit(self, text: str) -> None:
        """Hold the mission: for a day, every launch ended at a usage limit that usage data does not confirm."""
        from .bridge_publish import hold_mission

        hold_mission(self.store, self.mission_id, "usage-limit", text)

    def _block_limited_provider(self, operation_id: str, provider: str, route_id: str) -> None:
        """Mark the provider (or route) rate-limited until its reset, as a route runtime block.

        Written after the scheduler returned: for a route the scheduler records its own, shorter
        autonomy-abort block, which this replaces.
        """
        from . import routes, scheduler

        limit = self._usage_limited[operation_id]
        if limit.is_failure:
            routes.clear_local_block(route_id or provider)
        else:
            scheduler.record_limit_block(route_id or provider, limit)
