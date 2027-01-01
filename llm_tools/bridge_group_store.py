"""Groups of missions: the two tables, the place limit and who still holds a place.

Reads are functions that take a connection. Every write is a method of :class:`GroupWrites`, which
``BridgeStore`` inherits, and a change of state that an operator cares about writes its event on the
missions concerned in the same transaction. The place of a member is taken inside the write
transaction of ``BridgeStore.begin_operation``, so two controllers cannot both take the last one.
Whether a holder or a waiter is still alive is looked up before that transaction (:func:`stale`); an
operation ID never becomes active again, so a stale answer can only keep a place taken.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, Collection, ContextManager

if TYPE_CHECKING:
    import sqlite3

_ACTIVE = "('INTENT','PREPARED','RUNNING')"
# In the base schema. A database of version 11 without them gets them at its next writable open;
# until then a read-only open has no groups (:func:`exists`).
TABLES = (
    "CREATE TABLE IF NOT EXISTS mission_groups (id TEXT PRIMARY KEY, name TEXT NOT NULL, at_once INTEGER NOT NULL, "
    "expected INTEGER NOT NULL, origin_cwd TEXT NOT NULL, origin_branch TEXT, created_at TEXT NOT NULL, "
    "complete INTEGER NOT NULL DEFAULT 0, merge_json TEXT)",
    "CREATE TABLE IF NOT EXISTS mission_group_members (mission_id TEXT PRIMARY KEY REFERENCES missions(id) ON DELETE CASCADE, "
    "group_id TEXT NOT NULL, position INTEGER NOT NULL, waiting_since REAL)",
)


class GroupFull(RuntimeError):
    """The member's group already runs as many providers as it may."""


class ProviderBusy(RuntimeError):
    """Another mission took the low provider that this one selected."""


def exists(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mission_group_members'").fetchone() is not None


def waiting_place(db: sqlite3.Connection, mission_id: str) -> dict[str, Any] | None:
    """``{"group", "at_once"}`` while the member waits for a place."""
    member = _member(db, mission_id)
    if member is None or member["waiting_since"] is None:
        return None
    return {"group": member["group_id"], "at_once": member["at_once"]}


class GroupWrites:
    """The writes of ``BridgeStore`` for groups."""

    if TYPE_CHECKING:
        db: sqlite3.Connection

        def _transaction(self) -> ContextManager[None]: ...
        def _event(self, mission_id: str, kind: str, data: dict[str, Any], *, task_id: int | None = None, operation_id: str | None = None) -> None: ...

    def create_group(self, *, group_id: str, name: str, at_once: int, expected: int, origin_cwd: str, origin_branch: str | None, created_at: str) -> None:
        """Save an empty group; it has no mission yet that an event could belong to."""
        with self._transaction():
            self.db.execute("INSERT INTO mission_groups(id,name,at_once,expected,origin_cwd,origin_branch,created_at) VALUES(?,?,?,?,?,?,?)",
                            (group_id, name, at_once, expected, origin_cwd, origin_branch, created_at))

    def complete_group(self, group_id: str) -> None:
        with self._transaction():
            self.db.execute("UPDATE mission_groups SET complete=1 WHERE id=?", (group_id,))
            for mission_id, data in self._group_events(group_id):
                self._event(mission_id, "group-completed", data)

    def request_group_delete(self, group_id: str) -> None:
        """Record the request on every member before the members go; one that cannot be deleted keeps the record."""
        with self._transaction():
            for mission_id, data in self._group_events(group_id):
                self._event(mission_id, "group-delete-requested", data)

    def remove_group(self, group_id: str) -> None:
        """Delete the group. A mission that is still in it stays as a mission of its own."""
        with self._transaction():
            for mission_id, data in self._group_events(group_id):
                self._event(mission_id, "group-deleted", data)
            self.db.execute("DELETE FROM mission_group_members WHERE group_id=?", (group_id,))
            self.db.execute("DELETE FROM mission_groups WHERE id=?", (group_id,))

    def save_group_merge(self, group_id: str, state: dict[str, Any], *, mission_id: str = "", event_kind: str = "", data: dict[str, Any] | None = None) -> None:
        """Save the state of ``group merge``, with the event of the member whose merge it changes, if any."""
        with self._transaction():
            self.db.execute("UPDATE mission_groups SET merge_json=? WHERE id=?", (json.dumps(state), group_id))
            base = dict(self._group_events(group_id)).get(mission_id) if event_kind else None
            if base is not None:  # the member may have been deleted during its merge
                self._event(mission_id, event_kind, {**base, **(data or {})})

    def give_up_group_turn(self, mission_id: str) -> None:
        """The mission waits for something else (capacity, a retry delay); others need not queue behind it."""
        member = _member(self.db, mission_id)
        if member is not None and member["waiting_since"] is not None:  # a read first: this is called at every poll
            with self._transaction():
                self._end_group_wait(mission_id, "given-up")

    def _group_events(self, group_id: str) -> list[tuple[str, dict[str, Any]]]:
        """``(mission ID, event data)`` of every member."""
        rows = self.db.execute("SELECT m.mission_id,g.id,g.name FROM mission_group_members m JOIN mission_groups g ON g.id=m.group_id "
                               "WHERE g.id=? ORDER BY m.position", (group_id,)).fetchall()
        return [(str(row["mission_id"]), {"group_id": row["id"], "group": row["name"]}) for row in rows]

    def _join_group(self, group_id: str, mission_id: str, position: int) -> None:
        """Inside the transaction that creates the mission."""
        self.db.execute("INSERT INTO mission_group_members(mission_id,group_id,position) VALUES(?,?,?)", (mission_id, group_id, position))
        self._event(mission_id, "group-joined", {**dict(self._group_events(group_id)).get(mission_id, {"group_id": group_id}), "position": position})

    def _leave_group(self, mission_id: str) -> None:
        """Inside the transaction that deletes the mission, whose tombstone is the record; the last member takes the group with it.

        A group with a merge branch stays until ``group delete`` has removed that branch.
        """
        row = self.db.execute("SELECT group_id FROM mission_group_members WHERE mission_id=?", (mission_id,)).fetchone()
        if row is None:
            return
        group_id = row["group_id"]
        self.db.execute("DELETE FROM mission_group_members WHERE mission_id=?", (mission_id,))
        self.db.execute("UPDATE mission_groups SET expected=expected-1 WHERE id=?", (group_id,))
        self.db.execute("DELETE FROM mission_groups WHERE id=? AND merge_json IS NULL "
                        "AND NOT EXISTS (SELECT 1 FROM mission_group_members WHERE group_id=?)", (group_id, group_id))

    def _take_group_place(self, mission_id: str, gone: Collection[str], absent: Collection[str]) -> bool:
        """Inside a write transaction: may this mission start a provider now? Records or ends its wait."""
        member = _member(self.db, mission_id)
        if member is None:
            return True
        if _free(self.db, member, gone, absent):
            self._end_group_wait(mission_id, "place-taken")
            return True
        if member["waiting_since"] is None:
            self.db.execute("UPDATE mission_group_members SET waiting_since=? WHERE mission_id=?", (time.time(), mission_id))
            self._event(mission_id, "group-place-wait", {"group_id": member["group_id"], "at_once": member["at_once"]})
        return False

    def _end_group_wait(self, mission_id: str, reason: str) -> None:
        ended = self.db.execute("UPDATE mission_group_members SET waiting_since=NULL WHERE mission_id=? AND waiting_since IS NOT NULL", (mission_id,))
        if ended.rowcount:
            self._event(mission_id, "group-place-wait-ended", {"reason": reason})


def groups(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every group, newest first."""
    if not exists(db):
        return []
    return [dict(row) for row in db.execute("SELECT * FROM mission_groups ORDER BY created_at DESC,id")]


def members(db: sqlite3.Connection, group_id: str) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute("SELECT * FROM mission_group_members WHERE group_id=? ORDER BY position", (group_id,))]


def memberships(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """``{mission id: {"id", "name", "position"}}`` of every group member."""
    if not exists(db):
        return {}
    rows = db.execute("SELECT m.mission_id,m.position,g.id,g.name FROM mission_group_members m JOIN mission_groups g ON g.id=m.group_id")
    return {str(row["mission_id"]): {"id": row["id"], "name": row["name"], "position": row["position"]} for row in rows}


def _member(db: sqlite3.Connection, mission_id: str) -> sqlite3.Row | None:
    if not exists(db):
        return None
    return db.execute("SELECT m.*,g.at_once FROM mission_group_members m JOIN mission_groups g ON g.id=m.group_id WHERE m.mission_id=?",
                      (mission_id,)).fetchone()


def is_member(db: sqlite3.Connection, mission_id: str) -> bool:
    return _member(db, mission_id) is not None


def used_stations(db: sqlite3.Connection, mission_id: str, gone: Collection[str]) -> set[str]:
    """The providers and routes that the active operations of every other mission use."""
    rows = db.execute(f"SELECT id,station FROM operations WHERE mission_id<>? AND status IN {_ACTIVE}", (mission_id,))
    return {str(row["station"]) for row in rows if row["id"] not in gone}


def _free(db: sqlite3.Connection, member: sqlite3.Row, gone: Collection[str], absent: Collection[str]) -> bool:
    """Whether a place is left for this member once holders and everyone who waited longer are counted."""
    active = db.execute(
        "SELECT o.id FROM operations o JOIN mission_group_members m ON m.mission_id=o.mission_id "
        f"WHERE m.group_id=? AND o.status IN {_ACTIVE}", (member["group_id"],))
    taken = sum(1 for row in active if row["id"] not in gone)
    mine = (member["waiting_since"] if member["waiting_since"] is not None else float("inf"), member["position"])
    # A waiter counts only while its mission runs: pause, stop and cancel give up the turn.
    waiting = db.execute(
        "SELECT m.mission_id,m.position,m.waiting_since FROM mission_group_members m JOIN missions s ON s.id=m.mission_id "
        "WHERE m.group_id=? AND m.mission_id<>? AND m.waiting_since IS NOT NULL AND s.status='RUNNING'",
        (member["group_id"], member["mission_id"]))
    ahead = sum(1 for row in waiting if row["mission_id"] not in absent and (row["waiting_since"], row["position"]) < mine)
    return taken + ahead < member["at_once"]


def place_free(db: sqlite3.Connection, mission_id: str, gone: Collection[str], absent: Collection[str]) -> bool:
    member = _member(db, mission_id)
    return member is None or _free(db, member, gone, absent)


def stale(store: Any, mission_id: str) -> tuple[frozenset[str], frozenset[str]]:
    """``(operations that hold no place or provider any more, missions without a controller)``.

    Looks at the members of this mission's group and at every other mission with an active operation.

    An operation holds no place when its controller is gone and its provider process is too. A
    ``RUNNING`` operation without a recorded process keeps its place, because nothing proves that no
    provider runs.
    """
    member = _member(store.db, mission_id)
    if member is None:
        return frozenset(), frozenset()
    from . import bridge_runtime
    from .bridge_missions import controller_running

    gone: set[str] = set()
    absent: set[str] = set()
    waiting = {str(other["mission_id"]): other["waiting_since"] for other in members(store.db, member["group_id"])}
    for row in store.db.execute(f"SELECT DISTINCT mission_id FROM operations WHERE status IN {_ACTIVE}"):
        waiting.setdefault(str(row["mission_id"]), None)
    for other_id, since in waiting.items():
        if other_id == mission_id:
            continue
        operations = store.db.execute(
            f"SELECT id,status,process_pid,process_start FROM operations WHERE mission_id=? AND status IN {_ACTIVE}", (other_id,)).fetchall()
        if (not operations and since is None) or controller_running(other_id):
            continue
        absent.add(other_id)
        for operation in operations:
            pid, start = operation["process_pid"], operation["process_start"]
            if not pid or not start:
                if operation["status"] != "RUNNING":
                    gone.add(operation["id"])
            elif bridge_runtime._process_start_token(int(pid)) != str(start) and not bridge_runtime._process_alive_but_unverifiable(int(pid)):
                gone.add(operation["id"])
    return frozenset(gone), frozenset(absent)
