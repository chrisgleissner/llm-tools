"""A provider that exits: at its usage limit another provider takes over at once; a crash is retried, visibly."""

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
LIMIT = "Claude usage limit reached. Your limit will reset in 2 hours."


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
        return ralph_robin.main(
            ["--prompt", "objective", "--providers", providers, "--cwd", str(tmp_path), "--max-iterations", "1", "--headless",
             "--max-duration", "0", "--min-iteration-seconds", "0", "--poll-interval", "1", "--log-dir", str(tmp_path / "ralph-logs"),
             "--state-file", str(tmp_path / "ralph-state.json"), *extra],
            bridge_hooks=hooks,
        )

    yield SimpleNamespace(store=store, provider=provider, mission=mission, run=run, tmp_path=tmp_path, patch=monkeypatch,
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
    world.provider("claude", f"{shape}\nexit 1")
    world.provider("codex", "echo done")
    _no_long_wait(world)
    mission_id, hooks = world.mission("claude,codex")

    assert world.run("claude,codex", hooks) == 0

    assert world.launched() == ["claude", "codex"]
    block = routes.read_local_block("claude")
    assert block is not None and block["reason"] == "rate-limited"
    assert 7000 < block["blocked_until"] - time.time() <= 7201
    limit = _events(world, mission_id, "provider-usage-limit")
    assert len(limit) == 1 and limit[0]["data"]["provider"] == "claude" and limit[0]["data"]["reset_known"] is True
    assert [e["data"]["failure"]["class"] for e in _events(world, mission_id, "provider-result-diagnosed")] == ["capacity", "success"]
    texts = [_humanize_event(event)[0] for event in world.store.events(mission_id)]
    assert any("Provider stopped at its usage limit on task 1" in str(text) for text in texts)


def test_ralph_without_bridge_hands_over_at_once_too(world) -> None:
    world.provider("claude", f'echo "{LIMIT}"\nexit 1')
    world.provider("codex", "echo done")
    _no_long_wait(world)
    assert world.run("claude,codex", None) == 0
    assert world.launched() == ["claude", "codex"]
    assert routes.is_locally_blocked("claude")


def test_with_no_other_provider_the_reset_is_waited_for(world) -> None:
    world.provider("claude", f'echo "{LIMIT}"\nexit 1')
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
