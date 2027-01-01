"""The operator's start does not wait for usage data that cannot be read; later launches do."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_tools import scheduler
from llm_tools.bridge_event_text import _humanize_event
from llm_tools.bridge_runtime import BridgeMissionHooks
from llm_tools.bridge_store import BridgeStore


@pytest.fixture()
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home, bin_dir = tmp_path / "home", tmp_path / "bin"
    (home / ".claude").mkdir(parents=True)
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\n", encoding="utf-8")
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    credentials = home / ".claude" / ".credentials.json"
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "x"}}), encoding="utf-8")
    store = BridgeStore(tmp_path / "bridge.sqlite3")
    mission = store.create_mission("first", "objective", cwd=tmp_path, initial_prompt="work", config={"headless": True, "providers": "claude,codex"})
    store.set_mission_status(mission["id"], "RUNNING")
    hooks = BridgeMissionHooks(mission["id"], handle=None, headless=True, controller_logs=tmp_path / "controller.log")
    hooks.bind(store)
    hooks.operator_start = True
    waits: list[str] = []
    monkeypatch.setattr(hooks, "_should_interrupt_wait", lambda _task: True)  # a wait ends at once, and is recorded
    wait = hooks.on_wait
    monkeypatch.setattr(hooks, "on_wait", lambda selection, until: (waits.append(selection["decision"]["reason"]), wait(selection, until)))

    def launch(reason: str) -> tuple[bool, scheduler.SchedulerConfig]:
        decision = {"provider": "claude", "usable": False, "reason": reason, "windows": []}
        selection = {"provider": "claude", "route": "", "rotation_reason": "advanced-to-undetermined", "decision": decision, "decisions": [decision]}
        config = scheduler.SchedulerConfig(provider="claude", prompt_text="x", cwd=str(tmp_path))
        return hooks.before_launch(hooks.before_iteration(), selection, config, 1), config

    def choose(*reasons: str) -> str:
        """The provider the first pass takes when no usage is usable, with the reasons of claude and codex."""
        decisions = [{"provider": name, "usable": False, "reason": reason, "windows": []} for name, reason in zip(("claude", "codex"), reasons)]
        selection = {"index": 0, "provider": "claude", "route": "", "rotation_reason": "advanced-to-undetermined", "decision": decisions[0], "decisions": decisions}
        return str(hooks.apply_handoff_preference(selection)["provider"])

    def sign_in_codex() -> None:
        (bin_dir / "codex").write_text("#!/bin/sh\n", encoding="utf-8")
        (bin_dir / "codex").chmod(0o755)
        (home / ".codex").mkdir()
        (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "x"}}), encoding="utf-8")

    yield SimpleNamespace(launch=launch, choose=choose, sign_in_codex=sign_in_codex, mission=mission["id"], store=store, waits=waits, hooks=hooks, credentials=credentials, binary=bin_dir / "claude",
                          events=lambda: store.events(mission["id"]), patch=monkeypatch)
    store.close()


@pytest.mark.parametrize("reason", ["unavailable", "inconclusive-usage", "stale-usage", "network-error"])
def test_the_operators_start_launches_a_signed_in_provider_with_unknown_usage(start, reason: str) -> None:
    launched, config = start.launch(reason)
    assert launched is True and not start.waits
    assert config.unavailable_wait_done is True  # the scheduler does not wait either
    lines = [_humanize_event(event)[0] for event in start.events() if event["kind"] == "provider-usage-unknown"]
    assert lines == ["claude starts now, its usage is unknown (it could not be read)"]


@pytest.mark.parametrize("reason", ["not-authenticated", "missing-cli", "subscription-required", "credit-exhausted", "autonomy-abort"])
def test_a_known_reason_still_waits(start, reason: str) -> None:
    assert start.launch(reason)[0] is False
    assert start.waits == [reason]


def test_a_provider_that_is_not_signed_in_or_not_installed_waits(start) -> None:
    start.credentials.unlink()
    assert start.launch("unavailable")[0] is False
    start.hooks.operator_start = True
    start.patch.setenv("ANTHROPIC_API_KEY", "key")
    start.binary.unlink()
    assert start.launch("unavailable")[0] is False
    assert start.waits == ["unavailable"] * 2


def test_an_api_key_counts_as_signed_in(start) -> None:
    start.credentials.unlink()
    start.patch.setenv("ANTHROPIC_API_KEY", "key")
    assert start.launch("unavailable")[0] is True


def test_a_later_launch_waits_for_the_data(start) -> None:
    start.hooks.on_wait({"provider": "claude", "route": "", "rotation_reason": "all-unusable", "all_rate_limited": True,
                         "decision": {"usable": False, "reason": "rate-limited"}, "decisions": []}, None)
    assert start.launch("unavailable")[0] is False
    assert start.waits == ["rate-limited", "unavailable"]


def test_only_the_first_launch_of_the_operators_start_skips_the_wait(start) -> None:
    assert start.launch("unavailable")[0] is True
    operation = start.store.db.execute("SELECT id FROM operations WHERE mission_id=?", (start.mission,)).fetchone()[0]
    start.store.finish_operation(operation, exit_code=1)
    start.store.continue_task_after_provider_failure(operation, max_failures=8)
    assert start.launch("unavailable")[0] is False
    assert start.waits == ["unavailable"]


@pytest.mark.parametrize("reason", ["unavailable", "not-authenticated"])
def test_the_operators_start_takes_the_first_provider_that_is_signed_in(start, reason: str) -> None:
    start.credentials.unlink()
    assert start.choose(reason, "unavailable") == "claude"  # codex is not signed in either
    start.sign_in_codex()
    assert start.choose(reason, "unavailable") == "codex"
    assert start.choose(reason, "rate-limited") == "claude"
    start.hooks.operator_start = False
    assert start.choose(reason, "unavailable") == "claude"


def test_the_rotation_order_holds_when_the_first_provider_is_signed_in(start) -> None:
    start.sign_in_codex()
    assert start.choose("unavailable", "unavailable") == "claude"


def test_a_controller_start_is_the_operators_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from llm_tools import bridge_runtime

    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    with BridgeStore(tmp_path / "state" / "bridge.sqlite3") as store:
        mission = store.create_mission("first", "objective", cwd=tmp_path, initial_prompt="work", config={"headless": True, "providers": "claude"})
    seen: list[bool] = []

    def main(_argv, *, bridge_hooks) -> int:
        seen.append(bridge_hooks.operator_start)
        bridge_hooks.store.set_mission_status(mission["id"], "STOPPING")
        return 0

    monkeypatch.setattr(bridge_runtime.ralph_robin, "main", main)
    bridge_runtime.run_controller(mission["id"], headless=True)
    assert seen == [True]
