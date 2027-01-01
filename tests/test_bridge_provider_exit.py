"""A provider that exits: after a usage-limit notice another one takes over; usage decides about the block; a crash is retried, visibly."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from llm_tools import common, ralph_robin, routes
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
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["provider-error", "success"]
    assert spans == [1000, 2000, 3600, 3600]
    world.usage()
    world.provider("claude", "echo done")
    assert world.run("claude,codex", None) == 0
    assert routes.next_backoff_seconds("claude") == 1000  # a success ends the series


@pytest.mark.parametrize("usage", [READY, UNREADABLE])
def test_exits_that_usage_does_not_confirm_as_a_limit_end_the_run(world, usage: dict[str, Any]) -> None:
    world.patch.setenv("LLM_TOOLS_FAILURE_BACKOFF_BASE", "0")
    world.patch.setenv("LLM_TOOLS_LOCAL_BLOCK_BACKOFF", "5")
    world.patch.setattr(ralph_robin, "suspend_until_available", lambda *_a, **_k: routes.clear_local_block("claude") or True)
    world.patch.setattr(ralph_robin, "suspend_machine_until", lambda *_a, **_k: routes.clear_local_block("claude") or True)
    world.provider("claude", f'{world.after_launch(claude=usage)}echo "Session limit reached"\nexit 1')
    assert world.run("claude", None, "--max-unavailable-wait", "1") == 1
    assert len(world.launched()) == ralph_robin.HARD_FAIL_ABORT_STREAK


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
    assert status_snapshot(mission_id)["provider_blocks"] == [{"name": "claude", "reason": "rate-limited", "until_epoch": until}]
    assert main(["status", "--mission", mission_id]) == 0
    line = next(row for row in capsys.readouterr().out.splitlines() if row.startswith("Blocked"))
    command = f"llm-bridge rotation --mission {mission_id[:8]} --unblock claude"
    assert line in (f"Blocked     claude for {left} · usage limit · end it now with: {command}" for left in ("49m", "50m"))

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
