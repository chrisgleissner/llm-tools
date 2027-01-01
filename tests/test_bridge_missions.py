"""The mission service resolves references through named store methods and holds no SQL itself."""

from __future__ import annotations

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
        assert resolve(store, None, cwd=repo) == plain  # it works in the folder itself
        store.set_mission_status(plain, "CANCELLED")
        store.set_mission_status(second, "CANCELLED")
        assert resolve(store, None, cwd=repo) == first
        store.set_mission_status(first, "CANCELLED")
        assert resolve(store, None, cwd=repo, read_only=True) == plain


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
