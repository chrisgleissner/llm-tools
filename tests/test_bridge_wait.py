"""``llm-bridge wait`` blocks until missions reach a condition, reading the store only."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from llm_tools import bridge, bridge_format, bridge_missions, bridge_wait
from llm_tools.bridge import main
from llm_tools.bridge_store import BridgeStore
from tests.conftest import scaled


@pytest.fixture()
def state(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "state"
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(directory))
    monkeypatch.setenv("LLM_TOOLS_CONFIG", str(tmp_path / "no-config.toml"))
    monkeypatch.setattr(bridge_missions, "station_live", lambda _mission_id: False)
    return directory


def _mission(state: Path, *statuses: str, name: str = "m") -> str:
    with BridgeStore(state / "bridge.sqlite3") as store:
        mission = store.create_mission(name, "objective", cwd=state.parent, initial_prompt="do it", config={"providers": "codex"})
        for status in statuses:
            store.set_mission_status(mission["id"], status)
        return str(mission["id"])


def _set(state: Path, mission_id: str, status: str) -> None:
    with BridgeStore(state / "bridge.sqlite3") as store:
        store.set_mission_status(mission_id, status)


def _run(capsys, *argv: str, code: int = 0) -> str:
    assert main(["wait", *argv]) == code
    return capsys.readouterr().out


def test_a_condition_already_true_returns_at_once(state, capsys) -> None:
    mission = _mission(state, "CANCELLED", name="done")
    value = json.loads(_run(capsys, mission[:8], "--json"))
    assert value["met"] is True and value["timed_out"] is False
    assert value["conditions"] == ["needs-you", "finished"]
    [entry] = value["missions"]
    assert (entry["mission"], entry["name"], entry["status"], entry["matched"]) == (mission, "done", "CANCELLED", "finished")
    assert entry["next_step"].startswith("Cancelled")


def test_failed_is_reported_as_needs_you_with_the_status_hint(state, capsys) -> None:
    mission = _mission(state, "RUNNING", "FAILED")
    [entry] = json.loads(_run(capsys, mission, "--json"))["missions"]
    assert entry["matched"] == "needs-you"
    assert entry["next_step"] == bridge_format.operator_attention(bridge.status_snapshot(mission))["message"]


def test_timeout_exits_124_and_reports_the_unmet_mission(state, capsys) -> None:
    mission = _mission(state)
    value = json.loads(_run(capsys, mission, "--timeout", "0", "--json", code=124))
    assert value["met"] is False and value["timed_out"] is True
    assert value["missions"][0]["matched"] is None and value["missions"][0]["status"] == "CREATED"
    assert "llm-bridge start" in value["missions"][0]["next_step"]


def test_text_output_is_one_line_per_mission(state, capsys) -> None:
    mission = _mission(state, "CANCELLED")
    out = _run(capsys, mission)
    assert out.splitlines() == [out.strip()]
    assert mission[:8] in out and "CANCELLED" in out and "finished" in out


def test_all_missions_by_default_and_any_returns_on_the_first(state, capsys) -> None:
    done, open_one = _mission(state, "CANCELLED"), _mission(state)
    _run(capsys, done, open_one, "--timeout", "0", code=124)
    value = json.loads(_run(capsys, done, open_one, "--any", "--timeout", "0", "--json"))
    assert [entry["matched"] for entry in value["missions"]] == ["finished", None]


def test_wakes_when_another_process_commits_a_change(state, capsys) -> None:
    mission = _mission(state, "RUNNING")
    timer = threading.Timer(0.5, _set, (state, mission, "PAUSED"))
    timer.start()
    try:
        value = json.loads(_run(capsys, mission, "--for", "paused", "--timeout", str(scaled(20)), "--json"))
    finally:
        timer.join()
    assert value["missions"][0]["matched"] == "paused"


def test_an_unchanged_database_is_not_re_read(state, monkeypatch) -> None:
    mission = _mission(state)
    reads = []
    real = bridge_wait.observe
    monkeypatch.setattr(bridge_wait, "observe", lambda mission_id: reads.append(mission_id) or real(mission_id))
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    result = bridge_wait.wait_for_missions([mission], ("finished",), timeout=5.0, clock=lambda: clock[0], sleep=sleep)
    assert result.timed_out and len(reads) == 1


def test_waiting_writes_nothing(state, capsys) -> None:
    mission = _mission(state, "RUNNING")

    def fingerprint() -> list[tuple[str, int]]:
        with BridgeStore(state / "bridge.sqlite3", readonly=True) as store:
            return [(table, store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in ("missions", "tasks", "events", "commands")]

    before, files = fingerprint(), sorted(path.name for path in state.rglob("*"))
    _run(capsys, mission, "--timeout", "0.3", code=124)
    assert fingerprint() == before
    assert [name for name in sorted(path.name for path in state.rglob("*")) if name not in files and not name.startswith("bridge.sqlite3-")] == []


@pytest.mark.parametrize("argv", [["--for", "idle"], ["--for", ""], ["--timeout", "-1"], ["--timeout", "nan"]])
def test_bad_arguments_are_usage_errors(state, argv) -> None:
    mission = _mission(state)
    assert main(["wait", mission, *argv]) == 2


def test_unknown_mission_is_exit_3(state, capsys) -> None:
    _mission(state)
    assert main(["wait", "ffffffff", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "mission-not-found"


def test_console_refuses_to_block_on_wait(state) -> None:
    mission = _mission(state)
    assert str(bridge.dispatch_console_command(mission, "/wait " + mission)).startswith("error:")


def test_a_managed_provider_session_may_not_wait(state, monkeypatch) -> None:
    mission = _mission(state)
    monkeypatch.setenv(bridge.MANAGED_ENV, "1")
    assert main(["wait", mission, "--timeout", "0"]) == 2


def test_real_process_returns_when_the_state_changes(state) -> None:
    mission = _mission(state, "RUNNING")
    process = subprocess.Popen(
        [sys.executable, "-m", "llm_tools.bridge", "wait", mission, "--for", "finished", "--timeout", str(scaled(60)), "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        time.sleep(0.5)
        _set(state, mission, "CANCELLED")
        out, err = process.communicate(timeout=scaled(60))
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert process.returncode == 0, err
    assert json.loads(out)["missions"][0]["matched"] == "finished"


def _hold(state: Path, reason: str) -> str:
    mission = _mission(state, "RUNNING")
    with BridgeStore(state / "bridge.sqlite3") as store:
        store.hold_mission(mission, {"hold_reason": reason, "hold_detail": "detail"})
    return mission


@pytest.mark.parametrize("reason", ["pr-failed", "pr-feedback-limit", "budget-exhausted", "push-failed"])
def test_a_mission_bridge_holds_needs_you_and_is_notified_once(state, capsys, reason: str) -> None:
    from llm_tools import bridge_notify

    mission = _hold(state, reason)
    [entry] = json.loads(_run(capsys, mission, "--timeout", "0", "--json"))["missions"]
    assert entry["matched"] == "needs-you"
    assert entry["next_step"].startswith(f"Held        {reason}".replace("        ", " "))
    with BridgeStore(state / "bridge.sqlite3", readonly=True) as store:
        assert len(bridge_notify.occurrences(store, mission, bridge.status_snapshot(mission))) == 1


@pytest.mark.parametrize("status", ["RUNNING", "STOPPING"])
def test_a_dead_controller_needs_you(state, capsys, status: str) -> None:
    mission = _mission(state, *dict.fromkeys(("RUNNING", status)))
    [entry] = json.loads(_run(capsys, mission, "--timeout", "0", "--json"))["missions"]
    assert entry["matched"] == "needs-you"
    assert f"llm-bridge start --mission {mission[:8]}" in entry["next_step"]


def test_a_mission_the_operator_paused_is_left_alone(state, capsys) -> None:
    mission = _mission(state, "RUNNING", "PAUSED")
    _run(capsys, mission, "--timeout", "0", code=124)
