"""A native provider that prints its usage-limit notice is rotated away from, or waited out visibly (DOG-016)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from llm_tools import bridge_limit_watch, common, ralph_robin, routes, scheduler
from llm_tools.bridge import main, status_snapshot
from llm_tools.bridge_event_text import _humanize_event
from llm_tools.bridge_runtime import BridgeMissionHooks, _process_start_token
from llm_tools.bridge_store import BridgeStore
from llm_tools.terminal import TerminalHandle, TmuxTerminalBackend
from tests import process_hygiene
from tests.conftest import wait_for

FIXTURES = Path(__file__).parent / "fixtures" / "usage_limit"
BERLIN = ZoneInfo("Europe/Berlin")
NOW = int(datetime(2026, 11, 6, 21, 15, tzinfo=BERLIN).timestamp())
RESET = int(datetime(2026, 11, 6, 23, 40, tzinfo=BERLIN).timestamp())  # "limit resets 11:40pm"
READY = {"available": True, "five_hour": {"remaining": 80}, "week": {"remaining": 80}}


def screen(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture()
def native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A native mission whose provider pane shows ``fixture``; nothing real is started."""
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LLM_USAGE_NOW_EPOCH", str(NOW))
    monkeypatch.setenv("LLM_TOOLS_LOCAL_BLOCK_DIR", str(tmp_path / "blocks"))
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    monkeypatch.setenv("LLM_SCHEDULER_USAGE_JSON", json.dumps({"claude": READY, "codex": READY}))
    monkeypatch.setattr(BridgeMissionHooks, "USAGE_LIMIT_LOOK_SECONDS", 0.0)
    monkeypatch.setattr(TmuxTerminalBackend, "set_review_hint", lambda *_a, **_k: None)
    monkeypatch.setattr(ralph_robin, "guard_against_auto_suspend", lambda *_a: SimpleNamespace())
    shown = {"text": screen("claude_usage_limit_reached.txt")}

    def activity_screen(_self, _handle, *, pane: str = "provider", seen_epoch: int | None = None):
        epoch = zlib.crc32(shown["text"].encode())
        return epoch, (None if seen_epoch == epoch else shown["text"])  # tmux skips the capture while the pane is unchanged

    monkeypatch.setattr(TmuxTerminalBackend, "pane_activity_screen", activity_screen)
    monkeypatch.setattr(TmuxTerminalBackend, "capture", lambda *_a, **_k: shown["text"])
    store = BridgeStore(tmp_path / "state" / "bridge.sqlite3")
    handle = TerminalHandle(tmp_path / "s.sock", tmp_path / "s.conf", "m-test", "%1", "%2", 8)

    def mission(providers: str) -> tuple[str, BridgeMissionHooks]:
        created = store.create_mission("limit", "objective", cwd=tmp_path, initial_prompt="work", config={"providers": providers, "native_tui": True})
        store.set_mission_status(created["id"], "RUNNING")
        hooks = BridgeMissionHooks(created["id"], handle=handle, headless=False, native_tui=True, controller_logs=tmp_path / "controller.log")
        hooks.bind(store)
        return created["id"], hooks

    yield SimpleNamespace(store=store, mission=mission, pane=shown, tmp_path=tmp_path, patch=monkeypatch)
    store.close()
    monkeypatch.undo()
    time.tzset()


def _run_ralph(native, hooks: BridgeMissionHooks, providers: str, runner) -> int:
    native.patch.setattr(ralph_robin, "run_scheduler_inline", runner)
    return ralph_robin.main(
        [
            "--prompt", "objective", "--providers", providers, "--cwd", str(native.tmp_path),
            "--max-iterations", "1", "--max-duration", "0", "--min-iteration-seconds", "0", "--poll-interval", "1",
            "--log-dir", str(native.tmp_path / "ralph-logs"), "--state-file", str(native.tmp_path / "ralph-state.json"),
        ],
        bridge_hooks=hooks,
    )


def _watch_until_ended(scheduler_config, usage: dict[str, Any] | None = None) -> int:
    """What the scheduler's tmux wait loop does: poll the observer until it ends the run.

    ``usage`` is what the provider's usage reads as once it printed its notice; by default its limit, until RESET.
    """
    full = {"available": True, "five_hour": {"remaining": 0, "resets_at": RESET}, "week": {"remaining": 60}}
    usages = json.loads(os.environ["LLM_SCHEDULER_USAGE_JSON"])
    os.environ["LLM_SCHEDULER_USAGE_JSON"] = json.dumps({**usages, scheduler_config.provider: usage or full})  # the fixture restores it
    ended: list[int] = []
    wait_for(lambda: ended.append(scheduler_config.process_observer() or 0) or ended[-1], timeout=10, interval=0.01, message="the observer never ended the run although the pane shows a usage-limit notice")
    return ended[-1]


def _kinds(store: BridgeStore, mission_id: str) -> list[str]:
    return [event["kind"] for event in store.events(mission_id)]


def test_claude_usage_limit_in_the_station_rotates_to_codex_and_resumes_the_task(native) -> None:
    mission_id, hooks = native.mission("claude,codex")
    launched: list[str] = []

    def run_provider(scheduler_config) -> int:
        launched.append(scheduler_config.provider)
        if scheduler_config.provider == "claude":
            return _watch_until_ended(scheduler_config)
        return 0

    assert _run_ralph(native, hooks, "claude,codex", run_provider) == 0

    assert launched == ["claude", "codex"]
    block = routes.read_local_block("claude")
    assert block is not None and block["reason"] == "rate-limited" and block["blocked_until"] == RESET
    events = native.store.events(mission_id)
    limit = next(event for event in events if event["kind"] == "provider-usage-limit")["data"]
    assert (limit["provider"], limit["reset_epoch"], limit["reset_known"]) == ("claude", RESET, True)
    assert "limit resets 11:40pm" in limit["notice"]
    diagnosed = [event["data"]["failure"]["class"] for event in events if event["kind"] == "provider-result-diagnosed"]
    assert diagnosed == ["capacity", "success"]
    assert any(event["kind"] == "provider-handoff" for event in events)
    assert any(event["kind"] == "station-handoff" and event["data"]["to"] == "codex" for event in events)
    assert native.store.db.execute("SELECT status FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0] == "VERIFYING"


def test_without_another_ready_provider_the_mission_waits_visibly_with_the_reset_time(native, capsys) -> None:
    mission_id, hooks = native.mission("claude")
    waits: list[dict[str, Any]] = []

    def stop_after_wait_is_visible(cfg, logs, selection, *args, refresh_selection=None, **kwargs) -> bool:
        waits.append(refresh_selection())  # what the real wait does first: re-read capacity and publish the wait
        native.store.set_mission_status(mission_id, "STOPPING")
        return True

    native.patch.setattr(ralph_robin, "suspend_until_available", stop_after_wait_is_visible)
    _run_ralph(native, hooks, "claude", lambda scheduler_config: _watch_until_ended(scheduler_config))

    assert waits and waits[0]["all_rate_limited"] is True
    native.store.set_mission_status(mission_id, "RUNNING")
    waiting = status_snapshot(mission_id)["waiting"]
    assert waiting is not None and waiting["reason"] == "capacity"
    assert waiting["until_epoch"] == RESET
    assert waiting["entries"][0]["name"] == "claude" and waiting["entries"][0]["reset_epoch"] == RESET
    assert main(["status", "--mission", mission_id]) == 0
    line = next(row for row in capsys.readouterr().out.splitlines() if row.startswith("Waiting"))
    assert "claude" in line and "resets in" in line
    task = native.store.db.execute("SELECT status FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0]
    assert task == "READY"  # resumable when the reset passes, not stranded as BLOCKED


def test_a_notice_with_an_unknown_reset_blocks_for_the_default_backoff(native) -> None:
    native.patch.setenv("LLM_TOOLS_LOCAL_BLOCK_BACKOFF", "600")
    native.patch.setattr(bridge_limit_watch, "QUIET_SECONDS", 0.0)
    native.pane["text"] = screen("claude_limit_without_reset.txt")
    mission_id, hooks = native.mission("claude,codex")
    launched: list[str] = []

    def run_provider(scheduler_config) -> int:
        launched.append(scheduler_config.provider)
        unreadable = {"available": False, "reason": "network-error"}
        return _watch_until_ended(scheduler_config, unreadable) if scheduler_config.provider == "claude" else 0

    assert _run_ralph(native, hooks, "claude,codex", run_provider) == 0
    assert launched == ["claude", "codex"]
    block = routes.read_local_block("claude")
    assert block is not None and block["blocked_until"] == NOW + 600
    limit = next(event for event in native.store.events(mission_id) if event["kind"] == "provider-usage-limit")["data"]
    assert limit["reset_known"] is False and limit["blocked_until"] == NOW + 600


def test_codex_notice_is_recognized_for_a_codex_run(native) -> None:
    native.pane["text"] = screen("codex_try_again_in.txt")
    mission_id, hooks = native.mission("codex,claude")
    launched: list[str] = []

    def run_provider(scheduler_config) -> int:
        launched.append(scheduler_config.provider)
        return _watch_until_ended(scheduler_config) if scheduler_config.provider == "codex" else 0

    assert _run_ralph(native, hooks, "codex,claude", run_provider) == 0
    assert launched == ["codex", "claude"]
    block = routes.read_local_block("codex")
    assert block is not None and block["blocked_until"] == RESET
    limit = next(event for event in native.store.events(mission_id) if event["kind"] == "provider-usage-limit")["data"]
    assert limit["reset_text"] and limit["reset_epoch"] == RESET  # the usage data wins over the text


def test_usage_with_capacity_left_keeps_the_session_and_asks_the_operator_to_look(native, capsys) -> None:
    from llm_tools.bridge_console_snapshot import _bounded_snapshot
    from llm_tools.bridge_console_text import _needs_you_rows

    mission_id, hooks = native.mission("claude,codex")
    launched: list[str] = []

    def limits() -> list[dict[str, Any]]:
        return [event["data"] for event in native.store.events(mission_id) if event["kind"] == "provider-usage-limit"]

    def run_provider(scheduler_config) -> int:
        launched.append(scheduler_config.provider)
        observed: list[Any] = []
        wait_for(lambda: observed.append(scheduler_config.process_observer()) or limits(), timeout=10, interval=0.01)
        native.patch.setattr(bridge_limit_watch, "QUIET_SECONDS", 0.0)
        observed.extend(scheduler_config.process_observer() for _ in range(5))
        assert observed == [None] * len(observed) and [limit["usage"] for limit in limits()] == ["contradicted"]
        needed = status_snapshot(mission_id)["needs_you"]
        assert needed["kind"] == "provider" and needed["command"] == f"llm-bridge attach --mission {mission_id[:8]}"
        assert needed["message"].startswith('claude shows a limit notice ("Usage limit reached · limit resets 11:40pm"), but 80% is left; check the session')
        assert _needs_you_rows(_bounded_snapshot(status_snapshot(mission_id)))[0].startswith('claude shows a limit notice ("Usage limit')
        native.pane["text"] = "● Next step.\n\n❯ \n"
        assert scheduler_config.process_observer() is None
        assert [limit["usage"] for limit in limits()] == ["contradicted", "gone"] and status_snapshot(mission_id)["needs_you"] is None
        return 0

    assert _run_ralph(native, hooks, "claude,codex", run_provider) == 0
    assert launched == ["claude"] and routes.read_local_block("claude") is None


WORKING = screen("claude_usage_limit_reached.txt").split("╭")[0] + "✻ Cooking… (42s · esc to interrupt)\n\n❯ \n"
CONTINUED = screen("claude_usage_limit_reached.txt").split("╭")[0] + "● That line is from the fixture; the tests pass.\n\n❯ \n"
MENU = screen("claude_usage_limit_reached.txt").split("╭")[0] + "What do you want to do?\n\n❯ 1. Stop and wait for limit to reset\n  2. Upgrade your plan\n"


@pytest.mark.parametrize(("usage", "text", "quiet", "expected"), [
    ("confirmed", None, 0, "end"),
    ("confirmed", MENU, 0, "end"),
    ("confirmed", WORKING, 90, None),
    ("confirmed", CONTINUED, 90, None),
    ("unknown", None, 59, None),
    ("unknown", None, 60, "end"),
    ("unknown", WORKING, 90, None),
    ("unknown", CONTINUED, 90, None),
    ("contradicted", None, 300, "report"),
    ("contradicted", WORKING, 300, None),
])
def test_a_notice_ends_a_session_only_when_the_provider_waits_at_it(usage: str, text: str | None, quiet: float, expected: str | None) -> None:
    checked: list[str] = []

    def judge(notice: Any) -> Any:
        checked.append(notice.notice)
        return scheduler.ReachedLimit(notice, usage, 0)

    watch = bridge_limit_watch.LimitWatch("claude", judge)
    shown = text or screen("claude_usage_limit_reached.txt")
    assert watch.look(shown, 1000.0) is None and watch.look(None, 1000.0) is None
    if expected or usage == "unknown" and not text:
        wait_for(lambda: bool(checked) and bool(watch._answer), timeout=5, interval=0.01)
    found = watch.look(shown, 1000.0 + quiet)
    if usage == "unknown" and expected:
        assert found is None  # the usage is read once more first
        wait_for(lambda: len(checked) == 2 and bool(watch._answer), timeout=5, interval=0.01)
        found = watch.look(shown, 1002.0 + quiet)
    assert (found[0] if found else None) == expected
    if text in (WORKING, CONTINUED):
        assert not checked  # the usage is not even read


def test_the_usage_is_not_read_in_the_thread_that_watches_the_session() -> None:
    answer = threading.Event()
    watch = bridge_limit_watch.LimitWatch("claude", lambda notice: answer.wait(30) and scheduler.ReachedLimit(notice, "confirmed", 0))
    try:
        started = time.monotonic()
        assert [watch.look(screen("claude_usage_limit_reached.txt"), float(moment)) for moment in range(0, 200, 2)] == [None] * 100
        assert time.monotonic() - started < 10
    finally:
        answer.set()
    wait_for(lambda: watch.look(None, 300.0), timeout=5, interval=0.01)


def test_a_contradicted_notice_is_checked_again_because_usage_can_lag() -> None:
    usages = ["contradicted", "contradicted", "confirmed"]
    watch = bridge_limit_watch.LimitWatch("claude", lambda notice: scheduler.ReachedLimit(notice, usages.pop(0), 0))
    found: list[str] = []
    for step in range(4):
        moment = step * bridge_limit_watch.RECHECK_SECONDS
        for _ in range(3):
            seen = watch.look(screen("claude_usage_limit_reached.txt"), moment)
            found.extend([seen[0]] if seen else [])
            wait_for(lambda: watch._answer is None or bool(watch._answer), timeout=5, interval=0.01)
    assert found[:2] == ["report", "end"]


def _answers(*usages: str, has_draft: Any = lambda: False) -> Any:
    """Looks at a waiting notice; each usage check gives the next of ``usages``."""
    left = list(usages)
    watch = bridge_limit_watch.LimitWatch("claude", lambda notice: scheduler.ReachedLimit(notice, left.pop(0), 0), has_draft)

    def look(moment: float, text: str = screen("claude_usage_limit_reached.txt")) -> list[str]:
        found = []
        for _ in range(3):
            seen = watch.look(text, moment)
            found.extend([seen[0]] if seen else [])
            wait_for(lambda: watch._answer is None or bool(watch._answer), timeout=5, interval=0.01)
        return found

    return look


def test_an_unreadable_usage_does_not_take_back_that_it_contradicted_the_notice() -> None:
    look = _answers("contradicted", "unknown", "unknown", "unknown", "confirmed")
    assert look(0.0) == ["report"]
    assert look(600.0) == [] and look(1200.0) == []
    assert look(1300.0, "● Done.\n\n❯ \n") == ["gone"]
    assert look(1400.0) == ["report"]  # the same notice again, now with unknown usage
    assert look(1900.0) == []
    assert look(2100.0)[0] == "end"


def test_usage_that_is_readable_again_after_the_quiet_minute_keeps_the_session() -> None:
    look = _answers("unknown", "contradicted")
    assert look(0.0) == [] and look(59.0) == []
    assert look(60.0) == ["report"]


def test_typed_text_keeps_a_session_whose_usage_is_unknown() -> None:
    draft = [True]
    look = _answers("unknown", "unknown", has_draft=lambda: draft[0])
    assert look(0.0) == [] and look(60.0) == [] and look(300.0) == []
    draft[0] = False
    assert look(302.0)[0] == "end"
    assert _answers("confirmed", has_draft=lambda: True)(0.0)[0] == "end"


@pytest.mark.parametrize(("line", "expected"), [
    ("❯ ", False),
    ("❯ please change the parser", True),
    ("│ > please change the parser │", True),
    ("❯ \x1b[2mTry \"fix the tests\"\x1b[0m", False),
    ("› \x1b[90mAsk Codex to do anything\x1b[0m", False),
    ("❯ 1. Stop and wait for limit to reset", False),
    ("no input line", False),
])
def test_typed_text_is_told_from_a_placeholder_and_a_menu(native, line: str, expected: bool) -> None:
    native.patch.setattr(TmuxTerminalBackend, "capture", lambda *_a, **_k: f"  ⎿  Usage limit reached\n\n{line}\n  ? for shortcuts\n")
    _mission_id, hooks = native.mission("claude")
    assert hooks._pane_holds_draft() is expected


def test_prose_that_mentions_a_usage_limit_does_not_end_the_run(native) -> None:
    native.pane["text"] = screen("claude_editing_code_that_mentions_limits.txt")
    mission_id, hooks = native.mission("claude,codex")
    observed: list[Any] = []

    def run_provider(scheduler_config) -> int:
        observed.extend(scheduler_config.process_observer() for _ in range(5))
        return 0

    assert _run_ralph(native, hooks, "claude,codex", run_provider) == 0
    assert observed == [None] * 5
    assert routes.read_local_block("claude") is None
    assert "provider-usage-limit" not in _kinds(native.store, mission_id)


def test_a_notice_must_be_seen_on_two_reads_before_the_run_ends(native) -> None:
    checked: list[Any] = []
    watch = bridge_limit_watch.LimitWatch("claude", checked.append)
    watch.look(native.pane["text"], 1.0)
    assert watch._answer is None  # first read: candidate only
    watch.look(None, 3.0)
    wait_for(lambda: checked, timeout=5, interval=0.01)


def test_the_provider_process_tree_is_stopped_before_the_pane_is_reused(native) -> None:
    mission_id, hooks = native.mission("claude,codex")
    task = native.store.ready_tasks(mission_id, limit=1)[0]
    operation_id = native.store.begin_operation(int(task["id"]), iteration=1, station="claude")
    native.store.mark_operation_running(operation_id, pane_id="%1", route_id="", model="")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        native.store.record_operation_process(operation_id, process_pid=child.pid, process_start=_process_start_token(child.pid))
        assert hooks._end_provider_process(operation_id) is True
        assert child.wait(timeout=5) is not None
    finally:
        process_hygiene.terminate_process_tree(child)


def test_usage_limit_event_has_a_phrase_for_the_activity_view(native) -> None:
    from llm_tools.bridge_event_text import _HUMANIZERS
    from llm_tools.bridge_vocab import EventKind

    assert str(EventKind.PROVIDER_USAGE_LIMIT) in _HUMANIZERS


def test_two_limits_in_one_task_do_not_count_as_two_watchdog_stops(native) -> None:
    """Status 75 is also what an ended native run reports; a limit must not use up the one hand-over of a stalled run."""
    mission_id, hooks = native.mission("claude,codex")
    launched: list[str] = []

    def run_provider(scheduler_config) -> int:
        launched.append(scheduler_config.provider)
        if len(launched) > 2:
            return 0
        native.pane["text"] = screen("claude_usage_limit_reached.txt" if scheduler_config.provider == "claude" else "codex_try_again_in.txt")
        return _watch_until_ended(scheduler_config)

    def both_limits_pass(*_args, **_kwargs) -> bool:
        native.patch.setenv("LLM_USAGE_NOW_EPOCH", str(NOW + 86400))
        return True

    native.patch.setattr(ralph_robin, "suspend_until_available", both_limits_pass)
    assert _run_ralph(native, hooks, "claude,codex", run_provider) == 0
    assert launched[:2] == ["claude", "codex"] and len(launched) == 3
    assert "provider-handoff-exhausted" not in _kinds(native.store, mission_id)
    texts = [_humanize_event(event)[0] for event in native.store.events(mission_id)]
    assert "Provider stopped at its usage limit on task 1" in texts
    assert not any("no progress" in text for text in texts)
