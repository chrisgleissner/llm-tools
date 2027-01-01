"""``--setup``: one command that prepares a new worktree before the first provider run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llm_tools import bridge_commands as commands
from llm_tools import bridge_remote as remote
from llm_tools.bridge import _build_parser
from llm_tools.bridge_groups import _wrap
from llm_tools.bridge_store import BridgeStore, store_path

from .conftest import wait_for
from .test_bridge_groups import _free, _git, _run, world  # noqa: F401 - the fixture


def _create(world, capsys, setup: str, *extra: str) -> str:
    code, out, err = _run(capsys, "mission", "create", "--prompt", "Do it", "--isolate", "worktree", "--setup", setup,
                          "--verifier", "test -f prepared", "--command-template", str(world.provider), *extra, "--json")
    assert code == 0, err + out
    return json.loads(out)["mission"]["id"]


def _mission(mission_id: str) -> dict:
    with BridgeStore(store_path()) as store:
        return store.get_mission(mission_id)


def _operations(mission_id: str) -> int:
    with BridgeStore(store_path()) as store:
        return int(store.db.execute("SELECT COUNT(*) FROM operations WHERE mission_id=?", (mission_id,)).fetchone()[0])


def _log(mission_id: str) -> str:
    return (store_path().parent / "runtime" / f"mission-{mission_id}" / "setup.log").read_text(encoding="utf-8")


def test_setup_runs_in_the_worktree_once_and_its_output_is_kept(world, capsys) -> None:
    runs = world.tmp / "runs"
    mission_id = _create(world, capsys, f"sh -c 'echo prepared-now; echo x >> {runs}; touch prepared; git rev-parse --show-toplevel'")
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "COMPLETED", timeout=60, message="the mission finishes")
    assert "prepared-now" in _log(mission_id) and _mission(mission_id)["worktree_path"] in _log(mission_id)
    wait_for(lambda: _free(mission_id), timeout=60, message="the controller exits")
    assert _run(capsys, "task", "add", "--mission", mission_id, "--prompt", "more")[0] == 0  # reopens the completed mission
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _operations(mission_id) == 2 and _mission(mission_id)["status"] == "COMPLETED", timeout=60, message="the second task finishes")
    assert runs.read_text(encoding="utf-8") == "x\n"


@pytest.mark.parametrize("command, extra, outcome", [
    ("sh -c 'echo broken; exit 7'", (), "exit status 7"),
    ("sh -c 'echo broken; sleep 30'", ("--setup-timeout", "0.5"), "timed out after 0.5 s"),
    ("no-such-program-for-setup", (), "could not start"),
])
def test_a_failed_setup_holds_the_mission_without_a_provider_run(world, capsys, command, extra, outcome) -> None:
    mission_id = _create(world, capsys, command, *extra)
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "PAUSED", timeout=30, message="the mission is held")
    config = _mission(mission_id)["config"]
    assert config["hold_reason"] == "setup-failed" and outcome in config["hold_detail"] and "setup.log" in config["hold_detail"]
    assert _operations(mission_id) == 0 and _log(mission_id)
    code, out, _ = _run(capsys, "status", "--mission", mission_id)
    assert code == 0 and "setup-failed" in out and f"llm-bridge resume --mission {mission_id[:8]}" in out


def test_resume_after_a_failed_setup_runs_it_again(world, capsys) -> None:
    mission_id = _create(world, capsys, f"sh -c 'test -e {world.tmp}/fixed && touch prepared'")
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "PAUSED", timeout=30, message="the mission is held")
    (world.tmp / "fixed").touch()
    assert _run(capsys, "resume", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "COMPLETED", timeout=60, message="the mission finishes")


def test_group_create_passes_setup_to_every_member(world, capsys) -> None:
    code, out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true", "--setup", "npm ci", "--json")
    assert code == 0, err
    for member in json.loads(out)["members"]:
        assert _mission(member["mission"])["config"]["setup"] == {"argv": ["npm", "ci"], "timeout_seconds": 600.0}


@pytest.mark.parametrize("argv, fragment", [
    (["--setup", "npm ci"], "add --isolate worktree"),
    (["--isolate", "worktree", "--setup", "sh -c 'unclosed"], "cannot be split"),
    (["--isolate", "worktree", "--setup", "  "], "needs a command"),
    (["--isolate", "worktree", "--setup-timeout", "5"], "needs --setup"),
    (["--isolate", "worktree", "--setup", "true", "--setup-timeout", "0"], "between 0 and 3600"),
])
def test_setup_options_are_checked(world, capsys, argv, fragment) -> None:
    code, _out, err = _run(capsys, "mission", "create", "--prompt", "x", *argv)
    assert code == 2 and fragment in err


def test_setup_is_not_accepted_from_remote_or_mcp(world, capsys) -> None:
    from llm_tools.bridge_mcp import tools

    with pytest.raises(commands.CommandFailure):
        commands.dispatch(commands.CommandRequest("mission.create", {"prompt": "x", "cwd": str(world.repo), "setup": "true"}))
    assert "setup" not in json.dumps(tools(True, True), default=str)
    request, _ = remote.request_for(_build_parser().parse_args(["mission", "create", "--prompt", "x", "--cwd", ".", "--setup", "true"]), "w1")
    assert request.params["unsupported_options"] == ["--setup"]


def test_setup_never_runs_without_the_option(world, capsys) -> None:
    mission_id = _create(world, capsys, "true")
    assert _mission(mission_id)["config"]["setup"]["argv"] == ["true"]
    assert not Path(store_path().parent / "runtime" / f"mission-{mission_id}" / "setup.log").exists()


# -- review findings -----------------------------------------------------------------------------


def test_f3_ignored_setup_files_do_not_keep_a_merged_worktree(world, capsys) -> None:
    (world.repo / ".gitignore").write_text("node_modules/\nprepared\n", encoding="utf-8")
    _git(world.repo, "add", ".gitignore")
    _git(world.repo, "commit", "-q", "-m", "ignore")
    mission_id = _create(world, capsys, "sh -c 'mkdir node_modules; touch node_modules/x prepared'")
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "COMPLETED", timeout=60, message="the mission finishes")
    wait_for(lambda: _free(mission_id), timeout=60, message="the controller exits")
    worktree = Path(_mission(mission_id)["worktree_path"])
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-q", "-m", "work")
    code, _out, err = _run(capsys, "mission", "delete", mission_id, "--yes")
    assert code == 4 and "not merged" in err, err
    _git(world.repo, "merge", "-q", _mission(mission_id)["branch"])
    (worktree / "mine.txt").write_text("x", encoding="utf-8")
    assert _run(capsys, "mission", "delete", mission_id, "--yes")[0] == 4
    (worktree / "mine.txt").unlink()
    code, out, err = _run(capsys, "mission", "delete", mission_id, "--yes")
    assert code == 0 and not worktree.exists(), out + err


def test_f3_commands_are_not_wrapped() -> None:
    command = "git -C /a/rather/long/path/to/a/worktree/of/some/repository worktree remove --force /another/long/path"
    text = _wrap(f"the branch is not merged. Discard it with: {command}; or keep it", "     ")
    assert any(command in line for line in text.splitlines())


def test_f5_mission_set_changes_a_wrong_setup(world, capsys) -> None:
    mission_id = _create(world, capsys, "no-such-program-for-setup")
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "PAUSED", timeout=30, message="the mission is held")
    assert f"llm-bridge mission set --mission {mission_id[:8]} --setup" in _run(capsys, "status", "--mission", mission_id)[1]
    code, out, err = _run(capsys, "mission", "set", "--mission", mission_id, "--setup", "touch prepared")
    assert code == 0, out + err
    assert _run(capsys, "resume", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "COMPLETED", timeout=60, message="the mission finishes")
    request = _build_parser().parse_args(["mission", "set", "--mission", "x", "--setup", "true"])
    with pytest.raises(ValueError, match="--setup"):
        remote.request_for(request, "w1")


@pytest.mark.parametrize("command", ["touch a && touch b", "npm ci || true", "cd x; make", "make | tee log", "make > log"])
def test_f6_shell_operators_are_refused(world, capsys, command) -> None:
    code, _out, err = _run(capsys, "mission", "create", "--prompt", "x", "--isolate", "worktree", "--setup", command)
    assert code == 2 and "sh -c '...'" in err


def test_f7_a_running_setup_is_shown_and_stop_ends_its_tree(world, capsys) -> None:
    child = world.tmp / "child"
    mission_id = _create(world, capsys, f"sh -c 'setsid sleep 60 & echo $! > {child}; wait'")
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: child.exists() and child.read_text().strip(), timeout=30, message="the setup runs")
    assert "setting up · " in _run(capsys, "status", "--mission", mission_id)[1]
    assert _run(capsys, "stop", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "STOPPED", timeout=20, message="stop does not wait for the setup")
    wait_for(lambda: _gone(int(child.read_text())), timeout=10, message="the child in its own session is gone")


def _gone(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def test_f12_the_events_name_only_the_program_and_export_says_what_it_leaves_out(world, capsys) -> None:
    mission_id = _create(world, capsys, "sh -c 'exit 1' --token=s3cret")
    assert _run(capsys, "start", "--mission", mission_id)[0] == 0
    wait_for(lambda: _mission(mission_id)["status"] == "PAUSED", timeout=30, message="the mission is held")
    with BridgeStore(store_path()) as store:
        events = [row[0] for row in store.db.execute("SELECT data_json FROM events WHERE mission_id=? AND kind IN ('setup-failed','mission-held')",
                                                     (mission_id,))]
    assert len(events) == 2 and "s3cret" not in "".join(events)
    code, _out, err = _run(capsys, "mission", "export", "--mission", mission_id, "--template", "-")
    assert code == 0 and "--setup" in err
