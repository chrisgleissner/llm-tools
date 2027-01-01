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

import threading
from typing import TYPE_CHECKING, Callable

from . import common
from .bridge_limit_notice import UsageLimitNotice, detect_usage_limit, waits_at_notice

if TYPE_CHECKING:
    from .scheduler import ReachedLimit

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
