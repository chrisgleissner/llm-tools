"""Every write of group state goes through ``BridgeStore``, and a change an operator cares about has its event in the same transaction."""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from llm_tools import bridge_backup, bridge_group_store
from llm_tools.bridge_store import SCHEMA_VERSION, BridgeStore, store_path

from .test_bridge_group_merge import _finish, group  # noqa: F401  (fixture)
from .test_bridge_groups import ROOT, _create, _git, _run, _runnable, world  # noqa: F401  (fixture)

TABLES = {"mission_groups", "mission_group_members"}
_WRITE = re.compile(r"(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM|(?:CREATE|ALTER|DROP)\s+TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+mission_group(?:s|_members)\b", re.IGNORECASE)


def _events(mission_id: str) -> list[tuple[str, dict]]:
    with BridgeStore(store_path(), readonly=True) as store:
        rows = store.db.execute("SELECT kind,data_json FROM events WHERE mission_id=? AND kind LIKE 'group-%' ORDER BY id", (mission_id,))
        return [(row["kind"], json.loads(row["data_json"])) for row in rows]


def _kinds(mission_id: str) -> list[str]:
    return [kind for kind, _data in _events(mission_id)]


def _state() -> list[tuple]:
    db = sqlite3.connect(store_path())
    try:
        return [tuple(row) for table in sorted(TABLES) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
    finally:
        db.close()


def _ids(value: dict) -> list[str]:
    return [member["mission"] for member in value["members"]]


def _members(group) -> list[str]:  # noqa: F811
    return [member["mission"] for member in group.members]


# -- who writes ------------------------------------------------------------------------------------


def test_only_the_store_writes_the_group_tables() -> None:
    writers = {path.name for path in (ROOT / "llm_tools").rglob("*.py") if _WRITE.search(path.read_text(encoding="utf-8"))}
    assert writers == {"bridge_group_store.py"}
    source = (ROOT / "llm_tools" / "bridge_group_store.py").read_text(encoding="utf-8")
    schema = source.index("TABLES = (")
    methods = source.index("class GroupWrites")
    end = source.index("\n\n\ndef ", methods)
    for match in _WRITE.finditer(source):
        assert match.group().upper().startswith("CREATE") and match.start() > schema or methods < match.start() < end, match.group()
    assert issubclass(BridgeStore, bridge_group_store.GroupWrites)


# -- schema ----------------------------------------------------------------------------------------


def _tables() -> set[str]:
    db = sqlite3.connect(store_path())
    try:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        db.close()


def test_a_new_database_has_the_tables_and_the_version_stays_11(world) -> None:
    BridgeStore(store_path()).close()
    assert SCHEMA_VERSION == 11 and TABLES <= _tables()


def _without_tables() -> None:
    db = sqlite3.connect(store_path())
    for table in TABLES:
        db.execute(f"DROP TABLE {table}")
    db.commit()
    db.close()


def test_a_version_11_database_without_the_tables_opens_read_only_and_gets_them_at_the_first_write_open(world, capsys) -> None:
    assert _run(capsys, "mission", "create", "--prompt", "x", "--json")[0] == 0
    _without_tables()
    with BridgeStore(store_path(), readonly=True) as store:
        assert store.readonly and bridge_group_store.groups(store.db) == [] and bridge_group_store.memberships(store.db) == {}
        mission_id = str(store.list_missions()[0]["id"])
        assert not bridge_group_store.is_member(store.db, mission_id)
    assert not TABLES & _tables()
    with BridgeStore(store_path()) as store:
        assert TABLES <= _tables() and store.migration_backup is None
        store.delete_mission(mission_id)
    watcher = sqlite3.connect(store_path())
    try:
        before = watcher.execute("PRAGMA data_version").fetchone()[0]
        BridgeStore(store_path()).close()
        assert watcher.execute("PRAGMA data_version").fetchone()[0] == before, "a complete version 11 database is not written by an open"
    finally:
        watcher.close()


def test_backup_and_restore_keep_the_groups(world, capsys, tmp_path) -> None:
    _create(world, capsys)
    saved = _state()
    bridge_backup.backup(tmp_path / "copy.sqlite3", store_path=store_path())
    with BridgeStore(store_path()) as store:
        store.remove_group(saved[-1][0])
    assert _state() != saved
    bridge_backup.restore(tmp_path / "copy.sqlite3", store_path=store_path())
    assert _state() == saved


# -- events ----------------------------------------------------------------------------------------


def test_joining_and_completing_a_group_are_events_of_every_member(world, capsys) -> None:
    value = _create(world, capsys)
    for position, mission in enumerate(_ids(value), 1):
        (joined, data), (complete, _) = _events(mission)
        assert (joined, complete) == ("group-joined", "group-completed")
        assert data["position"] == position and data["group_id"] == value["group"]["id"]


def test_waiting_for_a_place_gives_one_event_per_change_and_none_per_poll(world, capsys) -> None:
    (a, a_task), (b, b_task), _ = _runnable(_create(world, capsys, "--at-once", "1"))
    with BridgeStore(store_path()) as store:
        first = store.begin_operation(a_task, iteration=1, station="codex")
        for _ in range(5):
            with pytest.raises(bridge_group_store.GroupFull):
                store.begin_operation(b_task, iteration=1, station="codex")
        store.give_up_group_turn(b)
        store.give_up_group_turn(b)
        with pytest.raises(bridge_group_store.GroupFull):
            store.begin_operation(b_task, iteration=1, station="codex")
        store.db.execute("UPDATE operations SET status='EXITED' WHERE id=?", (first,))
        store.begin_operation(b_task, iteration=1, station="codex")
    assert _kinds(a)[2:] == []  # it never waited
    assert [(kind, data.get("reason")) for kind, data in _events(b)[2:]] == [
        ("group-place-wait", None), ("group-place-wait-ended", "given-up"), ("group-place-wait", None), ("group-place-wait-ended", "place-taken")]


def test_a_merge_records_start_and_result_on_its_member(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 1, bad_txt="1")
    code, out, err = group.merge()
    first, second, third = _members(group)
    assert _kinds(first)[2:] == ["group-merge-started", "group-merged"], out + err
    assert _kinds(third)[2:] == []
    assert group.merge()[0] in {0, 1} and _kinds(first)[2:] == ["group-merge-started", "group-merged"]  # already in: no change, no event


def test_a_failed_merge_and_one_that_waits_for_approval_are_different_events(group) -> None:
    (group.repo / "check.sh").write_text("exit 0\n", encoding="utf-8")
    _git(group.repo, "add", "-A")
    _git(group.repo, "commit", "-q", "-m", "check")
    group.make(verifier="sh check.sh")
    _finish(group, 0, check_sh="exit 1\n")
    code, out, err = group.merge()
    first = _members(group)[0]
    assert code == 1 and "--approve-verifier" in out + err
    assert _kinds(first)[2:] == ["group-merge-started", "group-merge-held"]
    token = re.search(r"--approve-verifier (\w+)", out + err).group(1)
    assert group.merge("--approve-verifier", token)[0] == 1
    assert _kinds(first)[4:] == ["group-merge-started", "group-merge-failed"]
    assert _events(first)[-1][1]["reason"] == "verifier-failed"


def test_a_merge_killed_on_the_way_is_recorded_as_interrupted_by_the_next_call(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    script = f"""
import os, signal, sys
from llm_tools import bridge_group_merge as m
from llm_tools.bridge import main
m._verify = lambda *_args: os.kill(os.getpid(), signal.SIGKILL)
main(["group", "merge", {group.id!r}])
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=group.repo, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True)
    assert done.returncode == -signal.SIGKILL, done
    assert group.merge()[0] == 0
    events = _events(_members(group)[0])[2:]
    assert [kind for kind, _ in events] == ["group-merge-started", "group-merge-failed", "group-merge-started", "group-merged"]
    assert events[1][1]["reason"] == "interrupted"


def test_deleting_a_group_is_recorded_before_the_members_go(world, capsys, monkeypatch) -> None:
    value = _create(world, capsys)
    first, kept, third = _ids(value)
    with BridgeStore(store_path()) as store:
        store.set_mission_status(kept, "RUNNING")
    assert _run(capsys, "group", "delete", value["group"]["id"], "--yes")[0] == 4
    with BridgeStore(store_path(), readonly=True) as store:
        assert [row["id"] for row in store.list_missions()] == [kept]
    assert _kinds(kept)[2:] == ["group-delete-requested"]
    with BridgeStore(store_path()) as store:
        store.remove_group(value["group"]["id"])
    assert _kinds(kept)[2:] == ["group-delete-requested", "group-deleted"]


# -- one transaction -------------------------------------------------------------------------------

_CHANGES = {
    "group-completed": "store.complete_group(group)",
    "group-place-wait": "store.begin_operation(task_b, iteration=1, station='codex')",
    "group-place-wait-ended": "store.give_up_group_turn(c)",
    "group-merge-started": "store.save_group_merge(group, {'merging': a}, mission_id=a, event_kind='group-merge-started')",
    "group-deleted": "store.remove_group(group)",
    "group-joined": "store.create_mission('x', 'x', cwd=cwd, group=(group, 9))",
}


@pytest.mark.parametrize("kind", sorted(_CHANGES))
def test_a_process_killed_between_the_state_and_its_event_leaves_neither(world, capsys, kind) -> None:
    (a, a_task), (b, b_task), (c, c_task) = _runnable(value := _create(world, capsys, "--at-once", "1"))
    with BridgeStore(store_path()) as store:
        store.begin_operation(a_task, iteration=1, station="codex")
        with pytest.raises(bridge_group_store.GroupFull):
            store.begin_operation(c_task, iteration=1, station="codex")
    other = world.tmp / "other"
    other.mkdir()
    db = sqlite3.connect(store_path())
    if kind == "group-completed":
        db.execute("UPDATE mission_groups SET complete=0")
        db.commit()
    before, count = _state(), db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    db.close()
    script = f"""
import os, signal
from llm_tools.bridge_store import BridgeStore, store_path
real = BridgeStore._event
def event(self, mission_id, kind, data, **more):
    if kind == {kind!r}:
        assert self.db.in_transaction
        WHEN
    return real(self, mission_id, kind, data, **more)
BridgeStore._event = event
group, a, c, task_b, cwd = {value['group']['id']!r}, {a!r}, {c!r}, {b_task}, {str(other)!r}
with BridgeStore(store_path()) as store:
    try:
        {_CHANGES[kind]}
    except RuntimeError:
        pass
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    killed = subprocess.run([sys.executable, "-c", script.replace("WHEN", "os.kill(os.getpid(), signal.SIGKILL)")], env=env, capture_output=True, text=True)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    db = sqlite3.connect(store_path())
    assert _state() == before and db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == count
    done = subprocess.run([sys.executable, "-c", script.replace("WHEN", "pass")], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert _state() != before and db.execute("SELECT COUNT(*) FROM events WHERE kind=?", (kind,)).fetchone()[0] >= 1
    db.close()
