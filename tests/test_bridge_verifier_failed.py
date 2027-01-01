"""Finding 5 of the fresh-user audit: a failed verifier is visible wherever the operator decides about its task."""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path

import pytest

from llm_tools import bridge_missions, bridge_monitor
from llm_tools import bridge_remote
from llm_tools.bridge import dispatch_console_command, main
from llm_tools.bridge_console_commands import _approval_summary
from llm_tools.bridge_console_snapshot import _bounded_snapshot
from llm_tools.bridge_console_text import _needs_you_rows, _order_preview_lines, _status_strip
from llm_tools.bridge_runtime import run_configured_verifier
from llm_tools.bridge_status_bound import bound_status
from llm_tools.bridge_store import BridgeStore


@pytest.fixture()
def state(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "state"
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(directory))
    monkeypatch.setattr(bridge_missions, "station_live", lambda _mission_id: False)
    return directory


def _review(state: Path, cwd: Path, script: str) -> tuple[str, int]:
    """A mission whose one task finished its provider run and then its verifier."""
    with BridgeStore(state / "bridge.sqlite3") as store:
        mission = store.create_mission("m", "objective", cwd=cwd, initial_prompt="do it", config={"providers": "codex", "verifier": {"argv": ["sh", "-c", script]}})
        store.set_mission_status(mission["id"], "RUNNING")
        _run(store, str(mission["id"]), int(mission["initial_task_id"]), state)
        return str(mission["id"]), int(mission["initial_task_id"])


def _run(store: BridgeStore, mission_id: str, task_id: int, state: Path) -> None:
    operation = store.begin_operation(task_id, iteration=1, station="codex")
    store.mark_operation_running(operation, pane_id="%1", process_pid=4242, process_start="boot", route_id="codex", model="gpt")
    store.finish_operation(operation, exit_code=0, logs_path=None)
    runtime = state / "runtime" / f"mission-{mission_id}"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_configured_verifier(store, mission_id, task_id, runtime=runtime)


def _out(capsys, *argv: str) -> str:
    assert main(list(argv)) == 0, capsys.readouterr()
    return capsys.readouterr().out


def test_a_failed_verifier_is_named_in_every_command_with_a_command_that_prints_its_output(tmp_path, state, capsys) -> None:
    mission_id, _ = _review(state, tmp_path, "echo two tests failed; exit 3")
    for argv in (["status", "--mission", mission_id], ["task", "show", "--mission", mission_id, "--task", "1"], ["task", "list", "--mission", mission_id]):
        assert "verifier failed (exit 3)" in _out(capsys, *argv), argv
    printed = next(line for line in _out(capsys, "status", "--mission", mission_id).splitlines() if line.startswith("Verifier"))
    words = shlex.split(printed.split("its output: ", 1)[1])
    assert words[0] == "llm-bridge" and _out(capsys, *words[1:]) == "two tests failed\n"

    receipt = _out(capsys, "task", "approve", "--mission", mission_id, "--task", "1")
    assert receipt.startswith("Approved") and "the verifier had failed (exit 3)" in receipt
    words = shlex.split(receipt.split("its output: ", 1)[1])
    assert _out(capsys, *words[1:]) == "two tests failed\n"  # still readable after the approval
    assert "verifier failed" not in _out(capsys, "task", "list", "--mission", mission_id)


def test_the_console_names_the_failed_verifier_where_it_asks_for_the_decision(tmp_path, state) -> None:
    mission_id, _ = _review(state, tmp_path, "echo broken; exit 1")
    with BridgeStore(state / "bridge.sqlite3") as store:
        full = bridge_monitor.project_snapshot(store, mission_id)
    snapshot = _bounded_snapshot(full)
    task = snapshot["tasks"][0]
    command = "/task output --task 1 --verifier"
    assert any("verifier failed (exit 1)" in row and "/approve 1" in row for row in _needs_you_rows(snapshot))
    assert "verifier failed (exit 1)" in _status_strip(snapshot, 100)[0]
    assert any("Verifier failed (exit 1)" in line and command in line for line in _approval_summary(snapshot, ("number", "1")))
    assert any("exit 1" in value and command in value for _label, value, _role in _order_preview_lines(task, 100, 20))
    assert dispatch_console_command(mission_id, command[1:]) == "broken\n"
    assert bound_status(full)["tasks"][0]["verifier_failure"] == {"reason": "nonzero-exit", "exit_code": 1}


def test_a_new_run_or_a_pass_ends_the_notice(tmp_path, state, capsys) -> None:
    flag = tmp_path / "fixed"
    mission_id, task_id = _review(state, tmp_path, f"echo run; test -e {shlex.quote(str(flag))}")
    assert main(["task", "reject", "--mission", mission_id, "--task", "1", "--reason", "broken"]) == 0
    assert "verifier failed" not in _out(capsys, "task", "show", "--mission", mission_id, "--task", "1")
    flag.touch()
    with BridgeStore(state / "bridge.sqlite3") as store:
        _run(store, mission_id, task_id, state)
        assert store.get_task(task_id)["status"] == "COMPLETED"
    assert "verifier failed" not in _out(capsys, "task", "show", "--mission", mission_id, "--task", "1")
    result = json.loads(_out(capsys, "task", "output", "--mission", mission_id, "--task", "1", "--verifier", "--json"))
    assert result["exit_code"] == 0 and result["text"] == "run\n"


def test_a_task_without_a_verifier_run_says_so(tmp_path, state, capsys) -> None:
    with BridgeStore(state / "bridge.sqlite3") as store:
        mission_id = str(store.create_mission("m", "objective", cwd=tmp_path, initial_prompt="do it", config={"providers": "codex"})["id"])
    assert main(["task", "output", "--mission", mission_id, "--task", "1", "--verifier"]) == 3
    assert "no verifier has run for task 1" in capsys.readouterr().err


def test_the_remote_request_asks_for_the_verifier_output() -> None:
    args = argparse.Namespace(command="task", task_action="output", task=3, task_by_id=None, mission="m1", follow=False, verifier=True, json=False)
    request, _ = bridge_remote.request_for(args, "pi")
    assert request.operation == "task.output" and request.params == {"task_number": 3, "verifier": True}
