"""Mission lookup, ordering and liveness shared by the command line, the console and the switcher.

``resolve_mission_ref`` turns an ID, a unique ID prefix, a unique name or the current folder into one mission ID.
``order_missions`` is the single order used by ``mission list``, ``missions`` and the ambiguity
errors. ``mission_live`` says whether a mission has a controller or a provider station. The
database reads go through named ``BridgeStore`` methods (``mission_id_if_exists``,
``missions_with_id_prefix``, ``missions_named``, ``missions_newest_first``); this module holds no SQL.

``bridge`` re-exports these names, so ``bridge.resolve_mission_ref`` keeps working.
"""

from __future__ import annotations

import os
import re
import socket
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .bridge_states import FINISHED_MISSION_STATUSES, LIVE_MISSION_STATUSES, CONTROLLED_MISSION_STATUSES
from .bridge_store import controller_running

if TYPE_CHECKING:
    from .bridge_store import BridgeStore


MIN_MISSION_PREFIX = 3


class MissionNotFound(ValueError):
    """No saved mission matches the given ID or prefix."""


class NoMissionInFolder(ValueError):
    """The current folder has no mission the command can use (none, or only finished ones)."""


class MissionAmbiguous(ValueError):
    """An ID prefix, a name or a folder matches several missions."""


# The two probes below live here, not in ``bridge_switcher``, so that ``mission list`` can order
# missions without importing curses (Windows has none) or the provider launcher.
def socket_listening(path: str | Path, timeout: float = 0.2) -> bool:
    """Whether a server accepts connections on the Unix socket ``path``; a dead socket file refuses."""
    try:
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        probe.settimeout(timeout)
        probe.connect(str(path))
    except OSError:  # refused, gone, or not answering in time
        return False
    finally:
        probe.close()
    return True


def default_station_probe(mission_id: str) -> bool:
    """Whether a tmux server is listening on this mission's station socket.

    This is for display (the mission lists), so it only connects to the socket
    in-process instead of starting a tmux client per mission. Actions that act
    on a station (close, attach, switch) check ownership themselves.
    """
    try:
        from . import bridge_sockets

        return socket_listening(bridge_sockets.mission_socket_path(mission_id))
    except (OSError, RuntimeError, ValueError):
        return False


def station_live(mission_id: str) -> bool:
    """Whether a Bridge-owned provider station is running for this mission."""
    return bool(default_station_probe(mission_id))


def mission_live(mission_id: str) -> bool:
    return controller_running(mission_id) or station_live(mission_id)


def order_missions(rows: list[Any]) -> list[Any]:
    """Missions with a controller or station first, then unfinished before finished, newest first.

    ``mission list``, ``missions`` and the ambiguity errors share this order.
    """
    newest = sorted(rows, key=lambda row: (str(row["updated_at"]), str(row["id"])), reverse=True)
    return sorted(newest, key=lambda row: (not mission_live(str(row["id"])), str(row["status"]) in FINISHED_MISSION_STATUSES))


def _stamp(value: Any) -> str:
    """``YYYY-MM-DD HH:MM:SS`` in local time for a stored UTC timestamp, or ``-``."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return "-"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def mission_choices(rows: list[Any]) -> str:
    """One line per mission with its ID, name, state and last-updated time, so look-alike missions can be told apart."""
    ordered = order_missions(rows)
    name_width = min(40, max((len(str(row["name"])[:40]) for row in ordered), default=0))
    state_width = max((len(str(row["status"])) for row in ordered), default=0)
    return "\n".join(
        f"  {str(row['id'])[:8]}  {str(row['name'])[:40]:<{name_width}}  {str(row['status']):<{state_width}}  updated {_stamp(row['updated_at'])}"
        + ("  (live)" if mission_live(str(row["id"])) else "")
        for row in ordered
    )


def missions_in_folder(store: BridgeStore, here: Path, *, column: str = "cwd") -> list[Any]:
    """Missions whose folder equals or contains ``here``, newest first.

    ``column="origin_cwd"`` compares the folder an isolated mission was created from instead of its worktree.
    """
    return [
        row
        for row in store.missions_newest_first()
        if row[column] and (here == Path(row[column]) or Path(row[column]) in here.parents)
    ]


def unfinished_in_folder(store: BridgeStore, cwd: str | Path) -> list[Any]:
    """Unfinished missions that folder inference would consider for ``cwd``, in display order."""
    here = Path(cwd).expanduser().resolve()
    return order_missions([row for row in missions_in_folder(store, here) if row["status"] not in FINISHED_MISSION_STATUSES])


def _only_active(pool: list[Any], *, running: bool) -> list[Any]:
    """The one started mission of ``pool``, or ``pool``: missions that never started do not compete with it."""
    active = [row for row in pool if row["status"] != "CREATED"]
    return active if len(active) == 1 and (not running or active[0]["status"] == "RUNNING") else pool


def _only_startable(candidates: list[Any]) -> list[Any]:
    """The one mission of ``candidates`` that ``start`` can start, or all of them; a new one comes before stopped and failed ones."""
    new = [row for row in candidates if row["status"] == "CREATED"]
    if len(new) == 1 and not any(row["status"] in CONTROLLED_MISSION_STATUSES for row in candidates):
        return new
    startable = [row for row in candidates if row["status"] not in {"RUNNING", "STOPPING"} or not controller_running(str(row["id"]))]
    return startable if len(startable) == 1 else candidates


def resolve_mission_ref(
    store: BridgeStore,
    ref: str | None,
    *,
    cwd: str | Path | None = None,
    read_only: bool = False,
    prefer_station: bool = False,
    reopen_completed: bool = False,
    station_command: bool = False,
    deleting: bool = False,
    controlling: bool = False,
    starting: bool = False,
    notify: Callable[[str], None] | None = None,
) -> str:
    """Return the full mission ID for an ID, a unique ID prefix, a unique name (exact text), or the current folder.

    With no ``ref`` the single unfinished mission whose folder equals or
    contains the current directory is used. A live mission (created, running,
    paused or stopping) wins over stopped or failed ones in the same folder.
    A mission in its own worktree counts for the folder it was created from, too.
    ``prefer_station`` narrows several matches to the ones with a running
    station (attach and detach). ``read_only`` lets a folder whose only
    missions are finished resolve to the finished one, so ``status`` and
    ``task list`` still work after completion. ``reopen_completed`` (task add)
    does the same for a folder whose only finished mission is COMPLETED,
    because a new task reopens a completed mission; a cancelled one never
    qualifies. ``station_command`` (attach, detach, finish, station) names a
    finished mission as having no station instead of suggesting follow-up work.
    ``deleting`` refuses a reused name, and a name that reads like an ID prefix.
    Missions that never started do not compete with the only started one for a
    ``read_only`` command, nor with the only running one for a ``controlling``
    command (rotation, pause, stop, cancel). ``starting`` takes the only mission
    that can be started, or the only new one beside stopped and failed ones. ``notify`` is told about the missions that were passed over.
    """
    if ref:
        exact = store.mission_id_if_exists(ref)
        if exact is not None:
            return exact
        named = store.missions_named(ref)
        if not deleting:
            named = [row for row in named if row["status"] not in FINISHED_MISSION_STATUSES] or named  # a reused name means the open mission
        if len(ref) < MIN_MISSION_PREFIX and not named:
            raise ValueError(f"mission ID prefix {ref!r} is too short, and no mission has this name (use at least {MIN_MISSION_PREFIX} characters); run llm-bridge mission list")
        rows = store.missions_with_id_prefix(ref) if len(ref) >= MIN_MISSION_PREFIX else []
        if deleting and named and not rows and re.fullmatch(r"[0-9a-f]+", ref):
            raise MissionNotFound(f"no mission ID begins with {ref!r}; a mission has this name, pass its ID to delete it:\n{mission_choices(named)}")
        known = {str(row["id"]) for row in rows}
        rows = [*rows, *(row for row in named if str(row["id"]) not in known)]
        if not rows:
            raise MissionNotFound(f"no mission matches {ref!r}; run llm-bridge mission list")
        if len(rows) > 1:
            raise MissionAmbiguous(f"mission {'name or ID prefix' if named else 'ID prefix'} {ref!r} is ambiguous; pass the ID; matches:\n{mission_choices(rows)}")
        return str(rows[0]["id"])
    here = Path(cwd if cwd is not None else Path.cwd()).expanduser().resolve()
    in_folder = missions_in_folder(store, here)
    created_here = missions_in_folder(store, here, column="origin_cwd")
    candidates = list({row["id"]: row for row in (*in_folder, *created_here) if row["status"] not in FINISHED_MISSION_STATUSES}.values())
    live = [row for row in candidates if row["status"] in LIVE_MISSION_STATUSES]
    competing = candidates if starting else live or candidates
    if starting:
        pool = _only_startable(competing)
    else:
        pool = _only_active(competing, running=controlling) if read_only or controlling else competing
    if prefer_station and len(pool) > 1:
        with_station = [row for row in pool if station_live(str(row["id"]))]
        pool = with_station or pool
    if len(pool) == 1:
        others = [row for row in competing if row["id"] != pool[0]["id"]]
        if others and notify is not None:
            names = ", ".join(f"{str(row['id'])[:8]} \"{str(row['name'])[:40]}\" ({str(row['status']).lower()})" for row in order_missions(others)[:5])
            notify(f"using mission {str(pool[0]['id'])[:8]}; also in this folder: {names}{f' and {len(others) - 5} more' if len(others) > 5 else ''}")
        return str(pool[0]["id"])
    if not pool:
        finished = [row for row in in_folder or created_here if row["status"] in FINISHED_MISSION_STATUSES]
        if read_only and len(finished) == 1:
            return str(finished[0]["id"])
        if read_only and finished:
            raise MissionAmbiguous(f"several finished missions match folder {here}; pass --mission ID:\n{mission_choices(finished)}")
        completed = [row for row in finished if row["status"] == "COMPLETED"]
        if reopen_completed and len(completed) == 1:
            return str(completed[0]["id"])
        if reopen_completed and len(completed) > 1:
            raise MissionAmbiguous(f"several completed missions match folder {here}; pass --mission ID:\n{mission_choices(completed)}")
        if finished:
            newest = order_missions(finished)[0]
            short = str(newest["id"])[:8]
            if station_command:
                raise ValueError(f"mission {short} in folder {here} is {str(newest['status']).lower()} and has no station · llm-bridge status shows its result")
            if newest["status"] == "COMPLETED":
                follow_up = f"add follow-up work, which reopens it, with: llm-bridge task add --mission {short} --prompt \"...\" or create a new mission with: llm-bridge mission create --prompt \"...\""
            else:
                follow_up = "create a new mission with: llm-bridge mission create --prompt \"...\""
            raise NoMissionInFolder(f"mission {short} in folder {here} is finished ({str(newest['status']).lower()}); {follow_up}")
        raise NoMissionInFolder(f"no unfinished mission for folder {here}; pass --mission ID (see llm-bridge mission list) or create one with: llm-bridge mission create --prompt \"...\"")
    raise MissionAmbiguous(f"several missions match folder {here}; pass --mission ID:\n{mission_choices(pool)}")
