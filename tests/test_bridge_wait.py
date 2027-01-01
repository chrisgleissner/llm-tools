"""``llm-bridge wait`` blocks until missions reach a condition, reading the store only."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from llm_tools import bridge, bridge_format, bridge_missions, bridge_wait
from llm_tools.bridge import main
from llm_tools.bridge_runtime import _process_start_token
from llm_tools.bridge_store import BridgeStore, MissionLock
from tests.conftest import scaled, wait_for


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
    mission = _mission(state)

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


def test_a_controller_seen_dead_once_is_not_reported(monkeypatch, state) -> None:
    """The status is read before the lock is probed, so a controller that just finished looks dead once."""
    looks = [bridge_wait.Observation("m", "n", "RUNNING", True, "start", controller_dead=True),
             bridge_wait.Observation("m", "n", "COMPLETED", False, "Done")]
    monkeypatch.setattr(bridge_wait, "observe", lambda mission_id: looks.pop(0) if len(looks) > 1 else looks[0])
    result = bridge_wait.wait_for_missions(["m"], bridge_wait.DEFAULT_CONDITIONS, timeout=0, sleep=lambda seconds: None)
    assert result.met and result.missions[0].matched == "finished"


def test_a_controller_dead_twice_is_reported_after_a_pause(monkeypatch, state) -> None:
    seen = bridge_wait.Observation("m", "n", "RUNNING", True, "start", controller_dead=True)
    monkeypatch.setattr(bridge_wait, "observe", lambda mission_id: seen)
    pauses: list[float] = []
    result = bridge_wait.wait_for_missions(["m"], bridge_wait.DEFAULT_CONDITIONS, timeout=0, sleep=pauses.append)
    assert result.met and pauses == [bridge_wait.CONFIRM_SECONDS]


def _identity() -> dict[str, object]:
    return {"pid": os.getpid(), "process_start": _process_start_token(os.getpid())}


def _lock(state: Path, mission: str) -> MissionLock:
    """This process as the mission's controller."""
    lock = MissionLock(state / "locks", mission)
    lock.acquire()
    lock.write_owner(_identity())
    return lock


def _verifying(state: Path) -> tuple[str, int]:
    """A mission with a verifier whose task has just left the provider run."""
    with BridgeStore(state / "bridge.sqlite3") as store:
        mission = store.create_mission("v", "objective", cwd=state.parent, initial_prompt="do it",
                                       config={"providers": "codex", "verifier": {"argv": ["true"]}})
        store.set_mission_status(mission["id"], "RUNNING")
        task = int(mission["initial_task_id"])
        store.record_runtime_event(mission["id"], "verifier-due", {"task_id": task, "controller": _identity()})
        operation = store.begin_operation(task, iteration=1, station="codex")
        store.finish_operation(operation, exit_code=0)
        return str(mission["id"]), task


def test_a_met_condition_does_not_keep_the_timeout_waiting(monkeypatch, state) -> None:
    seen = {"a": bridge_wait.Observation("a", "a", "RUNNING", True, "start", controller_dead=True),
            "b": bridge_wait.Observation("b", "b", "CREATED", False, "start")}
    monkeypatch.setattr(bridge_wait, "observe", seen.__getitem__)
    result, elapsed = _on_a_fake_clock(["a", "b"], ["running", "finished"], timeout=2)
    assert result.timed_out and elapsed <= 2 + bridge_wait.CONFIRM_SECONDS


def test_a_flapping_controller_gets_one_look_past_the_timeout(monkeypatch, state) -> None:
    looks = [True, False] * 50

    def observe(mission_id):
        return bridge_wait.Observation("a", "a", "RUNNING", looks[0], "start", controller_dead=looks.pop(0))

    monkeypatch.setattr(bridge_wait, "observe", observe)
    result, elapsed = _on_a_fake_clock(["a"], ["needs-you"], timeout=0)
    assert result.timed_out and elapsed <= bridge_wait.CONFIRM_SECONDS


def _on_a_fake_clock(missions, conditions, timeout):
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds
        assert now[0] < 60, "the timeout was ignored"

    result = bridge_wait.wait_for_missions(missions, conditions, timeout=timeout, clock=lambda: now[0], sleep=sleep)
    return result, now[0]


def test_no_approval_while_a_live_controller_verifies(state, capsys) -> None:
    mission, task = _verifying(state)
    lock = _lock(state, mission)
    try:
        assert bridge.status_snapshot(mission)["needs_you"] is None
        _run(capsys, mission, "--timeout", "0", code=124)
        assert main(["task", "approve", "--mission", mission, "--task", "1"]) == 4
        assert "verifier is still running" in capsys.readouterr().err
        with BridgeStore(state / "bridge.sqlite3") as store:
            store.record_runtime_event(mission, "verifier-done", {"task_id": task})
        assert bridge.status_snapshot(mission)["needs_you"]["kind"] == "approval"
        assert main(["task", "approve", "--mission", mission, "--task", "1"]) == 0
    finally:
        lock.release()


@pytest.mark.parametrize("controller_exits", [False, True])
def test_a_verifier_that_ends_during_a_status_read_is_not_offered_for_approval(state, monkeypatch, controller_exits) -> None:
    """The tasks and the verifier state come from one point in time."""
    from llm_tools import bridge_monitor

    mission, task = _verifying(state)
    lock = _lock(state, mission)
    project = bridge_monitor._project_snapshot

    def then_the_controller_finishes(*args, **kwargs):
        snapshot = project(*args, **kwargs)
        with BridgeStore(state / "bridge.sqlite3") as other:
            other.verify_task(task, evidence="passed", source="verifier")
            other.record_runtime_event(mission, "verifier-done", {"task_id": task})
        if controller_exits:
            lock.release()
        return snapshot

    monkeypatch.setattr(bridge_monitor, "_project_snapshot", then_the_controller_finishes)
    try:
        assert bridge.status_snapshot(mission)["needs_you"] is None
    finally:
        lock.release()


def test_a_dead_controller_does_not_lock_the_operator_out(state, capsys) -> None:
    mission, _ = _verifying(state)
    assert bridge.status_snapshot(mission)["needs_you"]["kind"] == "approval"
    assert main(["task", "approve", "--mission", mission, "--task", "1"]) == 0


@pytest.mark.parametrize("ending", ["returns", "stop --force", "kill", "kill and restart"])
def test_approval_during_a_real_verifier_run(state, capsys, tmp_path, monkeypatch, ending) -> None:
    """Refused while the verifier's own controller lives; every way out of that lets the operator approve."""
    for name, value in {
        "LLM_TOOLS_NO_INHIBIT": "1", "LLM_USAGE_NO_SERVICE": "1", "LLM_SCHEDULER_NO_ACTUAL_SUSPEND": "1",
        "HOME": str(tmp_path / "home"), "XDG_CACHE_HOME": str(tmp_path / "home" / ".cache"),
        "LLM_SCHEDULER_USAGE_JSON": json.dumps({"codex": {"available": True, "five_hour": {"remaining": 80, "resets_at": 4102444800},
                                                          "week": {"remaining": 60, "resets_at": 4102444800}}}),
    }.items():
        monkeypatch.setenv(name, value)
    folder = tmp_path / "work"
    folder.mkdir()
    release = tmp_path / "release"
    provider = tmp_path / "provider.py"
    provider.write_text("print('done')\n", encoding="utf-8")
    verifier = tmp_path / "verifier.py"
    verifier.write_text(
        "import json, os, time\n"
        f"deadline = time.time() + {scaled(60)}\n"
        f"while not os.path.exists({str(release)!r}) and time.time() < deadline: time.sleep(0.05)\n"
        "print(json.dumps({'passed': False, 'summary': 'bad'}))\n", encoding="utf-8")
    assert main(["mission", "create", "--cwd", str(folder), "--providers", "codex", "--prompt", "do it", "--mode", "headless",
                 "--verifier", shlex.join([sys.executable, str(verifier)]), "--command-template", shlex.join([sys.executable, str(provider)]), "--json"]) == 0
    mission = json.loads(capsys.readouterr().out)["mission"]["id"]
    def start() -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-m", "llm_tools.bridge", "start", "--mission", mission, "--mode", "headless"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def owner() -> int:
        return int(MissionLock.read_owner(state / "locks", mission).get("pid") or 0)

    controllers = [start()]

    def status() -> str:
        with BridgeStore(state / "bridge.sqlite3", readonly=True) as store:
            return str(store.list_tasks(mission)[0]["status"])

    try:
        wait_for(lambda: status() == "VERIFYING", timeout=scaled(30), interval=0.05, message="the task never reached the verifier")
        _run(capsys, mission, "--timeout", "0", code=124)
        assert main(["task", "approve", "--mission", mission, "--task", "1"]) == 4
        if ending == "returns":
            release.touch()
        elif ending == "stop --force":
            assert main(["stop", "--mission", mission, "--force"]) == 0
        else:
            killed = owner()
            os.kill(killed, signal.SIGKILL)
            wait_for(lambda: owner() == 0, timeout=scaled(30), interval=0.05, message="the controller kept its lock")
            if ending == "kill and restart":
                controllers.append(start())
                wait_for(lambda: owner() not in (0, killed), timeout=scaled(30), interval=0.05, message="no new controller")
        capsys.readouterr()
        if ending != "stop --force":
            [entry] = json.loads(_run(capsys, mission, "--timeout", str(scaled(30)), "--json"))["missions"]
            assert entry["matched"] == "needs-you"
        assert status() == "VERIFYING"
        assert main(["task", "approve", "--mission", mission, "--task", "1"]) == 0
    finally:
        release.touch()
        main(["stop", "--mission", mission, "--force"])
        for controller in controllers:
            controller.wait(timeout=scaled(30))


def test_approval_of_a_task_that_is_not_in_review_is_refused_until_it_is(state, capsys) -> None:
    with BridgeStore(state / "bridge.sqlite3") as store:
        mission = store.create_mission("n", "objective", cwd=state.parent, initial_prompt="do it")
        task = int(mission["initial_task_id"])
    approve = ["task", "approve", "--mission", mission["id"], "--task", "1"]
    assert main(approve) == 4 and "not awaiting verification" in capsys.readouterr().err
    with BridgeStore(state / "bridge.sqlite3") as store:
        store.set_mission_status(mission["id"], "RUNNING")
        operation = store.begin_operation(task, iteration=1, station="codex")
        store.finish_operation(operation, exit_code=0)
    assert main(approve) == 0


def test_a_reviewed_task_cannot_reach_the_other_approval_refusals(state, capsys) -> None:
    """``verify_task`` also refuses a pending amendment and an unfinished prerequisite; neither can arise in review."""
    mission, task = _verifying(state)
    with BridgeStore(state / "bridge.sqlite3") as store:
        store.add_task(mission, "first")
    assert main(["task", "dependencies", "--mission", mission, "--task", "1", "--add", "2"]) == 4
    with BridgeStore(state / "bridge.sqlite3") as store:
        store.amend_task(task, prompt="new text")
        amended = store.get_task(task)
    assert amended["pending"] == {} and amended["status"] == "READY"
