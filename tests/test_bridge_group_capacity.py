"""Capacity rules for missions that run at once: a low provider, a shared limit, a common reset, and suspend.

Real controllers and processes with throw-away state; the provider is a shell script, capacity is injected, and no
test suspends the host.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_tools import bridge_group_store, bridge_power, bridge_runtime, common
from llm_tools.bridge_store import BridgeStore, controller_running, store_path

from .conftest import scaled, wait_for
from .test_bridge_groups import ROOT, _active, _create, _run, _status, _wait_cli, world  # noqa: F401  (fixture)

BOTH = ("--providers", "claude,codex")


def _usage(left: float, *, reset: int | None = None, week: float = 90) -> dict:
    now = int(time.time())
    return {"available": True, "five_hour": {"remaining": left, "resets_at": reset or now + 7200}, "week": {"remaining": week, "resets_at": now + 300000}}


@pytest.fixture()
def capacity(world, monkeypatch):  # noqa: F811
    """``capacity(claude=..., codex=...)`` changes what every controller reads from now on."""
    path = world.tmp / "usage.json"

    def write(**providers: dict) -> None:
        temporary = path.with_suffix(".new")
        temporary.write_text(json.dumps(providers), encoding="utf-8")
        os.replace(temporary, path)

    monkeypatch.setenv("LLM_SCHEDULER_USAGE_JSON_FILE", str(path))
    world.capacity = write
    world.launches = world.tmp / "launches"
    world.launches.write_text("", encoding="utf-8")
    world.provider.write_text(
        f"#!/bin/sh\ntrap '' HUP PIPE\necho $LLM_BRIDGE_PROVIDER >> {world.launches}\necho working\nwhile [ -e {world.hold} ]; do sleep 0.1; done\n"
        "echo done > work-$LLM_BRIDGE_MISSION_ID.txt\n", encoding="utf-8")
    return world


def _stations() -> list[str]:
    return sorted(str(operation["station"]) for operation in _active())


def _plan(members: int) -> str:
    return "".join(f"## m{index}\nDo it.\n" for index in range(members))


def _finish(world, capsys, group_id: str, most: int, low: str = "") -> None:  # noqa: F811
    """Let the providers end and watch the limits until every member is done."""
    world.hold.unlink(missing_ok=True)
    seen: list[list[str]] = []
    wait_for(lambda: seen.append(_stations()) or _status(capsys, group_id)["group"]["state"] == "finished", timeout=90, interval=0.05, message="the group finishes")
    assert max(map(len, seen)) <= most
    assert not low or max(stations.count(low) for stations in seen) <= 1


# -- rule 3: a provider that is low is used by one run ---------------------------------------------


def test_t9_one_member_uses_the_low_provider_and_the_others_the_next_one(capacity, capsys) -> None:
    capacity.capacity(claude=_usage(6), codex=_usage(90))
    capacity.hold.touch()
    group_id = _create(capacity, capsys, *BOTH)["group"]["id"]
    assert _run(capsys, "group", "start", group_id)[0] == 0
    wait_for(lambda: len(_active()) == 3, timeout=45, message="three providers run")
    assert _stations() == ["claude", "codex", "codex"]
    _finish(capacity, capsys, group_id, 3, low="claude")


def test_a_low_provider_without_an_alternative_is_waited_for_and_named(capacity, capsys) -> None:
    capacity.capacity(claude=_usage(6))
    capacity.hold.touch()
    group_id = _create(capacity, capsys, "--providers", "claude")["group"]["id"]
    assert _run(capsys, "group", "start", group_id)[0] == 0
    wait_for(lambda: _status(capsys, group_id)["counts"] == {"running": 1, "waiting": 2, "needs_you": 0, "finished": 0}, timeout=45, message="two members wait")
    status = _status(capsys, group_id)
    assert sorted(str(member["waiting_for"]) for member in status["members"]) == ["None", "provider", "provider"]
    assert _stations() == ["claude"]
    out = _run(capsys, "group", "status", group_id)[1]
    assert out.count("claude is low and in use") == 2 and max(map(len, out.splitlines())) <= 80
    waiting = next(member["mission"] for member in status["members"] if member["waiting_for"])
    assert "claude is low and in use by another mission" in _run(capsys, "status", "--mission", waiting)[1]
    _finish(capacity, capsys, group_id, 1, low="claude")


def _single(world, capsys, name: str, *extra: str) -> str:  # noqa: F811
    code, out, err = _run(capsys, "mission", "create", "--isolate", "worktree", "--name", name, "--prompt", "x", "--verifier", "true", "--command-template",
                          str(world.provider), *extra, "--json")
    assert code == 0, out + err
    mission = json.loads(out)
    mission_id = str(mission.get("id") or mission["mission"]["id"])
    assert _run(capsys, "start", "--mission", mission_id, "--mode", "background", "--json")[0] == 0
    return mission_id


def _events(mission_id: str, kind: str) -> int:
    with BridgeStore(store_path(), readonly=True) as store:
        return int(store.db.execute("SELECT COUNT(*) FROM events WHERE mission_id=? AND kind=?", (mission_id, kind)).fetchone()[0])


def test_single_missions_keep_their_selection(capacity, capsys) -> None:
    capacity.capacity(claude=_usage(6), codex=_usage(90))
    capacity.hold.touch()
    for name in ("one", "two"):
        _single(capacity, capsys, name, *BOTH)
    wait_for(lambda: len(_active()) == 2, timeout=45, message="two providers run")
    assert _stations() == ["claude", "claude"]


_RACER = """
import sys, time
from llm_tools import bridge_group_store as groups
from llm_tools.bridge_store import BridgeStore
path, task, go = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
with BridgeStore(path) as store:
    time.sleep(max(0, go - time.time()))
    try:
        store.begin_operation(task, iteration=1, station="claude", rivals={"claude"})
        print("started")
    except groups.ProviderBusy:
        print("busy")
"""


def test_race_eight_processes_want_the_same_low_provider_and_one_gets_it(capacity, capsys) -> None:
    capacity.capacity(claude=_usage(6))
    members = [member["mission"] for member in _create(capacity, capsys, "--at-once", "8", plan=_plan(8))["members"]]
    with BridgeStore(store_path()) as store:
        store.db.execute("UPDATE missions SET status='RUNNING'")
        store.db.commit()
        tasks = [store.ready_tasks(member, limit=1)[0]["id"] for member in members]
    go = str(time.time() + scaled(1.5))
    racers = [subprocess.Popen([sys.executable, "-c", _RACER, str(store_path()), str(task), go], cwd=ROOT, stdout=subprocess.PIPE, text=True) for task in tasks]
    answers = sorted(racer.communicate(timeout=scaled(60))[0].strip() for racer in racers)
    assert answers == ["busy"] * 7 + ["started"]
    assert len(_active()) == 1


def test_low_is_under_20_percent_of_any_window_that_has_not_ended() -> None:
    from llm_tools.bridge_shared_capacity import is_low

    now = common.now_epoch()

    def decision(*windows: tuple[float | None, int | None]) -> dict:
        return {"usable": True, "windows": [{"remaining": left, "reset_epoch": reset} for left, reset in windows]}

    assert is_low(decision((90, now + 9), (19.9, now + 99)))
    assert not is_low(decision((20, now + 9), (90, None)))
    assert not is_low(decision((3, now - 1), (None, None)))


# -- rule 4: a limit found by one member holds for all ------------------------------------------------


@pytest.mark.parametrize("text", ["Claude AI usage limit reached", 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}'], ids=["notice", "429"])
def test_t10_a_limit_of_one_member_keeps_claude_from_every_other(capacity, capsys, text) -> None:
    capacity.capacity(claude=_usage(90), codex=_usage(90, week=40))
    marker = capacity.tmp / "limited"
    capacity.provider.write_text(
        f"#!/bin/sh\necho $LLM_BRIDGE_PROVIDER >> {capacity.launches}\nif [ $LLM_BRIDGE_PROVIDER = claude ]; then\n"
        f"  echo '{json.dumps({'codex': _usage(90, week=40), 'claude': {'available': False, 'reason': 'network-error'}})}' > {capacity.tmp}/usage.json\n"
        f"  touch {marker}\n  echo '{text}'\n  exit 1\nfi\nwhile [ -e {capacity.hold} ]; do sleep 0.1; done\n", encoding="utf-8")
    capacity.hold.touch()
    group_id = _create(capacity, capsys, *BOTH, "--at-once", "1")["group"]["id"]
    assert _run(capsys, "group", "start", group_id)[0] == 0
    block = Path(os.environ["XDG_CACHE_HOME"]) / "llm-tools" / "routes" / "blocks" / "claude.json"
    wait_for(block.exists, timeout=45, message="the limit is recorded for the machine")
    assert marker.exists() and json.loads(block.read_text(encoding="utf-8"))["blocked_until"] > time.time() + 200
    capacity.capacity(claude=_usage(90), codex=_usage(90, week=40))  # the usage data lags behind the limit
    _finish(capacity, capsys, group_id, 1)
    assert capacity.launches.read_text(encoding="utf-8").split() == ["claude", "codex", "codex", "codex"]


# -- rule 5: a common reset ------------------------------------------------------------------------------


def test_t11_after_a_common_reset_only_at_once_members_start(capacity, capsys) -> None:
    reset = int(time.time()) + int(scaled(8))
    capacity.capacity(claude=_usage(0, reset=reset), codex=_usage(0, reset=reset))
    capacity.hold.touch()
    group_id = _create(capacity, capsys, *BOTH, "--at-once", "2", plan=_plan(5))["group"]["id"]
    assert _run(capsys, "group", "start", group_id)[0] == 0
    wait_for(lambda: _status(capsys, group_id)["counts"]["waiting"] == 5, timeout=45, message="all members wait for the reset")
    status = _status(capsys, group_id)
    assert {(member["waiting_for"], member["until_epoch"]) for member in status["members"]} == {("capacity", reset)}
    assert _run(capsys, "group", "status", group_id)[1].count(time.strftime("usage limit until %H:%M", time.localtime(reset))) == 5
    assert time.time() < reset and not _active()
    capacity.capacity(claude=_usage(100), codex=_usage(100))  # nobody reads it before the reset
    wait_for(lambda: [member["waiting_for"] for member in _status(capsys, group_id)["members"]].count("place") == 3, timeout=60, message="three wait for a place")
    assert time.time() >= reset and len(_active()) == 2
    _finish(capacity, capsys, group_id, 2)


# -- rule 6: suspend with several controllers ---------------------------------------------------------

# One controller's wait for the reset, with a power backend that only writes to a log. ``sleeps`` is what the
# suspend-inclusive clock shows after a suspend request: 30 s of sleep, or none.
_SLEEPER = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
from llm_tools import common, ralph_robin as ralph
root, name, sleeps, seconds = Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "sleeps", int(sys.argv[4])
real_run = common.subprocess.run
def run(argv, **kwargs):
    if argv[:2] == ["systemctl", "suspend"]:
        with (root / "suspends").open("a") as log: log.write(name + "\\n")
    if argv[0] not in {"systemctl", "sync"}: return real_run(argv, **kwargs)
    return SimpleNamespace(returncode=0, stdout="", stderr="")
common.subprocess = SimpleNamespace(**{**vars(common.subprocess), "run": run})
common.power_backend = lambda env=None: "systemd"
common.arm_rtc_wake = lambda target, who, env=None: common.WakeArm(True, "fixture", True, target_epoch=int(target))
common.suspend_clock_gap_seconds = lambda before, after: 30.0 if sleeps else 0.0
cfg, logs = ralph.RalphConfig(), SimpleNamespace(run_dir=root)
common.log_event = lambda logs, event, data: None
(root / ("ready-" + name)).touch()
while not (root / "go").exists(): time.sleep(0.01)
began = time.time()
ralph.suspend_machine_until(cfg, logs, int(began) + seconds, ralph.monotonic(), 0, ralph.SuspendState(), (root / ("stop-" + name)).exists, lambda: True)
print(round(time.time() - began, 1))
"""


@pytest.fixture()
def sleepers(world):  # noqa: F811
    started: list[subprocess.Popen] = []

    def start(name: str, sleeps: str, seconds: int) -> subprocess.Popen:
        env = {**os.environ, "LLM_SCHEDULER_NO_ACTUAL_SUSPEND": "0", "LLM_SCHEDULER_SUSPEND_MIN_LEAD": "1"}
        process = subprocess.Popen([sys.executable, "-c", _SLEEPER, str(world.tmp), name, sleeps, str(seconds)], cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
        started.append(process)
        wait_for((world.tmp / f"ready-{name}").exists, timeout=30, message="the process is ready")
        return process

    yield start
    for process in started:
        process.kill()
        process.wait()


def test_an_early_wake_with_three_controllers_gives_one_suspend(world, sleepers) -> None:  # noqa: F811
    processes = [sleepers(name, "sleeps", 20) for name in "abc"]
    (world.tmp / "go").touch()
    wait_for((world.tmp / "suspends").exists, timeout=30, message="one controller suspends")
    time.sleep(1.5)  # it has seen the wake
    (world.tmp / f"stop-{(world.tmp / 'suspends').read_text().split()[0]}").touch()
    processes.append(sleepers("late", "sleeps", 5))  # the machine is awake for a few seconds only
    for process in processes:
        process.communicate(timeout=scaled(60))
    assert len((world.tmp / "suspends").read_text().split()) == 1


def test_stop_and_the_end_of_the_own_wait_work_while_another_controller_holds_the_planner(world, sleepers) -> None:  # noqa: F811
    holder = sleepers("a", "awake", 600)
    (world.tmp / "go").touch()
    wait_for((world.tmp / "suspends").exists, timeout=30, message="the first controller asked for a suspend")
    stopped, short = sleepers("b", "awake", 600), sleepers("c", "awake", 6)
    time.sleep(1)
    (world.tmp / "stop-b").touch()
    asked = time.time()
    stopped.communicate(timeout=scaled(10))
    assert time.time() - asked < scaled(4)
    assert float(short.communicate(timeout=scaled(20))[0]) < scaled(10)
    began = time.time()
    with pytest.raises(common.WakePlannerBusy):
        bridge_power.shared_wake_target()
    assert time.time() - began < scaled(4) and holder.poll() is None
    assert (world.tmp / "suspends").read_text().split() == ["a"]


@pytest.mark.parametrize("kind", ["group", "single"])
def test_stop_ends_a_mission_while_another_process_holds_the_planner(capacity, capsys, kind) -> None:
    capacity.capacity(claude=_usage(0))
    if kind == "group":
        value = _create(capacity, capsys, "--providers", "claude")
        ids, target = [member["mission"] for member in value["members"]], ["group", "stop", value["group"]["id"]]
        assert _run(capsys, "group", "start", value["group"]["id"])[0] == 0
    else:
        ids = [_single(capacity, capsys, "one", "--providers", "claude")]
        target = ["stop", "--mission", ids[0]]
    for mission_id in ids:
        wait_for(lambda: _events(mission_id, "provider-wait"), timeout=45, message="the mission waits for the reset")
    planner = common.cache_root() / "llm-bridge" / "capacity-wakes" / "planner.lock"
    planner.parent.mkdir(parents=True, exist_ok=True)
    with planner.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _run(capsys, *target)
        with BridgeStore(store_path(), readonly=True) as store:
            wait_for(lambda: not any(controller_running(mission_id) for mission_id in ids), timeout=30, message="the controllers end")
            assert [store.get_mission(mission_id)["status"] for mission_id in ids] == ["STOPPED"] * len(ids)


def test_a_capacity_observer_that_fails_to_stop_does_not_keep_the_mission_stopping(world, capsys, monkeypatch) -> None:  # noqa: F811
    from llm_tools import ralph_robin
    from llm_tools.bridge_refresh import CapacityRefreshWorker

    mission_id = _create(world, capsys)["members"][0]["mission"]

    def ralph(_argv, bridge_hooks) -> int:
        bridge_hooks.store.set_mission_status(mission_id, "STOPPING")
        return 0

    real = CapacityRefreshWorker.stop

    def stop(self) -> None:
        real(self)
        raise RuntimeError("observer")

    monkeypatch.setattr(ralph_robin, "main", ralph)
    monkeypatch.setattr(CapacityRefreshWorker, "stop", stop)
    assert bridge_runtime.run_controller(mission_id, headless=True) == 0
    with BridgeStore(store_path(), readonly=True) as store:
        assert store.get_mission(mission_id)["status"] == "STOPPED"


def test_the_controller_gives_a_group_member_the_failures_of_its_missing_retries(capacity, capsys, monkeypatch) -> None:
    monkeypatch.setenv("LLM_TOOLS_FAILURE_BACKOFF_BASE", "1")
    monkeypatch.setenv("LLM_TOOLS_FAILURE_BACKOFF_MAX", "1")
    capacity.capacity(claude=_usage(90))
    capacity.provider.write_text(f"#!/bin/sh\necho $LLM_BRIDGE_MISSION_ID >> {capacity.launches}\nexit 1\n", encoding="utf-8")
    group_id = _create(capacity, capsys, "--providers", "claude", plan=_plan(2))["group"]["id"]
    assert _run(capsys, "group", "start", group_id)[0] == 0
    wait_for(lambda: _status(capsys, group_id)["counts"]["needs_you"] == 2, timeout=60, message="both tasks fail")
    launches = capacity.launches.read_text(encoding="utf-8").split()
    assert [launches.count(mission_id) for mission_id in set(launches)] == [9, 9]  # 2 launches of 4 attempts, and the one that fails the task


def _rows(store: BridgeStore, mission_id: str, *events: tuple[str, dict]) -> None:
    store.db.execute("UPDATE missions SET status='RUNNING' WHERE id=?", (mission_id,))
    store.db.commit()
    for kind, data in events:
        store.record_runtime_event(mission_id, kind, data)


def test_the_machine_sleeps_only_when_every_controller_only_waits(capacity, capsys, monkeypatch) -> None:
    mine, other, _third = (member["mission"] for member in _create(capacity, capsys)["members"])
    monkeypatch.setattr(bridge_power, "_os_sleep_blocker", lambda: "")
    alive = {other}
    monkeypatch.setattr(bridge_power, "controller_running", lambda mission_id: mission_id in alive)
    later = common.now_epoch() + 900
    with BridgeStore(store_path()) as store:
        _rows(store, mine)
        _rows(store, other, ("provider-selection", {}))
        assert other[:8] in bridge_power.suspend_block_reason(store, mission_id=mine)
        _rows(store, other, ("provider-wait", {"target_epoch": later}))
        assert bridge_power.suspend_block_reason(store, mission_id=mine) == ""
        assert bridge_power.other_waits(store, mine) == {other: later}
        _rows(store, other, ("provider-selection", {}))
        assert bridge_power.suspend_block_reason(store, mission_id=mine)
        alive.clear()  # no controller: nothing of it can run
        assert bridge_power.suspend_block_reason(store, mission_id=mine) == ""


def test_a_suspend_wakes_for_the_earliest_reset_of_any_waiting_mission(capacity, capsys, monkeypatch) -> None:
    mine, other, _third = (member["mission"] for member in _create(capacity, capsys)["members"])
    monkeypatch.setattr(bridge_power, "controller_running", lambda mission_id: True)
    monkeypatch.setattr(common, "arm_rtc_wake", lambda target, who, env=None: common.WakeArm(True, "fixture", True, target_epoch=int(target)))
    now = common.now_epoch()
    with BridgeStore(store_path()) as store:
        _rows(store, other, ("provider-wait", {"target_epoch": now + 600}))
        hooks = bridge_runtime.BridgeMissionHooks(mine, handle=None, native_tui=False, headless=True, controller_logs=capacity.tmp / "logs")
        hooks.bind(store)
        planned = hooks.prepare_suspend(now + 900)
    assert planned is not None and planned[0] == now + 600
