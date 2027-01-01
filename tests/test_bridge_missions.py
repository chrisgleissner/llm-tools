"""The mission service resolves references through named store methods and holds no SQL itself."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llm_tools import bridge, bridge_missions
from llm_tools.bridge_store import BridgeStore


def _store(tmp_path: Path) -> tuple[BridgeStore, list[str]]:
    store = BridgeStore(tmp_path / "bridge.sqlite3")
    ids = [store.create_mission(f"mission {index}", "objective", cwd=tmp_path)["id"] for index in range(3)]
    return store, ids


def test_store_methods_find_a_mission_by_id_prefix_and_recency(tmp_path: Path) -> None:
    store, ids = _store(tmp_path)
    with store:
        assert store.mission_id_if_exists(ids[0]) == ids[0]
        assert store.mission_id_if_exists("not-a-mission") is None
        assert [str(row["id"]) for row in store.missions_with_id_prefix(ids[1][:12])] == [ids[1]]
        assert store.missions_with_id_prefix("zzzz") == []
        newest_first = [str(row["id"]) for row in store.missions_newest_first()]
        assert sorted(newest_first) == sorted(ids)


def test_resolve_mission_ref_uses_the_store_methods(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, ids = _store(tmp_path)
    with store:
        assert bridge_missions.resolve_mission_ref(store, ids[2]) == ids[2]
        assert bridge_missions.resolve_mission_ref(store, ids[1][:10]) == ids[1]
        with pytest.raises(bridge_missions.MissionNotFound):
            bridge_missions.resolve_mission_ref(store, "zzzz9999")
        with pytest.raises(ValueError, match="too short"):
            bridge_missions.resolve_mission_ref(store, "ab")
        monkeypatch.setattr(bridge_missions, "station_live", lambda _mission: False)
        monkeypatch.setattr(bridge_missions, "controller_running", lambda _mission: False)
        with pytest.raises(ValueError, match="several missions match folder"):
            bridge_missions.resolve_mission_ref(store, None, cwd=tmp_path)


def test_bridge_re_exports_the_service_names() -> None:
    assert bridge.resolve_mission_ref is bridge_missions.resolve_mission_ref
    assert bridge.order_missions is bridge_missions.order_missions
    assert bridge.MissionNotFound is bridge_missions.MissionNotFound
    assert bridge.MIN_MISSION_PREFIX == bridge_missions.MIN_MISSION_PREFIX


def test_service_module_contains_no_sql() -> None:
    text = Path(bridge_missions.__file__).read_text(encoding="utf-8")
    assert ".db.execute" not in text and "SELECT" not in text


def _isolated(store: BridgeStore, name: str, origin: Path, worktree: Path) -> str:
    worktree.mkdir(parents=True)
    facts = {"isolation": "worktree", "origin_cwd": str(origin), "branch": "b", "base_commit": "c", "worktree_path": str(worktree), "origin_branch": "main"}
    return str(store.create_mission(name, "objective", cwd=worktree, isolation=facts)["id"])


def test_a_mission_is_found_by_its_unique_name_and_an_ambiguous_one_lists_the_candidates(tmp_path: Path) -> None:
    store, ids = _store(tmp_path)
    with store:
        resolve = bridge_missions.resolve_mission_ref
        assert resolve(store, "mission 1") == ids[1]
        with pytest.raises(bridge_missions.MissionNotFound):
            resolve(store, "Mission 1")
        short = str(store.create_mission("ab", "objective", cwd=tmp_path)["id"])
        assert resolve(store, "ab") == short  # shorter than an ID prefix may be
        twin = str(store.create_mission("mission 1", "objective", cwd=tmp_path)["id"])
        with pytest.raises(bridge_missions.MissionAmbiguous) as refused:
            resolve(store, "mission 1")
        assert ids[1][:8] in str(refused.value) and twin[:8] in str(refused.value)
        # A name that is also the ID prefix of another mission names neither; the full ID always wins.
        store.create_mission(ids[0][:8], "objective", cwd=tmp_path)
        with pytest.raises(bridge_missions.MissionAmbiguous):
            resolve(store, ids[0][:8])
        store.create_mission(ids[2], "objective", cwd=tmp_path)
        assert resolve(store, ids[2]) == ids[2]


def test_folder_inference_finds_an_isolated_mission_from_the_folder_it_was_created_from(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    with BridgeStore(tmp_path / "bridge.sqlite3") as store:
        resolve = bridge_missions.resolve_mission_ref
        first = _isolated(store, "one", repo, tmp_path / "trees" / "one")
        assert resolve(store, None, cwd=repo) == first == resolve(store, None, cwd=repo / "src")
        assert resolve(store, None, cwd=tmp_path / "trees" / "one") == first
        second = _isolated(store, "two", repo, tmp_path / "trees" / "two")
        with pytest.raises(bridge_missions.MissionAmbiguous) as refused:
            resolve(store, None, cwd=repo)
        assert first[:8] in str(refused.value) and second[:8] in str(refused.value)
        plain = str(store.create_mission("plain", "objective", cwd=repo)["id"])
        store.set_mission_status(second, "CANCELLED")
        with pytest.raises(bridge_missions.MissionAmbiguous) as refused:
            resolve(store, None, cwd=repo)
        assert first[:8] in str(refused.value) and plain[:8] in str(refused.value)
        store.set_mission_status(plain, "CANCELLED")
        assert resolve(store, None, cwd=repo) == first
        store.set_mission_status(first, "CANCELLED")
        assert resolve(store, None, cwd=repo, read_only=True) == plain


@pytest.mark.parametrize("old", ["STOPPED", "FAILED"])
@pytest.mark.parametrize("live", ["RUNNING", "PAUSED", "CREATED"])
def test_a_live_mission_beats_a_stopped_one_wherever_it_was_created_from(tmp_path: Path, old: str, live: str) -> None:
    repo = tmp_path / "home" / "repo"
    repo.mkdir(parents=True)
    with BridgeStore(tmp_path / "bridge.sqlite3") as store:
        def status(mission: str, value: str) -> None:
            store.db.execute("UPDATE missions SET status=? WHERE id=?", (value, mission))

        parent = str(store.create_mission("old", "objective", cwd=tmp_path / "home")["id"])  # a folder above counts as well
        isolated = _isolated(store, "new", repo, tmp_path / "trees" / "new")
        status(parent, old)
        status(isolated, live)
        assert bridge_missions.resolve_mission_ref(store, None, cwd=repo) == isolated
        status(parent, live)
        status(isolated, old)
        assert bridge_missions.resolve_mission_ref(store, None, cwd=repo) == parent
        status(isolated, live)
        with pytest.raises(bridge_missions.MissionAmbiguous):
            bridge_missions.resolve_mission_ref(store, None, cwd=repo)


def _folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *statuses: str) -> list[str]:
    """Missions with these statuses for the current folder; the first works in it, the others in their own worktrees."""
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    with BridgeStore(bridge.store_path()) as store:
        ids = [str(store.create_mission("main", "objective", cwd=repo, initial_prompt="work")["id"])]
        ids += [_isolated(store, f"tree {n}", repo, tmp_path / "trees" / str(n)) for n in range(1, len(statuses))]
        for mission, status in zip(ids, statuses):
            store.db.execute("UPDATE missions SET status=? WHERE id=?", (status, mission))
    return ids


READ_COMMANDS = [["status"], ["wait", "--for", "created", "--timeout", "0"], ["task", "list"], ["task", "show", "--task", "1"], ["rotation"]]


@pytest.mark.parametrize("command", READ_COMMANDS)
@pytest.mark.parametrize("active", ["RUNNING", "PAUSED"])
def test_missions_that_never_started_do_not_hide_the_active_one_from_read_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: list[str], active: str) -> None:
    if command == ["rotation"] and active == "PAUSED":
        pytest.skip("rotation needs a running mission")
    ids = _folder(tmp_path, monkeypatch, active, "CREATED", "CREATED")
    assert bridge.main([*command, "--json"]) in (0, 1, 124)  # 124: what wait waits for is not met
    shown = capsys.readouterr()
    assert shown.err.count("\n") == 1 and shown.err.startswith(f"using mission {ids[0][:8]}; also in this folder: ")
    assert all(f'{other[:8]} "tree {n}" (created)' in shown.err for n, other in enumerate(ids[1:], 1))


@pytest.mark.parametrize("statuses", [("RUNNING", "RUNNING", "CREATED"), ("RUNNING", "PAUSED"), ("CREATED", "CREATED")])
def test_read_commands_refuse_when_no_mission_or_several_are_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statuses: tuple[str, ...]) -> None:
    _folder(tmp_path, monkeypatch, *statuses)
    for command in READ_COMMANDS:
        assert bridge.main(command) == 3


def test_stop_cancel_and_rotation_take_only_a_running_mission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with BridgeStore(tmp_path / "bridge.sqlite3") as store:
        plain = str(store.create_mission("plain", "objective", cwd=repo)["id"])
        other = _isolated(store, "two", repo, tmp_path / "trees" / "two")

        def resolve(**flags: bool) -> str:
            return bridge_missions.resolve_mission_ref(store, None, cwd=repo, **flags)

        def status(mission: str, value: str) -> None:
            store.db.execute("UPDATE missions SET status=? WHERE id=?", (value, mission))

        status(other, "RUNNING")
        assert resolve(controlling=True) == other == resolve(controlling=True, read_only=True)
        with pytest.raises(bridge_missions.MissionAmbiguous):
            resolve()  # every other command still asks
        for first, second in (("CREATED", "PAUSED"), ("PAUSED", "RUNNING"), ("RUNNING", "RUNNING")):
            status(plain, first)
            status(other, second)
            with pytest.raises(bridge_missions.MissionAmbiguous):
                resolve(controlling=True)

        # start takes the only mission that it can start
        monkeypatch.setattr(bridge_missions, "controller_running", lambda mission: mission == other)
        status(plain, "CREATED")
        status(other, "RUNNING")
        assert resolve(starting=True) == plain
        for old in ("STOPPED", "FAILED"):
            status(other, old)
            said: list[str] = []
            assert bridge_missions.resolve_mission_ref(store, None, cwd=repo, starting=True, notify=said.append) == plain
            assert len(said) == 1 and other[:8] in said[0]
        for startable in ("PAUSED", "CREATED"):
            status(other, startable)
            with pytest.raises(bridge_missions.MissionAmbiguous) as refused:
                resolve(starting=True)
            assert plain[:8] in str(refused.value) and other[:8] in str(refused.value)
        monkeypatch.setattr(bridge_missions, "controller_running", lambda _mission: False)
        status(plain, "CANCELLED")
        status(other, "RUNNING")
        assert resolve(starting=True) == other  # its controller is gone


def test_pause_takes_the_running_mission_beside_new_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    ids = _folder(tmp_path, monkeypatch, "RUNNING", "CREATED", "CREATED")
    assert bridge.main(["pause"]) != 3
    assert capsys.readouterr().err.startswith(f"using mission {ids[0][:8]}; also in this folder: ")


def test_a_reused_name_means_the_mission_that_is_not_finished(tmp_path: Path) -> None:
    with BridgeStore(tmp_path / "bridge.sqlite3") as store:
        done = str(store.create_mission("nightly", "objective", cwd=tmp_path)["id"])
        store.set_mission_status(done, "CANCELLED")
        assert bridge_missions.resolve_mission_ref(store, "nightly") == done
        current = str(store.create_mission("nightly", "objective", cwd=tmp_path)["id"])
        assert bridge_missions.resolve_mission_ref(store, "nightly") == current
        with pytest.raises(bridge_missions.MissionAmbiguous):
            bridge_missions.resolve_mission_ref(store, "nightly", deleting=True)


def test_delete_does_not_take_a_name_that_reads_like_the_id_of_a_deleted_mission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    with BridgeStore(tmp_path / "state" / "bridge.sqlite3") as store:
        named = str(store.create_mission("abcdef", "objective", cwd=tmp_path)["id"])
        store.set_mission_status(named, "CANCELLED")
        assert bridge_missions.resolve_mission_ref(store, "abcdef") == named
    assert bridge.main(["mission", "delete", "--mission", "abcdef", "--yes"]) != 0
    assert named[:8] in capsys.readouterr().err
    assert bridge.main(["mission", "delete", "--mission", named, "--yes"]) == 0


def test_status_accepts_a_mission_without_the_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    with BridgeStore(bridge.store_path()) as store:
        ids = []
        for name in ("demo", "other"):
            (tmp_path / name).mkdir()
            ids.append(store.create_mission(name, "o", cwd=tmp_path / name, initial_prompt="t", config={})["id"])
    monkeypatch.chdir(tmp_path / "other")
    for argv, expected in ((["demo"], ids[0]), ([ids[0][:8]], ids[0]), (["--mission", "demo"], ids[0]), ([], ids[1])):
        assert bridge.main(["status", *argv, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["mission"]["id"] == expected


def test_wait_without_a_mission_uses_the_folder_like_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.chdir(folder)
    with BridgeStore(bridge.store_path()) as store:
        mission = str(store.create_mission("here", "objective", cwd=folder)["id"])
    assert bridge.main(["wait", "--for", "created", "--timeout", "0", "--json"]) == 0
    assert mission in capsys.readouterr().out
    monkeypatch.chdir(tmp_path)
    assert bridge.main(["wait", "--timeout", "0"]) == 3
