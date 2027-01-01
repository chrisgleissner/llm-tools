"""A provider that exits: after a usage-limit notice another one takes over; usage decides about the block; a crash is retried, visibly."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from llm_tools import common, ralph_robin, routes, scheduler
from llm_tools.bridge import main, status_snapshot
from llm_tools.bridge_event_text import _humanize_event
from llm_tools.bridge_runtime import BridgeMissionHooks
from llm_tools.bridge_store import BridgeStore

READY = {"available": True, "five_hour": {"remaining": 80}, "week": {"remaining": 80}}
FULL = {"available": True, "five_hour": {"remaining": 0, "resets_at": int(time.time()) + 7200}, "week": {"remaining": 60}}
UNREADABLE = {"available": False, "reason": "network-error"}
LIMIT = "Claude usage limit reached. Your limit will reset in 2 hours."
CODEX_LIMIT = "■ You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) or try again in 2 hours."


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Fake ``claude`` and ``codex`` commands, launched by the real scheduler with its default retry delays."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LLM_TOOLS_LOCAL_BLOCK_DIR", str(tmp_path / "blocks"))
    monkeypatch.setenv("LLM_SCHEDULER_USAGE_JSON", json.dumps({"claude": READY, "codex": READY}))
    monkeypatch.setattr(ralph_robin, "guard_against_auto_suspend", lambda *_a: SimpleNamespace())
    store = BridgeStore(tmp_path / "state" / "bridge.sqlite3")
    launches = tmp_path / "launches"

    def usage(**providers: Any) -> None:
        """The usage that is read from now on; the providers are ready before it."""
        (tmp_path / "usage.json").write_text(json.dumps({"claude": READY, "codex": READY, **providers}), encoding="utf-8")

    def after_launch(**providers: Any) -> str:
        """Shell text with which a fake provider changes what its usage reads as."""
        text = json.dumps({"claude": READY, "codex": READY, **providers})
        return f"cat > {tmp_path / 'usage.json'} <<'EOF'\n{text}\nEOF\n"

    usage()
    monkeypatch.setenv("LLM_SCHEDULER_USAGE_JSON_FILE", str(tmp_path / "usage.json"))

    def provider(name: str, body: str) -> None:
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && echo 1.0 && exit 0\necho {name} >> {launches}\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def mission(providers: str) -> tuple[str, BridgeMissionHooks]:
        created = store.create_mission("exit", "objective", cwd=tmp_path, initial_prompt="work", config={"providers": providers, "headless": True})
        store.set_mission_status(created["id"], "RUNNING")
        hooks = BridgeMissionHooks(created["id"], handle=None, headless=True, controller_logs=tmp_path / "controller.log")
        hooks.bind(store)
        return created["id"], hooks

    def run(providers: str, hooks: BridgeMissionHooks | None, *extra: str) -> int:
        (tmp_path / "ralph-state.json").unlink(missing_ok=True)  # start with the first provider
        return ralph_robin.main(
            ["--prompt", "objective", "--providers", providers, "--cwd", str(tmp_path), "--max-iterations", "1", "--headless",
             "--max-duration", "0", "--min-iteration-seconds", "0", "--poll-interval", "1", "--log-dir", str(tmp_path / "ralph-logs"),
             "--state-file", str(tmp_path / "ralph-state.json"), *extra],
            bridge_hooks=hooks,
        )

    yield SimpleNamespace(store=store, provider=provider, mission=mission, run=run, usage=usage, after_launch=after_launch, tmp_path=tmp_path, patch=monkeypatch,
                          launched=lambda: launches.read_text().split() if launches.exists() else [])
    store.close()


def _no_long_wait(world) -> None:
    """A retry wait of a minute fails the test instead of slowing it down."""
    def refuse(_cfg: Any, target: int) -> bool:
        raise AssertionError(f"the scheduler waits {target - common.now_epoch()}s before another launch")

    world.patch.setattr(ralph_robin.scheduler, "_sleep_interruptibly", refuse)


def _events(world, mission_id: str, kind: str) -> list[dict[str, Any]]:
    return [event for event in world.store.events(mission_id) if event["kind"] == kind]


@pytest.mark.parametrize("shape", [f'echo "{LIMIT}"', f'echo "{LIMIT}" >&2', f"printf '%s\\n' '{json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': LIMIT}]}})}'"])
def test_a_provider_that_exits_at_its_usage_limit_hands_over_at_once(world, shape: str) -> None:
    world.provider("claude", f"{world.after_launch(claude=FULL)}{shape}\nexit 1")
    world.provider("codex", "echo done")
    _no_long_wait(world)
    mission_id, hooks = world.mission("claude,codex")

    assert world.run("claude,codex", hooks) == 0

    assert world.launched() == ["claude", "codex"]
    block = routes.read_local_block("claude")
    assert block is not None and block["reason"] == "rate-limited"
    assert block["blocked_until"] == FULL["five_hour"]["resets_at"]
    limit = _events(world, mission_id, "provider-usage-limit")
    assert len(limit) == 1 and limit[0]["data"]["provider"] == "claude" and limit[0]["data"]["reset_known"] is True
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["capacity", "success"]
    texts = [_humanize_event(event)[0] for event in world.store.events(mission_id)]
    assert any("Provider stopped at its usage limit on task 1" in str(text) for text in texts)


def test_ralph_without_bridge_hands_over_at_once_too(world) -> None:
    world.provider("claude", f'{world.after_launch(claude=FULL)}echo "{LIMIT}"\nexit 1')
    world.provider("codex", "echo done")
    _no_long_wait(world)
    assert world.run("claude,codex", None) == 0
    assert world.launched() == ["claude", "codex"]
    assert routes.is_locally_blocked("claude")


def test_with_no_other_provider_the_reset_is_waited_for(world) -> None:
    world.provider("claude", f'{world.after_launch(claude=FULL)}echo "{LIMIT}"\nexit 1')
    _no_long_wait(world)
    mission_id, hooks = world.mission("claude")
    waits: list[dict[str, Any]] = []

    def observe(_cfg, _logs, _selection, *_args, refresh_selection=None, **_kwargs) -> bool:
        waits.append(refresh_selection())
        world.store.set_mission_status(mission_id, "STOPPING")
        return True

    world.patch.setattr(ralph_robin, "suspend_until_available", observe)
    world.run("claude", hooks)
    assert world.launched() == ["claude"]
    assert waits and waits[0]["all_rate_limited"] is True
    assert world.store.db.execute("SELECT status FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0] == "READY"


def test_a_crash_is_retried_and_each_wait_is_an_event_and_visible(world, capsys) -> None:
    world.provider("claude", 'echo "the usage limit reached handler has a bug"\nexit 1')
    world.provider("codex", "echo done")
    (world.tmp_path / "other").mkdir()
    world.store.create_mission("other", "o", cwd=world.tmp_path / "other", initial_prompt="o", config={})  # its task takes the first internal ID
    mission_id, hooks = world.mission("claude,codex")
    seen: list[dict[str, Any]] = []
    outputs: list[str] = []

    def look(_cfg: Any, target: int) -> bool:
        seen.append(status_snapshot(mission_id))
        capsys.readouterr()
        assert main(["status", "--mission", mission_id]) == 0
        outputs.append(capsys.readouterr().out)
        return True

    world.patch.setattr(ralph_robin.scheduler, "_sleep_interruptibly", look)
    assert world.run("claude,codex", hooks) == 0

    assert world.launched() == ["claude"] * 4 + ["codex"]
    waits = _events(world, mission_id, "provider-retry-wait")
    assert [(e["data"]["delay_seconds"], e["data"]["exit_code"], e["data"]["provider"]) for e in waits] == [(60, 1, "claude"), (180, 1, "claude"), (600, 1, "claude")]
    assert {e["task_ordinal"] for e in waits} == {1} and waits[0]["data"]["task_id"] != 1  # the operator sees the mission's own task number
    assert " exited with status 1 on task 1 · " in _humanize_event(waits[0])[0]
    assert {e.get("task_ordinal") for e in seen[1]["events"] if e["kind"] == "provider-retry-wait"} == {1}
    assert not _events(world, mission_id, "provider-usage-limit") and not routes.is_locally_blocked("claude")
    assert seen[0]["retry_wait"]["exit_code"] == 1 and seen[0]["retry_wait"]["provider"] == "claude"
    assert "claude exited with status 1 · next try in " in outputs[0]
    from llm_tools.bridge_console_snapshot import _bounded_snapshot
    from llm_tools.bridge_console_text import _status_strip

    assert status_snapshot(mission_id)["retry_wait"] is None
    console = _bounded_snapshot(seen[0])
    assert "exited with status 1 · next try in" in _status_strip(console, 200)[0]


@pytest.mark.parametrize("fixture", ["codex_try_again_at.txt", "codex_try_again_at_date.txt", "codex_try_again_in.txt"])
@pytest.mark.parametrize("stream", ["", ">&2", "json"])
def test_codex_at_its_limit_is_not_taken_for_a_question(world, fixture: str, stream: str) -> None:
    notice = (Path(__file__).parent / "fixtures" / "usage_limit" / fixture).read_text(encoding="utf-8").split("\n\n")[0]
    if stream == "json":  # what `codex exec --json` prints
        said = {"type": "item.completed", "item": {"type": "agent_message", "text": "Working on it."}}
        failed = {"message": notice.removeprefix("■ ")}
        stream, notice = "", "\n".join(json.dumps(event) for event in (said, {"type": "error", **failed}, {"type": "turn.failed", "error": failed}))
    world.provider("codex", f"{world.after_launch(codex=FULL)}cat {stream} <<'EOF'\n{notice}\nEOF\nexit 1")
    world.provider("claude", "echo done")
    _no_long_wait(world)
    mission_id, hooks = world.mission("codex,claude")
    assert world.run("codex,claude", hooks) == 0
    assert world.launched() == ["codex", "claude"]
    block = routes.read_local_block("codex")
    assert block is not None and block["blocked_until"] == FULL["five_hour"]["resets_at"]
    assert [e["data"]["usage"] for e in _events(world, mission_id, "provider-usage-limit")] == ["confirmed"]
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["capacity", "success"]


@pytest.mark.parametrize(("name", "notice"), [("claude", "Weekly limit reached · resets in 6 days"), ("codex", CODEX_LIMIT)])
def test_usage_with_capacity_left_contradicts_the_notice(world, name: str, notice: str) -> None:
    other = "codex" if name == "claude" else "claude"
    world.provider(name, f"cat <<'EOF'\n{notice}\nEOF\nexit 1")
    world.provider(other, "echo done")
    _no_long_wait(world)
    mission_id, hooks = world.mission(f"{name},{other}")
    assert world.run(f"{name},{other}", hooks) == 0
    assert world.launched() == [name, other]  # the next usable provider runs before this one is tried again
    assert not routes.is_locally_blocked(name)
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["provider-error", "success"]
    texts = [str(_humanize_event(event)[0]) for event in world.store.events(mission_id)]
    assert f"{name} printed a usage limit notice, but its usage shows capacity left" in texts
    assert not any("stopped at its usage limit" in text for text in texts)


def test_a_notice_with_unknown_usage_blocks_for_the_back_off_and_longer_only_when_it_repeats(world) -> None:
    world.patch.setenv("LLM_TOOLS_LOCAL_BLOCK_BACKOFF", "1000")
    world.provider("claude", f'{world.after_launch(claude=UNREADABLE)}echo "Weekly limit reached · resets in 6 days"\nexit 1')
    world.provider("codex", "echo done")
    _no_long_wait(world)
    spans = []
    mission_id, hooks = world.mission("claude,codex")
    for number in range(4):
        world.usage()
        assert world.run("claude,codex", None if number else hooks) == 0
        block = routes.read_local_block("claude")
        assert block is not None
        spans.append(round((block["blocked_until"] - time.time()) / 100) * 100)
        routes.record_local_block("claude", reason="rate-limited", blocked_until=int(time.time()), backoff_seconds=block["backoff_seconds"])
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["capacity", "success"]
    assert spans == [1000, 2000, 3600, 3600]
    world.usage()
    world.provider("claude", "echo done")
    assert world.run("claude,codex", None) == 0
    assert routes.next_backoff_seconds("claude") == 1000  # a success ends the series


SPARK = "■ You've hit your usage limit for GPT-5.3-Codex-Spark. Switch to another model now, or try again in 3 days."


@pytest.mark.parametrize(("name", "notice", "said"), [
    ("claude", "Session limit reached", 'claude printed "Session limit reached", but its usage shows capacity left; stopped after 6 failures in a row'),
    ("codex", SPARK, f'codex printed "{SPARK[2:101]}…"; stopped after 6 failures in a row'),
])
def test_exits_with_a_notice_that_does_not_explain_them_end_the_run_and_are_quoted(world, capsys, name: str, notice: str, said: str) -> None:
    world.patch.setenv("LLM_TOOLS_FAILURE_BACKOFF_BASE", "0")
    world.patch.setattr(ralph_robin, "suspend_until_available", lambda *_a, **_k: True)
    world.provider(name, f"cat <<'EOF'\n{notice}\nEOF\nexit 1")
    assert world.run(name, None) == 1
    assert len(world.launched()) == ralph_robin.HARD_FAIL_ABORT_STREAK
    assert f"error: {said}\n" in capsys.readouterr().err


def test_a_task_that_is_blocked_after_contradicted_notices_quotes_the_notice(world) -> None:
    world.patch.setenv("LLM_TOOLS_FAILURE_BACKOFF_BASE", "0")
    world.provider("claude", 'echo "Session limit reached"\nexit 1')
    mission_id, hooks = world.mission("claude")
    hooks.max_provider_failures = 1
    needed: list[dict[str, Any]] = []

    def look(*_args: Any, **_kwargs: Any) -> bool:
        if world.store.db.execute("SELECT status FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0] in {"BLOCKED", "FAILED"}:
            needed.append(status_snapshot(mission_id)["needs_you"])
            world.store.set_mission_status(mission_id, "STOPPING")
        return True

    world.patch.setattr(ralph_robin, "suspend_until_available", look)
    world.run("claude", hooks)
    assert len(world.launched()) == 2
    assert needed[0]["kind"] == "failed" and 'task 1 failed: claude ended with a limit notice ("Session limit reached"), but 80% is left · llm-bridge task retry' in needed[0]["message"]


def _simulated_clock(world) -> Any:
    """Waits that end at once by moving the clock; returns when each provider was launched, in seconds from the start."""
    start = int(time.time())
    world.patch.setenv("LLM_USAGE_NOW_EPOCH", str(start))

    def jump(target: float) -> bool:
        world.patch.setenv("LLM_USAGE_NOW_EPOCH", str(max(common.now_epoch(), int(target))))
        return True

    world.patch.setattr(ralph_robin, "monotonic", lambda: float(common.now_epoch()))
    world.patch.setattr(ralph_robin, "suspend_machine_until", lambda _cfg, _logs, target, *_a, **_k: jump(target))
    world.patch.setattr(ralph_robin, "wait_until_epoch", lambda target, *_a: jump(target))
    world.patch.setattr(scheduler, "_sleep_interruptibly", lambda _cfg, target: jump(target))
    return lambda: [int(line) - start for line in (world.tmp_path / "times").read_text().split()]


WEEKLY = "Weekly limit reached · resets in 6 days"
DAY_OF_TRIES = [0, 300, 900, 2100, *range(4500, 86400 + 3600, 3600)]


def test_a_limit_with_unreadable_usage_is_tried_for_a_day_and_then_ends_the_run(world, capsys) -> None:
    tries = _simulated_clock(world)
    world.provider("claude", f'echo $LLM_USAGE_NOW_EPOCH >> {world.tmp_path / "times"}\n{world.after_launch(claude=UNREADABLE)}echo "{WEEKLY}"\nexit 1')
    assert world.run("claude", None) == 1
    assert tries() == DAY_OF_TRIES
    assert f'error: no launch got further for 24 hours: claude printed "{WEEKLY}", and its usage cannot be read\n' in capsys.readouterr().err


def test_a_mission_is_held_after_a_day_at_a_limit_with_unreadable_usage(world, capsys) -> None:
    tries = _simulated_clock(world)
    world.provider("claude", f'echo $LLM_USAGE_NOW_EPOCH >> {world.tmp_path / "times"}\n{world.after_launch(claude=UNREADABLE)}echo "{WEEKLY}"\nexit 1')
    mission_id, hooks = world.mission("claude")
    shown: list[str] = []
    jump = ralph_robin.suspend_machine_until

    def show_first_wait(*args: Any, **kwargs: Any) -> bool:
        if not shown:
            assert main(["status", "--mission", mission_id]) == 0
            shown.append(capsys.readouterr().out)
        return jump(*args, **kwargs)

    world.patch.setattr(ralph_robin, "suspend_machine_until", show_first_wait)
    hold = hooks.hold_at_limit

    def hold_then_stop(text: str) -> None:
        hold(text)
        shown.append(str(status_snapshot(mission_id)["mission"]["status"]))
        assert main(["status", "--mission", mission_id]) == 0
        shown.append(capsys.readouterr().out)
        world.store.set_mission_status(mission_id, "STOPPING")

    world.patch.setattr(hooks, "hold_at_limit", hold_then_stop)
    world.run("claude", hooks)
    assert tries() == DAY_OF_TRIES
    assert any(f'Blocked     claude · usage limit: "{WEEKLY}" · next try in {left} · ' in shown[0] for left in ("4m", "5m"))
    assert shown[1] == "PAUSED"
    assert f'Held        usage-limit — no launch got further for 24 hours: claude printed "{WEEKLY}", and its usage cannot be read · ' in shown[2]
    assert not _events(world, mission_id, "provider-handoff-exhausted")


def test_time_asleep_does_not_count_towards_the_day(world) -> None:
    tries = _simulated_clock(world)
    world.patch.setattr(ralph_robin, "monotonic", lambda: common.now_epoch() / 2)  # asleep half of the time
    world.provider("claude", f'echo $LLM_USAGE_NOW_EPOCH >> {world.tmp_path / "times"}\n{world.after_launch(claude=UNREADABLE)}echo "{WEEKLY}"\nexit 1')
    assert world.run("claude", None) == 1
    assert 2 * 86400 <= tries()[-1] <= 2 * 86400 + 3600


def test_a_restart_of_the_controller_keeps_the_day(world) -> None:
    tries = _simulated_clock(world)
    world.provider("claude", f'echo $LLM_USAGE_NOW_EPOCH >> {world.tmp_path / "times"}\n{world.after_launch(claude=UNREADABLE)}echo "{WEEKLY}"\nexit 1')
    mission_id, hooks = world.mission("claude")
    jump = ralph_robin.suspend_machine_until

    def stop_after_15_hours(*args: Any, **kwargs: Any) -> bool:
        if tries()[-1] >= 15 * 3600:
            world.store.set_mission_status(mission_id, "STOPPING")
            return True
        return jump(*args, **kwargs)

    world.patch.setattr(ralph_robin, "suspend_machine_until", stop_after_15_hours)
    world.run("claude", hooks)
    before = tries()[-1]
    assert hooks.unknown_limit_seconds() == before
    world.store.db.execute("UPDATE missions SET status='RUNNING' WHERE id=?", (mission_id,))
    world.patch.setattr(ralph_robin, "suspend_machine_until", jump)
    again = BridgeMissionHooks(mission_id, handle=None, headless=True, controller_logs=world.tmp_path / "controller.log")
    again.bind(world.store)
    hold = again.hold_at_limit
    world.patch.setattr(again, "hold_at_limit", lambda text: (hold(text), world.store.set_mission_status(mission_id, "STOPPING")))
    world.usage()
    world.run("claude", again)
    assert before < tries()[-1] <= 86400 + 2 * 3600
    assert status_snapshot(mission_id)["budget"]["hold_reason"] == "usage-limit" and again.unknown_limit_seconds() == 0


def test_a_launch_that_gets_further_starts_the_day_again(world) -> None:
    tries = _simulated_clock(world)
    world.patch.setenv("LLM_TOOLS_FAILURE_BACKOFF_BASE", "0")
    times = world.tmp_path / "times"
    world.provider("claude", f'echo $LLM_USAGE_NOW_EPOCH >> {times}\n{world.after_launch(claude=UNREADABLE)}[ $(wc -l < {times}) = 10 ] && exit 127\necho "{WEEKLY}"\nexit 1')
    assert world.run("claude", None) == 1
    assert tries()[-1] - tries()[10] >= 86400


def test_the_usage_check_has_a_time_limit(world) -> None:
    from llm_tools.bridge_limit_notice import UsageLimitNotice

    answer = threading.Event()
    world.patch.setattr(scheduler, "USAGE_CHECK_SECONDS", 0.2)
    world.patch.setattr(scheduler, "_route_or_provider_decision", lambda *_a: answer.wait(60) and ({}, {}))
    started = time.monotonic()
    try:
        assert scheduler.judge_usage_limit(scheduler.SchedulerConfig(provider="claude"), UsageLimitNotice("claude", "x", None, None)).usage == "unknown"
        assert time.monotonic() - started < 30
    finally:
        answer.set()


@pytest.mark.parametrize("fresh", [True, False])
def test_a_usage_sample_from_before_the_notice_says_nothing_about_it(world, fresh: bool) -> None:
    from llm_tools.bridge_limit_notice import UsageLimitNotice

    world.patch.delenv("LLM_SCHEDULER_USAGE_JSON")
    world.patch.delenv("LLM_SCHEDULER_USAGE_JSON_FILE")
    world.patch.setenv("HOME", str(world.tmp_path))
    world.patch.setenv("XDG_CACHE_HOME", str(world.tmp_path / "cache"))
    world.patch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake")
    text = json.dumps({"five_hour": {"utilization": 20, "resets_at": int(time.time()) + 7200}, "seven_day": {"utilization": 20, "resets_at": int(time.time()) + 72000}})
    cache = common.usage_cache_dir() / "claude-usage-api.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(text, encoding="utf-8")  # the sample that the launch was decided with
    assert common.usage_snapshot_for_provider("claude")["five_hour"]["remaining"] == 80
    answer = common.ClaudeOAuthUsageFetchResult(text=text) if fresh else common.ClaudeOAuthUsageFetchResult(rate_limited=True)
    world.patch.setattr(common, "_fetch_claude_oauth_usage_result", lambda *_a: answer)
    limit = scheduler.judge_usage_limit(scheduler.SchedulerConfig(provider="claude"), UsageLimitNotice("claude", "x", None, None))
    assert limit.usage == ("contradicted" if fresh else "unknown")


def test_a_limit_of_one_model_does_not_block_the_provider(world) -> None:
    world.provider("codex", f"cat <<'EOF'\n{SPARK}\nEOF\nexit 1")
    world.provider("claude", "echo done")
    _no_long_wait(world)
    mission_id, hooks = world.mission("codex,claude")
    assert world.run("codex,claude", hooks) == 0
    assert world.launched() == ["codex", "claude"]
    assert not routes.is_locally_blocked("codex")
    limit = _events(world, mission_id, "provider-usage-limit")
    assert [e["data"]["model"] for e in limit] == ["GPT-5.3-Codex-Spark"] and limit[0]["data"]["notice"] == SPARK[2:]
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["provider-error", "success"]
    assert _humanize_event(limit[0])[0] == "codex usage limit reached for GPT-5.3-Codex-Spark only"


@pytest.mark.parametrize(("model", "left", "expected"), [
    ("", 0, ("unknown", False, True)),
    ("gpt-5.4", 0, ("unknown", False, True)),
    ("gpt-5.3-codex-spark", 0, ("confirmed", True, False)),
    ("gpt-5.3-codex-spark", 70, ("contradicted", False, True)),
])
def test_a_limit_of_the_pinned_model_is_judged_by_the_usage_of_that_model(world, model: str, left: int, expected: tuple[str, bool, bool]) -> None:
    from llm_tools.bridge_limit_notice import detect_limit_at_exit

    row = {"key": "codex-spark", "name": "GPT-5.3-Codex-Spark", "five_hour": {"remaining": left, "resets_at": int(time.time()) + 7200}}
    world.usage(codex={**READY, "rows": [row]})
    notice = detect_limit_at_exit("codex", SPARK, now=time.time())
    limit = scheduler.judge_usage_limit(scheduler.SchedulerConfig(provider="codex", model=model, allow_fallback=True), notice)
    assert (limit.usage, limit.blocked_until > 0, limit.is_failure) == expected


@pytest.mark.parametrize("status", [124, 130, 143])
def test_a_run_that_was_ended_from_outside_is_no_usage_limit(world, status: int) -> None:
    world.provider("claude", f'echo "{LIMIT}"\nexit {status}')
    world.provider("codex", "echo done")
    world.patch.setattr(ralph_robin.scheduler, "_sleep_interruptibly", lambda *_a: True)
    world.usage(claude={"available": True, "five_hour": {"remaining": 4, "resets_at": int(time.time()) + 7200}})
    mission_id, hooks = world.mission("claude,codex")
    world.run("claude,codex", hooks)
    assert "claude" in world.launched()
    assert not _events(world, mission_id, "provider-usage-limit") and not routes.is_locally_blocked("claude")


def test_status_shows_a_block_and_rotation_ends_it(world, capsys) -> None:
    mission_id, hooks = world.mission("claude,codex")
    assert status_snapshot(mission_id)["provider_blocks"] == []
    until = int(time.time()) + 3000
    routes.record_local_block("claude", reason="rate-limited", blocked_until=until)
    hooks.on_wait({"provider": "claude", "route": "", "rotation_reason": "all-unusable", "all_rate_limited": True, "decision": {}, "decisions": []}, until)
    assert not hooks.wait_interrupted()
    assert status_snapshot(mission_id)["provider_blocks"] == [{"name": "claude", "reason": "rate-limited", "until_epoch": until, "notice": ""}]
    assert main(["status", "--mission", mission_id]) == 0
    line = next(row for row in capsys.readouterr().out.splitlines() if row.startswith("Blocked"))
    command = f"llm-bridge rotation --mission {mission_id[:8]} --unblock claude"
    assert line in (f"Blocked     claude · usage limit · next try in {left} · try now with: {command}" for left in ("49m", "50m"))

    assert main(command.split()[1:]) == 0
    assert "claude is no longer blocked" in capsys.readouterr().out
    assert not routes.is_locally_blocked("claude") and hooks.wait_interrupted()  # a waiting controller selects again
    assert main(command.split()[1:]) == 0
    assert "claude was not blocked" in capsys.readouterr().out
    assert main(["rotation", "--mission", mission_id, "--unblock", "kilo"]) != 0
    assert "'kilo' is not in this mission's rotation (claude, codex)" in capsys.readouterr().err


@pytest.mark.parametrize(("usage", "stated", "expected"), [
    ({"available": True, "five_hour": {"remaining": 4, "resets_at": 9000}}, 60, ("confirmed", 9000)),
    ({"available": True, "five_hour": {"remaining": 0, "resets_at": 9000}, "week": {"remaining": 2, "resets_at": 99000}}, None, ("confirmed", 99000)),
    ({"available": True, "five_hour": {"remaining": 6, "resets_at": 9000}}, 60, ("contradicted", None)),
    ({"available": True, "five_hour": {"remaining": 3}, "week": {"remaining": 60}}, None, ("unknown", 300)),  # no real reset is known
    (UNREADABLE, 60, ("unknown", 60)),
    (UNREADABLE, 10, ("unknown", 60)),
    (UNREADABLE, 0, ("unknown", 300)),  # the stated reset has passed
    (UNREADABLE, 9000, ("unknown", 300)),
    (UNREADABLE, None, ("unknown", 300)),
])
def test_the_usage_decides_about_the_block(world, usage: dict[str, Any], stated: int | None, expected: tuple[str, int | None]) -> None:
    from llm_tools.bridge_limit_notice import UsageLimitNotice
    from llm_tools.scheduler import SchedulerConfig, judge_usage_limit

    now = int(time.time())
    world.patch.setenv("LLM_USAGE_NOW_EPOCH", str(now))
    for window in ("five_hour", "week"):
        if "resets_at" in usage.get(window, {}):
            usage = {**usage, window: {**usage[window], "resets_at": now + usage[window]["resets_at"]}}
    world.usage(claude=usage)
    limit = judge_usage_limit(SchedulerConfig(provider="claude"), UsageLimitNotice("claude", "x", None, None if stated is None else now + stated))
    assert (limit.usage, limit.blocked_until - now if limit.blocked_until else None) == expected


def _as_member(world, mission_id: str, hooks: BridgeMissionHooks, providers: int) -> None:
    from llm_tools.bridge_shared_capacity import failure_limits

    world.store.create_group(group_id="g" * 32, name="g", at_once=3, expected=1, origin_cwd=str(world.tmp_path), origin_branch=None, created_at="2027-01-01T00:00:00+00:00")
    with world.store._transaction():
        world.store._join_group("g" * 32, mission_id, 1)
    for name in ("BASE", "MAX"):
        world.patch.delenv(f"LLM_TOOLS_FAILURE_BACKOFF_{name}", raising=False)
    hooks.max_provider_failures, hooks.hard_fail_limit = failure_limits(world.store, mission_id, providers)


def _stop_when_the_operator_is_needed(world, mission_id: str, hooks: BridgeMissionHooks) -> list[dict[str, Any]]:
    needed: list[dict[str, Any]] = []
    real = hooks.before_iteration

    def look() -> Any:
        if world.store.db.execute("SELECT status FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0] in {"BLOCKED", "FAILED"}:
            needed.append(status_snapshot(mission_id)["needs_you"])
            world.store.set_mission_status(mission_id, "STOPPING")
        return real()

    world.patch.setattr(hooks, "before_iteration", look)
    return needed


def test_a_group_member_gets_through_an_outage_of_130_seconds(world) -> None:
    tries = _simulated_clock(world)
    start = common.now_epoch()
    world.provider("claude", f'echo $LLM_USAGE_NOW_EPOCH >> {world.tmp_path / "times"}\n[ $LLM_USAGE_NOW_EPOCH -ge {start + 130} ] && exit 0\necho "API Error: 529 Overloaded"\nexit 1')
    mission_id, hooks = world.mission("claude")
    _as_member(world, mission_id, hooks, 1)
    needed = _stop_when_the_operator_is_needed(world, mission_id, hooks)
    assert world.run("claude", hooks) == 0 and not needed
    assert tries() == [0, 30, 90, 210]
    assert world.store.db.execute("SELECT status FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0] in {"VERIFYING", "COMPLETED"}


@pytest.mark.parametrize("providers", ["claude", "claude,codex"])
def test_a_permanent_failure_of_a_group_member_ends_for_the_operator_after_the_time_a_single_mission_tries(world, providers: str) -> None:
    tries = _simulated_clock(world)
    for name in ("claude", "codex"):
        world.provider(name, f'echo $LLM_USAGE_NOW_EPOCH >> {world.tmp_path / "times"}\necho "API Error: 529 Overloaded"\nexit 1')
    mission_id, hooks = world.mission(providers)
    count = len(providers.split(","))
    _as_member(world, mission_id, hooks, count)
    needed = _stop_when_the_operator_is_needed(world, mission_id, hooks)
    world.run(providers, hooks)
    assert needed and needed[0]["kind"] == "failed"
    retries = sum(int(delay) for delay in scheduler.SchedulerConfig.retry_delays.split(","))
    assert tries()[-1] >= retries == 840
    assert sorted(set(tries())) == [0, 30, 90, 210, 450, 930] and len(tries()) == 5 * count + 1


def test_a_broken_config_file_gives_a_member_the_default_limits(world, monkeypatch) -> None:
    """Status of a member reads the limits; a typing error in config.toml must not end it, nor the worker's replication."""
    from llm_tools import bridge_group_store, config
    from llm_tools.bridge_shared_capacity import failure_limits

    mission_id, _hooks = world.mission("claude")
    monkeypatch.setattr(bridge_group_store, "is_member", lambda _db, _mission: True)
    default = failure_limits(world.store, mission_id, 1)

    def broken() -> dict:
        raise SystemExit("config.toml: syntax error")

    monkeypatch.setattr(config, "load_config", broken)
    assert failure_limits(world.store, mission_id, 1) == default


def test_the_failure_limits_of_a_single_mission_stay(world) -> None:
    from llm_tools.bridge_shared_capacity import failure_limits

    mission_id, _hooks = world.mission("claude")
    assert failure_limits(world.store, mission_id, 1) == (2, 0)
    assert failure_limits(world.store, mission_id, 3) == (6, 0)
