"""Groups of missions: create, start, the shared limit on provider runs, status, stop, delete and ``--setup``.

Repositories, Bridge state and the runtime directory are throw-away ones; providers are a shell script passed as
``--command-template``; capacity is injected. Crash tests use a real ``SIGKILL``.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_tools import bridge, bridge_github, bridge_group_store, bridge_groups, bridge_isolation
from llm_tools.bridge import main
from llm_tools.bridge_store import SCHEMA_VERSION, BridgeStore, MissionLock, default_state_dir, store_path

from .conftest import scaled, wait_for

ROOT = Path(__file__).resolve().parents[1]
PLAN = "# Release\nShared rule.\n\n## alpha\nDo alpha.\n```\n## not a heading\n```\n\n## beta\nDo beta.\n\n## gamma\nDo gamma.\n"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    for name in ("HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    for name, value in (("LLM_USAGE_NO_SERVICE", "1"), ("LLM_TOOLS_NO_INHIBIT", "1"), ("LLM_BRIDGE_NO_SIGNIN_CHECK", "1"),
                        ("LLM_SCHEDULER_NO_ACTUAL_SUSPEND", "1"), ("LLM_USAGE_DISABLE_COPILOT", "1")):
        monkeypatch.setenv(name, value)
    window = {"remaining": 90, "resets_at": int(time.time()) + 7200}
    usage = {"available": True, "five_hour": window, "week": {**window, "resets_at": int(time.time()) + 300000}}
    monkeypatch.setenv("LLM_SCHEDULER_USAGE_JSON", json.dumps({"codex": usage, "claude": usage}))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.invalid")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "first")
    monkeypatch.chdir(repo)
    plan = tmp_path / "plan.md"
    plan.write_text(PLAN, encoding="utf-8")
    hold = tmp_path / "hold"  # while it exists the provider keeps running
    provider = tmp_path / "provider"
    provider.write_text(
        f"#!/bin/sh\ntrap '' HUP PIPE\necho working\nwhile [ -e {hold} ]; do sleep 0.1; done\necho done > work-$LLM_BRIDGE_MISSION_ID.txt\necho done\n",
        encoding="utf-8")
    provider.chmod(0o755)
    world = type("World", (), {})()
    world.repo, world.plan, world.hold, world.provider, world.tmp = repo, plan, hold, provider, tmp_path
    yield world
    hold.unlink(missing_ok=True)
    _stop_everything()


def _stop_everything() -> None:
    if not store_path().exists():
        return
    with BridgeStore(store_path()) as store:
        ids = [str(row[0]) for row in store.db.execute("SELECT id FROM missions")]
    for mission_id in ids:
        main(["stop", "--mission", mission_id, "--force"])


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def _create(world, capsys, *extra: str, plan: str | None = None) -> dict:
    if plan is not None:
        world.plan.write_text(plan, encoding="utf-8")
    code, out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true",
                          "--command-template", str(world.provider), "--json", *extra)
    assert code == 0, err + out
    return json.loads(out)


def _status(capsys, group_id: str) -> dict:
    code, out, err = _run(capsys, "group", "status", group_id, "--json")
    assert code == 0, err + out
    return json.loads(out)


def _active() -> list[dict]:
    with BridgeStore(store_path()) as store:
        return [dict(row) for row in store.db.execute("SELECT * FROM operations WHERE status IN ('INTENT','PREPARED','RUNNING')")]


def _missions() -> list[str]:
    if not store_path().exists():
        return []
    with BridgeStore(store_path()) as store:
        return [str(row[0]) for row in store.db.execute("SELECT id FROM missions")]


def _nothing_remains(world) -> None:
    assert _missions() == []
    if store_path().exists():
        with BridgeStore(store_path()) as store:
            assert bridge_group_store.groups(store.db) == []
    assert _git(world.repo, "branch", "--list", "bridge/*") == ""
    assert _git(world.repo, "worktree", "list").count("\n") == 0


# -- create --------------------------------------------------------------------------------------


def test_create_saves_one_isolated_mission_per_heading_and_starts_nothing(world, capsys) -> None:
    value = _create(world, capsys)
    assert value["group"]["at_once"] == 3 and value["group"]["state"] == "stopped" and value["group"]["expected"] == 3
    assert [m["name"] for m in value["members"]] == ["alpha", "beta", "gamma"]
    assert len({m["branch"] for m in value["members"]}) == 3
    with BridgeStore(store_path()) as store:
        first = store.get_mission(value["members"][0]["mission"])
    assert "Shared rule." in first["objective"] and "## not a heading" in first["objective"]
    assert first["config"]["commit"] == "per-task" and first["status"] == "CREATED" and _active() == []
    code, out, _ = _run(capsys, "mission", "list", "--json")
    assert code == 0 and {m["group"]["position"] for m in json.loads(out)["missions"]} == {1, 2, 3}


def test_issue_list_names_each_mission_after_its_issue(world, capsys, monkeypatch) -> None:
    monkeypatch.setattr(bridge_github, "fetch_issue", _issue)
    code, out, err = _run(capsys, "group", "create", "--issue", "12,13,14", "--verifier", "true")
    assert code == 0, err
    assert "3 missions · 3 at once" in out and "Next  llm-bridge group start " in out
    assert "Bridge commits each task on its mission's own branch" in " ".join(out.split()) and max(map(len, out.splitlines())) <= 80
    code, out, _ = _run(capsys, "group", "status")
    assert "not started" in out and "Issue 12" in out and max(map(len, out.splitlines())) <= 80


def test_group_create_help_says_that_it_commits(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["group", "create", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "a group always commits per task" in text and "none (default)" not in text


def _issue(ref, cwd, explicit_repo=None):
    if str(ref) == "99":
        raise bridge_github.GithubError("cannot read issue acme/widget#99: gh: Could not resolve to an issue")
    return {"repo": "acme/widget", "number": int(ref), "url": f"https://github.com/acme/widget/issues/{ref}", "title": f"Thing {ref}", "body": "Body"}


def test_t2_an_unreadable_issue_leaves_nothing(world, capsys, monkeypatch) -> None:
    monkeypatch.setattr(bridge_github, "fetch_issue", _issue)
    code, _out, err = _run(capsys, "group", "create", "--issue", "12,99,14", "--verifier", "true")
    assert code == 1 and "#99" in err and "nothing was created" in err
    _nothing_remains(world)


def test_t2_a_dirty_tree_leaves_nothing(world, capsys) -> None:
    (world.repo / "new.txt").write_text("x", encoding="utf-8")
    code, _out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code == 4 and "uncommitted changes" in err
    _nothing_remains(world)


def test_t2_a_later_error_removes_the_members_already_created(world, capsys, monkeypatch) -> None:
    real, calls = bridge_isolation.prepare, []

    def prepare(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            raise bridge_isolation.IsolationError("git could not create the worktree: disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(bridge_isolation, "prepare", prepare)
    code, _out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code == 4 and "disk full" in err
    _nothing_remains(world)


@pytest.mark.parametrize("argv, fragment", [
    (["--verifier", "true"], "exactly one of --issue"),
    (["--issue", "1,2"], "needs a verifier"),
    (["--issue", "1", "--verifier", "true"], "a group needs 2 to 8"),
    (["--issue", "1,2,3,4,5,6,7,8,9", "--verifier", "true"], "a group needs 2 to 8"),
    (["--issue", "1,2", "--verifier", "true", "--at-once", "9"], "--at-once must be from 1 to 8"),
    (["--issue", "1,2", "--verifier", "true", "--commit", "none"], "cannot be merged"),
    (["--issue", "1,2", "--verifier", "true", "--isolate", "none"], "its own worktree"),
    (["--issue", "1,2", "--verifier", "true", "--push", "per-mission"], "config remote.pushDefault"),
])
def test_create_refuses_bad_options_with_the_next_step(world, capsys, argv, fragment) -> None:
    code, _out, err = _run(capsys, "group", "create", *argv)
    assert code == 2 and fragment in err and "Traceback" not in err
    _nothing_remains(world)


def test_verifier_after_two_dashes_and_budget_note(world, capsys) -> None:
    code, out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--budget-runs", "4", "--", "true")
    assert code == 0, err
    assert "Budgets apply to each mission" in out and "3 times that" in out


def test_unknown_group_is_exit_3(world, capsys) -> None:
    code, _out, err = _run(capsys, "group", "status", "deadbeef")
    assert code == 3 and "llm-bridge group create" in err
    code, _out, err = _run(capsys, "group", "status")
    assert code == 3 and "no group in this repository" in err
    value = _create(world, capsys)
    code, _out, err = _run(capsys, "group", "status", "0000000000")
    assert code == 3 and value["group"]["id"][:8] in err


# -- T3: create killed ---------------------------------------------------------------------------


def test_t3_create_killed_after_two_members(world, capsys) -> None:
    program = (
        "import os, signal, sys\n"
        "from llm_tools import bridge\n"
        "real, calls = bridge._create_mission_with_task, []\n"
        "def create(*args):\n"
        "    calls.append(1)\n"
        "    if len(calls) == 3:\n"
        "        os.kill(os.getpid(), signal.SIGKILL)\n"
        "    return real(*args)\n"
        "bridge._create_mission_with_task = create\n"
        "bridge.main(sys.argv[1:])\n"
    )
    done = subprocess.run([sys.executable, "-c", program, "group", "create", "--file", str(world.plan), "--verifier", "true"],
                          cwd=world.repo, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, timeout=scaled(60), check=False)
    assert done.returncode == -signal.SIGKILL
    code, out, _ = _run(capsys, "group", "status")
    short = out.split()[1]
    assert code == 0 and "2 of 3 created" in out and f"llm-bridge group delete {short}" in out
    code, _out, err = _run(capsys, "group", "start", short)
    assert code == 4 and "2 of 3 created" in err and f"llm-bridge group delete {short}" in err
    assert _active() == []
    code, out, err = _run(capsys, "group", "delete", short, "--yes")
    assert code == 0, out + err
    _nothing_remains(world)


# -- the limit -----------------------------------------------------------------------------------


def _runnable(value: dict) -> list[tuple[str, int]]:
    """Every member RUNNING in the store, with its task: the state right before a launch."""
    found = []
    with BridgeStore(store_path()) as store:
        for member in value["members"]:
            store.set_mission_status(member["mission"], "RUNNING")
            found.append((member["mission"], int(store.db.execute("SELECT id FROM tasks WHERE mission_id=?", (member["mission"],)).fetchone()[0])))
    return found


_RACER = """
import os, sys, time
from pathlib import Path
from llm_tools import bridge_group_store
from llm_tools.bridge_store import BridgeStore, store_path
real = BridgeStore._take_group_place
def slow(*args):
    answer = real(*args)
    time.sleep(0.2)  # widens the window between counting and writing
    return answer
BridgeStore._take_group_place = slow
with BridgeStore(store_path()) as store:
    print("ready", flush=True)
    while not Path(sys.argv[2]).exists():
        time.sleep(0.01)
    try:
        store.begin_operation(int(sys.argv[1]), iteration=1, station="codex")
        print("admitted")
    except bridge_group_store.GroupFull:
        print("full")
"""


def test_t4_eight_processes_never_exceed_a_limit_of_two(world, capsys) -> None:
    plan = "".join(f"## m{n}\nwork\n" for n in range(8))
    members = _runnable(_create(world, capsys, "--at-once", "2", plan=plan))
    go = world.tmp / "go"
    racers = [subprocess.Popen([sys.executable, "-c", _RACER, str(task), str(go)], env={**os.environ, "PYTHONPATH": str(ROOT)},
                               stdout=subprocess.PIPE, text=True) for _mission, task in members]
    try:
        for racer in racers:
            assert racer.stdout.readline().strip() == "ready"
        go.touch()
        answers = [racer.communicate(timeout=scaled(60))[0].strip() for racer in racers]
    finally:
        for racer in racers:
            racer.kill()
            racer.wait()
    assert sorted(answers) == ["admitted"] * 2 + ["full"] * 6
    assert len(_active()) == 2


def test_t12_the_member_that_waits_gets_the_next_place_before_a_member_with_more_tasks(world, capsys) -> None:
    (busy, busy_task), (waiter, waiter_task), *_ = _runnable(_create(world, capsys, "--at-once", "1"))
    with BridgeStore(store_path()) as store:
        second = int(store.add_task(busy, "more work"))
        first = store.begin_operation(busy_task, iteration=1, station="codex")
        with pytest.raises(bridge_group_store.GroupFull):
            store.begin_operation(waiter_task, iteration=1, station="codex")
        store.db.execute("UPDATE operations SET status='EXITED' WHERE id=?", (first,))
        with pytest.raises(bridge_group_store.GroupFull):  # the place is free, but someone waited longer
            store.begin_operation(second, iteration=2, station="codex")
        assert store.begin_operation(waiter_task, iteration=1, station="codex")


def test_a_waiter_that_pauses_or_loses_its_controller_blocks_nobody(world, capsys) -> None:
    (a, a_task), (b, b_task), (c, c_task) = _runnable(_create(world, capsys, "--at-once", "1"))
    with BridgeStore(store_path()) as store:
        first = store.begin_operation(a_task, iteration=1, station="codex")
        with pytest.raises(bridge_group_store.GroupFull):
            store.begin_operation(b_task, iteration=1, station="codex")
        store.db.execute("UPDATE operations SET status='EXITED' WHERE id=?", (first,))
        gone, absent = bridge_group_store.stale(store, c)
        assert b in absent  # no controller holds b's lock
        assert bridge_group_store.place_free(store.db, c, gone, absent)
        assert not bridge_group_store.place_free(store.db, c, gone, ())
        store.set_mission_status(b, "PAUSED")
        assert store.begin_operation(c_task, iteration=1, station="codex")


def test_t6_blocked_failed_and_paused_members_use_no_place(world, capsys) -> None:
    (a, _), (b, _), (c, c_task) = _runnable(_create(world, capsys, "--at-once", "1"))
    with BridgeStore(store_path()) as store:
        store.set_mission_status(a, "PAUSED")
        store.set_mission_status(b, "FAILED")
        assert store.begin_operation(c_task, iteration=1, station="codex")


def test_t18_the_schema_version_is_unchanged_and_the_tables_are_part_of_it(world, capsys) -> None:
    code, _out, err = _run(capsys, "mission", "create", "--prompt", "x")
    assert code == 0, err
    def facts():
        db = sqlite3.connect(store_path())
        try:
            return db.execute("PRAGMA user_version").fetchone()[0], {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
    version, tables = facts()
    assert version == SCHEMA_VERSION == 11 and {"mission_groups", "mission_group_members"} <= tables
    _create(world, capsys)
    version, tables = facts()
    assert version == 11 and {"mission_groups", "mission_group_members"} <= tables


# -- real controllers ----------------------------------------------------------------------------


def _wait_cli(capsys, group_id: str, *extra: str) -> int:
    return _run(capsys, "wait", "--group", group_id, "--timeout", str(scaled(90)), *extra)[0]


def test_t1_start_runs_at_most_at_once_providers_and_every_member_finishes(world, capsys) -> None:
    value = _create(world, capsys, "--at-once", "2")
    group_id = value["group"]["id"]
    world.hold.touch()
    code, out, err = _run(capsys, "group", "start", group_id)
    assert code == 0, out + err
    assert out.count("started") == 4
    wait_for(lambda: len(_active()) == 2, timeout=30, message="two providers run")
    wait_for(lambda: _status(capsys, group_id)["counts"]["waiting"] == 1, timeout=30, message="the third waits for a place")
    status = _status(capsys, group_id)
    assert status["group"]["state"] == "running" and status["counts"]["running"] == 2
    assert [m["waiting_for"] for m in status["members"]].count("place") == 1
    code, out, _ = _run(capsys, "group", "status", group_id)
    assert "waiting for a place (2 at once)" in out and max(map(len, out.splitlines())) <= 80
    code, out, _ = _run(capsys, "group", "start", group_id)  # T7: a second start is not an error
    assert code == 0 and out.count("already running") == 3
    peak = []
    world.hold.unlink()
    wait_for(lambda: peak.append(len(_active())) or _status(capsys, group_id)["group"]["state"] == "finished", timeout=90, interval=0.05,
             message="the group finishes")
    assert max(peak) <= 2 and _wait_cli(capsys, group_id) == 0
    code, out, _ = _run(capsys, "group", "status", group_id)
    assert "3 of 3 passed the verifier" in out and f"llm-bridge group merge {group_id[:8]}" in out


def test_t5_a_killed_controller_keeps_its_place_while_its_provider_lives(world, capsys) -> None:
    value = _create(world, capsys, "--at-once", "1", plan="## alpha\na\n## beta\nb\n")
    group_id = value["group"]["id"]
    world.hold.touch()
    assert _run(capsys, "group", "start", group_id)[0] == 0
    operation = wait_for(lambda: next((op for op in _active() if op["process_pid"]), None), timeout=30, message="a provider runs")
    owner, other = operation["mission_id"], next(m["mission"] for m in value["members"] if m["mission"] != operation["mission_id"])
    lock = default_state_dir() / "locks" / f"mission-{owner}.lock"
    controller = int(json.loads(lock.read_text(encoding="utf-8"))["pid"])
    os.kill(controller, signal.SIGKILL)
    try:
        wait_for(lambda: _free(owner), timeout=10, message="the controller is gone")
        time.sleep(2.5)  # the waiter looks once a second
        os.kill(int(operation["process_pid"]), 0)  # the provider is still there
        assert [op["mission_id"] for op in _active()] == [owner]
        status = _status(capsys, group_id)
        assert status["group"]["state"] == "needs-you"
        assert "llm-bridge start" in next(m for m in status["members"] if m["mission"] == owner)["needs_you"]
    finally:
        world.hold.unlink()
    wait_for(lambda: any(op["mission_id"] == other for op in _active()) or _mission_status(other) == "COMPLETED",
             timeout=30, message="the place is free after the provider ended")


def _free(mission_id: str) -> bool:
    lock = MissionLock(default_state_dir() / "locks", mission_id)
    try:
        lock.acquire()
    except BlockingIOError:
        return False
    lock.release()
    return True


def _mission_status(mission_id: str) -> str:
    with BridgeStore(store_path()) as store:
        return str(store.get_mission(mission_id)["status"])


def test_t7_stop_can_be_repeated_and_start_continues_after_it(world, capsys) -> None:
    value = _create(world, capsys, "--at-once", "2")
    group_id = value["group"]["id"]
    world.hold.touch()
    assert _run(capsys, "group", "start", group_id)[0] == 0
    wait_for(lambda: len(_active()) == 2, timeout=30, message="two providers run")
    assert _run(capsys, "stop", "--mission", value["members"][0]["mission"])[0] == 0  # an interrupted group stop
    for _ in range(2):
        code, out, err = _run(capsys, "group", "stop", group_id)
        assert code == 0, out + err
    world.hold.unlink()
    wait_for(lambda: all(_free(m["mission"]) for m in value["members"]), timeout=60, message="the controllers exit")
    assert _active() == []
    code, out, err = _run(capsys, "group", "start", group_id)  # also the state after a reboot: no controller anywhere
    assert code == 0, out + err
    assert out.count("started") == 4
    wait_for(lambda: all(m["status"] in {"RUNNING", "COMPLETED"} for m in _status(capsys, group_id)["members"]), timeout=30,
             message="every member goes on")


def test_t8_one_member_that_cannot_start_does_not_stop_the_others(world, capsys) -> None:
    value = _create(world, capsys)
    group_id = value["group"]["id"]
    with BridgeStore(store_path()) as store:
        broken = store.get_mission(value["members"][1]["mission"])
    _git(world.repo, "worktree", "remove", "--force", broken["worktree_path"])
    code, out, err = _run(capsys, "group", "start", group_id)
    assert code == 1, out + err
    assert "2 of 3 started" in out and "failed" in out and "beta" in out and "Traceback" not in out + err
    states = {m["name"]: m["status"] for m in _status(capsys, group_id)["members"]}
    assert states["beta"] != "COMPLETED"
    wait_for(lambda: _mission_status(value["members"][2]["mission"]) == "COMPLETED", timeout=60, message="the others finish")


def test_t17_delete_keeps_the_unmerged_member_and_names_it(world, capsys) -> None:
    value = _create(world, capsys)
    group_id = value["group"]["id"]
    with BridgeStore(store_path()) as store:
        kept = store.get_mission(value["members"][1]["mission"])
    worktree = Path(kept["worktree_path"])
    (worktree / "work.txt").write_text("x", encoding="utf-8")
    _git(worktree, "add", "work.txt")
    _git(worktree, "commit", "-q", "-m", "work")
    code, _out, err = _run(capsys, "group", "delete", group_id)
    assert code == 2 and "--yes" in err and len(_missions()) == 3
    code, out, err = _run(capsys, "group", "delete", group_id, "--yes")
    assert code == 4, out + err
    assert kept["branch"] in out and "kept" in out and f"llm-bridge group delete {group_id[:8]}" in out
    assert _missions() == [kept["id"]] and worktree.is_dir()
    assert _status(capsys, group_id)["group"]["expected"] == 1
    _git(world.repo, "merge", "-q", kept["branch"])
    assert _run(capsys, "group", "delete", group_id, "--yes")[0] == 0
    assert _missions() == []


def test_deleting_the_last_member_removes_the_group_and_cancel_skips_finished(world, capsys) -> None:
    value = _create(world, capsys, plan="## alpha\na\n## beta\nb\n")
    group_id = value["group"]["id"]
    with BridgeStore(store_path()) as store:
        store.set_mission_status(value["members"][0]["mission"], "CANCELLED")
    code, out, err = _run(capsys, "group", "cancel", group_id, "--yes")
    assert code == 0, out + err
    assert "already finished" in out and "cancelled" in out
    for member in value["members"]:
        assert _run(capsys, "mission", "delete", member["mission"], "--yes")[0] == 0
    assert _run(capsys, "group", "status", group_id)[0] == 3


@pytest.mark.parametrize("ends", [True, False])
def test_delete_after_cancel_waits_for_the_controller_to_end(world, capsys, monkeypatch, ends) -> None:
    value = _create(world, capsys, plan="## alpha\na\n## beta\nb\n")
    group_id = value["group"]["id"]
    assert _run(capsys, "group", "cancel", group_id, "--yes")[0] == 0
    asked: list[str] = []

    def running(mission_id: str) -> bool:
        asked.append(mission_id)
        return not ends or len(asked) < 3

    monkeypatch.setattr(bridge_groups, "controller_running", running)
    if not ends:
        monkeypatch.setattr(bridge_groups, "_EXIT_WAIT_SECONDS", 0)
    code, out, err = _run(capsys, "group", "delete", group_id, "--yes")
    if ends:
        assert code == 0 and len(asked) >= 3, out + err
    else:
        text = " ".join(out.split())
        assert code == 4 and "it is cancelled, but its controller has not ended yet" in text and f"llm-bridge group delete {group_id[:8]}" in text
        assert "still running" not in text and "group stop" not in text


def _no_identity(world, monkeypatch) -> None:
    for name in ("user.name", "user.email"):
        _git(world.repo, "config", "--unset", name)
    _git(world.repo, "config", "user.useConfigOnly", "true")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


_IDENTITY_COMMANDS = ('git config --global user.name "Your Name"', "git config --global user.email you@example.com")


def test_create_without_a_git_identity_is_refused_and_leaves_nothing(world, capsys, monkeypatch) -> None:
    _no_identity(world, monkeypatch)
    code, _out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code == 4 and all(command in err for command in _IDENTITY_COMMANDS)
    _nothing_remains(world)


def test_start_without_a_git_identity_starts_no_member(world, capsys, monkeypatch) -> None:
    value = _create(world, capsys)
    _no_identity(world, monkeypatch)
    code, _out, err = _run(capsys, "group", "start", value["group"]["id"])
    assert code == 4 and all(command in err for command in _IDENTITY_COMMANDS) and _active() == []
    with BridgeStore(store_path()) as store:
        assert {store.get_mission(member["mission"])["status"] for member in value["members"]} == {"CREATED"}


def test_a_managed_provider_may_read_group_status_only(world, capsys, monkeypatch) -> None:
    group_id = _create(world, capsys)["group"]["id"]
    monkeypatch.setenv("LLM_BRIDGE_MANAGED", "1")
    assert _run(capsys, "group", "status", group_id)[0] == 0
    for action in ("start", "stop", "cancel", "delete"):
        code, _out, err = _run(capsys, "group", action, group_id)
        assert code == 2 and "needs the operator" in err


def test_wait_refuses_missions_with_a_group_and_a_folder_without_a_mission(world, capsys) -> None:
    code, _out, err = _run(capsys, "wait", "abcdef12", "--group", "abcdef12")
    assert code == 2 and "--group" in err
    assert _run(capsys, "wait")[0] == 3
    assert bridge.package_version()


# -- review findings -----------------------------------------------------------------------------


def _controller_pid(mission_id: str) -> int:
    lock = default_state_dir() / "locks" / f"mission-{mission_id}.lock"
    return int(json.loads(lock.read_text(encoding="utf-8"))["pid"])


def test_f1_a_waiter_without_a_runnable_task_gives_up_its_turn(world, capsys) -> None:
    value = _create(world, capsys, "--at-once", "1")
    group_id, ids = value["group"]["id"], [m["mission"] for m in value["members"]]
    world.hold.touch()
    assert _run(capsys, "group", "start", group_id)[0] == 0
    owner = wait_for(lambda: next((op["mission_id"] for op in _active() if op["process_pid"]), None), timeout=30, message="a provider runs")
    waiter, third = [i for i in ids if i != owner]

    def waiting() -> set[str]:
        with BridgeStore(store_path()) as store:
            return {str(r[0]) for r in store.db.execute("SELECT mission_id FROM mission_group_members WHERE waiting_since IS NOT NULL")}

    wait_for(lambda: waiting() == {waiter, third}, timeout=30, message="both wait")
    with BridgeStore(store_path()) as store:
        oldest = str(store.db.execute("SELECT mission_id FROM mission_group_members WHERE waiting_since IS NOT NULL "
                                      "ORDER BY waiting_since,position LIMIT 1").fetchone()[0])
    other = third if oldest == waiter else waiter
    assert _run(capsys, "status", "--mission", oldest)[1].count("for a place in group") == 1
    os.kill(_controller_pid(oldest), signal.SIGKILL)
    wait_for(lambda: _free(oldest), timeout=10, message="the controller is gone")
    assert _run(capsys, "task", "pause", "--mission", oldest, "1")[0] == 0
    assert _run(capsys, "group", "start", group_id)[0] == 0  # the controller is back and has nothing to run
    world.hold.unlink()
    wait_for(lambda: _mission_status(other) == "COMPLETED", timeout=40, message="the member behind it still gets a place")


def test_f2_start_after_stop_never_claims_to_start_a_stopping_member(world, capsys) -> None:
    value = _create(world, capsys, "--at-once", "2")
    group_id = value["group"]["id"]
    world.hold.touch()
    assert _run(capsys, "group", "start", group_id)[0] == 0
    wait_for(lambda: len(_active()) == 2, timeout=30, message="two providers run")
    code, out, err = _run(capsys, "group", "stop", group_id)
    assert code == 0 and out.startswith(f"Group {group_id[:8]}: stopping"), out + err
    advice = next(line for line in out.splitlines() if line.startswith("Next  llm-bridge wait"))
    assert advice.endswith("--for stopped,finished,failed,created,paused")  # a member may fail while stopping
    code, out, _ = _run(capsys, "group", "status", group_id)
    assert "· stopping ·" in out and "no controller" not in out and advice.strip() in out
    code, out, _ = _run(capsys, "group", "start", group_id)
    assert code == 1 and "still stopping" in out and "already running" not in out
    world.hold.unlink()
    argv = advice.split()[2:]
    assert _run(capsys, *argv, "--timeout", str(scaled(60)))[0] == 0
    code, out, err = _run(capsys, "group", "start", group_id)
    assert code == 0 and "already running" not in out and out.count("started") + out.count("already finished") == 4, out + err


def test_f2_start_of_a_stopping_member_without_a_controller_really_starts_it(world, capsys) -> None:
    value = _create(world, capsys, plan="## alpha\na\n## beta\nb\n")
    first = value["members"][0]["mission"]
    with BridgeStore(store_path()) as store:
        store.set_mission_status(first, "RUNNING")
        store.set_mission_status(first, "STOPPING")
    code, out, err = _run(capsys, "group", "start", value["group"]["id"])
    assert code == 0, out + err
    wait_for(lambda: _mission_status(first) == "COMPLETED", timeout=60, message="it was started, not only stopped")


_KILLED = """
import os, signal, sys
from llm_tools import bridge, bridge_isolation
real = bridge_isolation._git
def git(directory, *args, **kwargs):
    done = real(directory, *args, **kwargs)
    if args[:2] == ("worktree", "add"):
        os.kill(os.getpid(), signal.SIGKILL)
    return done
bridge_isolation._git = git
bridge.main(sys.argv[1:])
"""


def _killed_in_worktree_add(world, *argv: str) -> None:
    done = subprocess.run([sys.executable, "-c", _KILLED, *argv], cwd=world.repo, env={**os.environ, "PYTHONPATH": str(ROOT)},
                          capture_output=True, timeout=scaled(60), check=False)
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert _git(world.repo, "branch", "--list", "bridge/*")


def test_f4_group_delete_removes_what_a_killed_worktree_add_left(world, capsys) -> None:
    _killed_in_worktree_add(world, "group", "create", "--file", str(world.plan), "--verifier", "true")
    short = _run(capsys, "group", "status")[1].split()[1]
    code, out, err = _run(capsys, "group", "delete", short, "--yes")
    assert code == 0, out + err
    _nothing_remains(world)


def test_f4_mission_delete_removes_it_and_keeps_what_holds_work(world, capsys) -> None:
    _killed_in_worktree_add(world, "mission", "create", "--prompt", "x", "--isolate", "worktree")
    branch = _git(world.repo, "branch", "--list", "bridge/*").split()[-1]
    path = next((default_state_dir() / "worktrees").glob("*/README.md")).parent
    (path / "notes.txt").write_text("mine", encoding="utf-8")
    code, out, err = _run(capsys, "mission", "delete", branch[-8:], "--yes")
    assert code == 4 and "notes.txt" in out + err and (path / "notes.txt").exists()
    (path / "notes.txt").unlink()
    code, out, err = _run(capsys, "mission", "delete", branch[-8:], "--yes")
    assert code == 0, out + err
    _nothing_remains(world)


@pytest.mark.parametrize("body", [
    "```npm test``` runs it\n",
    "```\n```python\n## c inside\n```\n",
    "    ```\n",
    "~~~ `x`\n## c inside\n~~~\n",
])
def test_f8_fences_follow_commonmark_and_create_lists_the_members(world, capsys, body) -> None:
    world.plan.write_text(f"## alpha\n{body}\n## beta\nb\n", encoding="utf-8")
    code, out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code == 0, err + out
    assert "2 missions" in out and "  alpha" in out and "  beta" in out and "c inside" not in out


def test_f9_messages_name_a_step_that_works(world, capsys) -> None:
    code, _out, err = _run(capsys, "group", "create", "--issue", "12", "13", "--verifier", "true")
    assert code == 2 and "--issue 12,13" in err
    (world.repo / "new.txt").write_text("x", encoding="utf-8")
    code, _out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code == 4 and "--isolate" not in err
    (world.repo / "new.txt").unlink()
    group_id = _create(world, capsys)["group"]["id"]
    assert f"llm-bridge group status {group_id[:8]}" in _run(capsys, "group", "status", "0000000000")[2]
    world.hold.touch()
    assert _run(capsys, "group", "start", group_id)[0] == 0
    code, out, _ = _run(capsys, "group", "delete", group_id, "--yes")
    assert code == 4 and out.count("llm-bridge stop") == 0 and f"llm-bridge group stop {group_id[:8]}" in out


def test_f10_a_database_error_during_create_is_reported_and_cleans_up(world, capsys, monkeypatch) -> None:
    real, calls = bridge._create_mission_with_task, []

    def create(*args):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database or disk is full")
        return real(*args)

    monkeypatch.setattr(bridge, "_create_mission_with_task", create)
    code, _out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code != 0 and "disk is full" in err and "Traceback" not in err
    _nothing_remains(world)


def test_f11_dead_members_are_waited_for_once(world, capsys, monkeypatch) -> None:
    from llm_tools import bridge_groups

    value = _create(world, capsys)
    _runnable(value)  # RUNNING without a controller
    naps: list[float] = []
    monkeypatch.setattr(bridge_groups.time, "sleep", naps.append)
    assert _run(capsys, "group", "status", value["group"]["id"])[0] == 0
    assert naps.count(1.0) == 1


def test_f13_start_says_how_to_release_a_run_without_a_process(world, capsys) -> None:
    value = _create(world, capsys, "--command-template", str(world.provider), plan="## alpha\na\n## beta\nb\n")
    (first, task), _ = _runnable(value)
    with BridgeStore(store_path()) as store:
        operation = store.begin_operation(task, iteration=1, station="codex")
        store.db.execute("UPDATE operations SET status='RUNNING' WHERE id=?", (operation,))
    code, out, _ = _run(capsys, "group", "start", value["group"]["id"])
    assert code == 1 and f"llm-bridge stop --force --mission {first[:8]}" in out


def test_f14_a_group_that_was_complete_starts_after_a_member_vanished(world, capsys) -> None:
    value = _create(world, capsys)
    with BridgeStore(store_path()) as store:  # what an older llm-bridge does: it knows nothing of groups
        store.db.execute("PRAGMA foreign_keys=ON")
        store.db.execute("DELETE FROM missions WHERE id=?", (value["members"][0]["mission"],))
    code, out, err = _run(capsys, "group", "start", value["group"]["id"])
    assert code == 0, out + err


def test_s4_ctrl_c_after_the_group_was_saved_says_that_it_exists(world, capsys, monkeypatch) -> None:
    from llm_tools import bridge_groups

    def interrupted(_group_id):
        raise KeyboardInterrupt

    monkeypatch.setattr(bridge_groups, "report", interrupted)
    code, _out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", "true")
    assert code == 130 and "nothing was created" not in err and "llm-bridge group status " in err


def test_s4_a_kept_leftover_is_named_once_with_both_commands(world, capsys) -> None:
    _killed_in_worktree_add(world, "mission", "create", "--prompt", "x", "--isolate", "worktree")
    path = next((default_state_dir() / "worktrees").glob("*/README.md")).parent
    (path / "notes.txt").write_text("mine", encoding="utf-8")
    errors = []
    for _ in range(2):
        code, out, err = _run(capsys, "mission", "create", "--prompt", "y", "--json")
        assert code == 0, err
        code, _out, err = _run(capsys, "mission", "delete", json.loads(out)["mission"]["id"], "--yes")
        assert code == 0, err
        errors.append(err)
    assert "worktree remove" in errors[0] and "branch -D bridge/" in errors[0] and "interrupted create" not in errors[1]
