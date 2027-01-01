"""Transactional persistence for LLM Bridge missions and task operations."""

from __future__ import annotations

try:  # POSIX-only; Windows runs only the remote client (docs/distributed/DECISIONS.md)
    import fcntl
except ImportError:  # pragma: no cover - exercised on Windows CI
    fcntl = None  # type: ignore[assignment]
import glob
import json
import os
import re
import shlex
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Iterator

from . import bridge_group_store
from . import bridge_verifier_result
from .bridge_states import (
    ACTIVE_OPERATION_STATUSES, ENDED_MISSION_STATUSES, FINISHED_MISSION_STATUSES, FINISHED_TASK_STATUSES,
    AUTONOMY_ABORT_EXIT_CODE, DELETABLE_MISSION_STATUSES, HALTED_MISSION_STATUSES, MISSION_STATES, MISSION_TRANSITIONS, OPERATOR_DECLINED_EXIT_CODE, REOPENED_MISSION_STATUS, TASK_STATES, TASK_TRANSITIONS,
)
from .bridge_vocab import mission_mode
from .bridge_vocab import normalize_event_data
from .bridge_vocab import status_label


if TYPE_CHECKING:
    import sqlite3

SCHEMA_VERSION = 11
# Written into every event row. It is independent of SCHEMA_VERSION: index-only
# schema changes do not change what an event row means.
EVENT_SCHEMA_VERSION = 7
# <suffix after the database file name>: ".v6-20260101T000000Z.bak", with an optional "-N" for a second backup in one second.
_BACKUP_NAME = re.compile(r"\.v(\d+)-(\d{8}T\d{6}Z(?:-\d+)?)\.bak")
REJECTION_REASON_LIMIT = 2000
MAX_PROPOSAL_BYTES = 64 * 1024
MAX_PROPOSALS_PER_OPERATION = 20

# Retention of controller bookkeeping events (see BridgeStore.prune_plumbing_events).
HEARTBEAT_RETENTION_SECONDS = 3600
CAPACITY_REFRESH_FULL_SECONDS = 3600
# Event kinds the controller writes on every pass of a capacity wait. Within the last hour all of
# them are kept; older ones are thinned to the last row in each 10-minute bucket, like capacity refreshes.
THINNED_EVENT_KINDS = ("capacity-refresh", "provider-wait", "provider-selection")
# Finished commands are only the record of what was asked; the command-applied/-rejected events stay.
COMMAND_RETENTION_SECONDS = 30 * 86400
# Largest command result copied into a command-applied/-rejected event (the commands table keeps the whole result).
COMMAND_EVENT_RESULT_BYTES = 4096
# Upper bound for one event payload; a larger payload keeps every field but with long values shortened.
EVENT_PAYLOAD_BYTES = 65_536
EVENT_VALUE_CHARS = 2000


def rotation_label(providers: Any, routes: Any) -> str:
    """The comma-separated rotation a mission uses: routes win over providers."""
    def names(value: Any) -> list[str]:
        return [item.strip() for item in str(value or "").split(",") if item.strip()]

    return ",".join(names(routes) or names(providers))


def _with_mode(config: dict[str, Any]) -> dict[str, Any]:
    """The mission config with ``mode`` (native, background or headless) added next to the two saved booleans."""
    config["mode"] = mission_mode(config)
    return config


class SchemaTooNew(RuntimeError):
    """The database was written by a newer llm-bridge than this one (``llm-bridge`` exits with status 4)."""


class TransitionError(ValueError):
    """A requested mission/task transition violates the durable state model."""


class TaskNotFound(TransitionError):
    """The mission has no task with the number or ID that was named (the command line exits 3)."""


def mission_transition_message(mission_id: str, old: str, new: str, *, verb: str = "") -> str:
    """Operator-facing wording for a refused mission state change; ``verb`` names the refused action (default: resumed)."""
    short = str(mission_id)[:8]
    if old == "COMPLETED":
        return f"mission {short} is finished (completed); add a task with: llm-bridge task add --prompt \"...\" to continue it"
    if old == "CANCELLED":
        return f"mission {short} was cancelled and cannot be {verb or ('resumed' if new == 'RUNNING' else 'changed')}; create a new mission with: llm-bridge mission create --prompt \"...\""
    if new == "PAUSED":
        return f"mission {short} is {old.lower()}, not running, so there is nothing to pause"
    return f"mission {short} is {old.lower()} and cannot become {new.lower()}"


def mission_delete_refusal(mission_id: str, status: str) -> str:
    """The message for `mission delete` on a mission that is running, paused or stopping."""
    short = str(mission_id)[:8]
    if status == "STOPPING":
        return f"mission {short} is still stopping, so it cannot be deleted yet; retry shortly, or wait for it with: llm-bridge wait {short} --for stopped"
    return (f"mission {short} is {status.lower()}, so it cannot be deleted; stop it with: llm-bridge stop --mission {short} "
            f"(or end it with: llm-bridge cancel --mission {short}), then delete it")


_HEADING_MARKERS = re.compile(r"^\s*#{1,6}(?:\s+|$)")


def derive_title(prompt: str, fallback: str = "", limit: int = 100) -> str:
    """Title from the first non-empty prompt line without Markdown heading markers.

    The stored prompt is never altered; only this display title is derived.
    """
    for line in prompt.splitlines():
        text = _HEADING_MARKERS.sub("", line).strip()
        if text:
            return text[:limit]
    return fallback


def derive_mission_name(prompt: str, fallback: str = "", limit: int = 40) -> str:
    """Default mission name: the first prompt line, cut at a word boundary under ``limit`` characters.

    A line that fits is kept whole; a cut line ends in an ellipsis so it never looks complete.
    The first word is kept even when it alone is longer than ``limit``.
    """
    title = derive_title(prompt, fallback, limit=10_000)
    if len(title) <= limit:
        return title
    kept = title[: limit - 1].rsplit(None, 1)[0] if " " in title[: limit - 1] else title[: limit - 1]
    return kept.rstrip(" ,;:.-") + "…"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_state_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    override = env.get("LLM_BRIDGE_STATE_DIR")
    if override:
        return Path(override).expanduser()
    state_home = Path(env.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    return state_home / "llm-tools" / "llm-bridge"


def store_path(env: dict[str, str] | None = None) -> Path:
    """The mission database file inside the state directory (``default_state_dir``)."""
    return default_state_dir(env) / "bridge.sqlite3"


DRAFT_MAX_AGE_SECONDS = 14 * 24 * 3600


def prune_old_drafts(*, now: float | None = None, max_age_seconds: float = DRAFT_MAX_AGE_SECONDS) -> int:
    """Delete regular files in the private drafts directory older than `max_age_seconds`.

    Drafts hold operator-written task text kept for crash recovery. Symlinks
    and subdirectories are never followed or removed. Returns the count removed;
    any filesystem error is ignored because pruning is housekeeping.
    """
    directory = default_state_dir() / "drafts"
    cutoff = (time.time() if now is None else now) - max_age_seconds
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue
    return removed


def _sqlite_uri_path(path: str | Path) -> str:
    """Escape a file path for a SQLite ``file:`` URI.

    Only ``%``, ``?`` and ``#`` have a meaning in the path part of the URI, so they are the only characters
    escaped here. This avoids importing ``urllib.parse`` for every read-only open.
    """
    return str(path).replace("%", "%25").replace("?", "%3f").replace("#", "%23")


def repository_identity(cwd: str | Path) -> str:
    """Resolve a directory to its Git worktree root, falling back to the path."""
    import subprocess  # loaded when a mission is created; the read commands never need it

    path = Path(cwd).expanduser().resolve(strict=True)
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return str(path)
    if result.returncode == 0 and result.stdout.strip():
        return str(Path(result.stdout.strip()).resolve())
    return str(path)


def _count_statements(row: str, sign: str) -> list[str]:
    """Statements that add (``sign='1'``) or remove (``'-1'``) one task row's contribution to ``mission_task_counts``.

    ``row`` is ``NEW`` or ``OLD``. A task counts toward ``status`` and ``criteria``
    when it is part of the queue: operator-created, or an accepted proposal.
    """
    effective = f"({row}.origin='operator' OR {row}.proposal_status='ACCEPTED')"
    head = "INSERT INTO mission_task_counts(mission_id,scope,key,n) SELECT "
    tail = " ON CONFLICT(mission_id,scope,key) DO UPDATE SET n=n+excluded.n"
    length = f"{sign}*json_array_length({row}.acceptance_json)"
    return [
        f"{head}{row}.mission_id,'all','total',{sign} WHERE 1{tail}",
        f"{head}{row}.mission_id,'status',{row}.status,{sign} WHERE {effective}{tail}",
        f"{head}{row}.mission_id,'proposal',{row}.proposal_status,{sign} WHERE {row}.origin='agent-proposal'{tail}",
        f"{head}{row}.mission_id,'criteria','total',{length} WHERE {effective}{tail}",
        f"{head}{row}.mission_id,'criteria','verified',{length} WHERE {effective} AND {row}.status='COMPLETED'{tail}",
    ]


def _trigger(name: str, event: str, statements: list[str], when: str = "") -> str:
    body = "".join(f" {statement};" for statement in statements)
    return f"CREATE TRIGGER {name} AFTER {event} ON tasks{(' WHEN ' + when) if when else ''} BEGIN{body} END"


_TASK_COUNT_TRIGGERS: tuple[str, ...] = (
    _trigger("tasks_counts_insert", "INSERT", _count_statements("NEW", "1")),
    _trigger(
        "tasks_counts_update", "UPDATE OF status,origin,proposal_status,acceptance_json",
        _count_statements("OLD", "-1") + _count_statements("NEW", "1"),
        "OLD.status IS NOT NEW.status OR OLD.origin IS NOT NEW.origin OR OLD.proposal_status IS NOT NEW.proposal_status "
        "OR OLD.acceptance_json IS NOT NEW.acceptance_json",
    ),
    _trigger("tasks_counts_delete", "DELETE", _count_statements("OLD", "-1")),
)


_BASE_SCHEMA: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS missions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    objective TEXT NOT NULL,
    cwd TEXT NOT NULL,
    repo_identity TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    isolation TEXT NOT NULL DEFAULT 'none',
    origin_cwd TEXT,
    branch TEXT,
    base_commit TEXT,
    worktree_path TEXT,
    origin_branch TEXT
)""",
    """CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    original_prompt TEXT NOT NULL,
    prompt TEXT NOT NULL,
    pending_json TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL DEFAULT 0,
    ordering INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'QUEUED',
    revision INTEGER NOT NULL DEFAULT 1,
    acceptance_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT 'operator',
    proposal_status TEXT NOT NULL DEFAULT 'NONE',
    proposed_by_operation TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, depends_on),
    CHECK (task_id != depends_on)
)""",
    """CREATE TABLE IF NOT EXISTS amendments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    changes_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    applied_at TEXT,
    UNIQUE(task_id, revision)
)""",
    """CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    iteration INTEGER NOT NULL,
    station TEXT NOT NULL,
    route_id TEXT,
    model TEXT,
    pane_id TEXT,
    process_pid INTEGER,
    process_start TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    logs_path TEXT,
    native_session_id TEXT,
    restoration_state TEXT NOT NULL DEFAULT 'unknown',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    f"""CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    task_id INTEGER,
    operation_id TEXT,
    schema_version INTEGER NOT NULL DEFAULT {EVENT_SCHEMA_VERSION},
    kind TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED',
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS managed_processes (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    process_pid INTEGER,
    process_start TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS events_mission_id ON events(mission_id, id)""",
    """CREATE INDEX IF NOT EXISTS tasks_mission_state_order ON tasks(mission_id, status, priority DESC, ordering, id)""",
    """CREATE INDEX IF NOT EXISTS commands_mission_queue ON commands(mission_id,status,created_at)""",
    """CREATE INDEX IF NOT EXISTS operations_mission_logs_path ON operations(mission_id,logs_path)""",
    """CREATE INDEX IF NOT EXISTS operations_mission_history ON operations(mission_id)""",
    """CREATE INDEX IF NOT EXISTS operations_task_history ON operations(task_id)""",
    """CREATE INDEX IF NOT EXISTS commands_mission_fifo ON commands(mission_id,status)""",
    """CREATE INDEX IF NOT EXISTS managed_processes_mission_status ON managed_processes(mission_id,status,created_at)""",
    *bridge_group_store.TABLES,
)


class BridgeStore(bridge_group_store.GroupWrites):
    """Single SQLite source of truth for missions, tasks, events and operations.

    SQLite WAL plus FULL synchronous commits make each state transition and its
    event record durable together. The enclosing state directory is private;
    callers may open independent instances from different processes.
    """

    def __init__(self, path: str | Path | None = None, *, readonly: bool = False) -> None:
        """Open the store, creating or migrating the database when it is behind.

        ``readonly=True`` is for read paths (status, events, lists, home): it opens
        the file with ``mode=ro`` so no write lock is taken and nothing is written,
        and it refuses writes. It falls back to a normal open only when the
        database is missing or its schema is behind, because that open must create
        or migrate it.
        """
        self.path = Path(path) if path is not None else store_path()
        self.path = self.path.expanduser().absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_info = self.path.parent.stat()
        if parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) & 0o077:
            hint = f" · fix with: chmod 700 {shlex.quote(str(self.path.parent))}" if parent_info.st_uid == os.getuid() else ""
            raise PermissionError(f"Bridge state directory must be owned by this user and private: {self.path.parent}{hint}")
        self.readonly = False
        self.migration_backup: Path | None = None  # set when this open migrated the schema (see _backup_before_migration)
        import sqlite3  # imported on first open so commands that never open a store do not load it

        if readonly and self.path.exists():
            reader = self._open_readonly()
            if reader is not None:
                self.db = reader
                self.readonly = True
                return
        self.db = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=10000")
        self._initialize()
        self._secure_sqlite_files()
        self._files_secured = False  # the first write transaction secures once more, for files that write creates

    def _open_readonly(self) -> sqlite3.Connection | None:
        """A read-only connection to a database at the current schema, else ``None``."""
        import sqlite3

        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(f"file:{_sqlite_uri_path(self.path)}?mode=ro", uri=True, timeout=10.0, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=10000")
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
            if version == SCHEMA_VERSION:
                db.execute("PRAGMA query_only=ON")
                return db
        except sqlite3.Error:
            pass
        if db is not None:
            db.close()
        return None

    def _user_version(self) -> int:
        return int(self.db.execute("PRAGMA user_version").fetchone()[0])

    def _initialize(self) -> None:
        """Bring the schema up to date; a database already at the current version is not written to.

        Every command and every console refresh opens a store. Running the
        migration statements each time cost two write transactions (about 25 ms
        at 6k tasks, 250 ms at 60k) plus WAL traffic for no change, so the
        migration runs only when ``user_version`` is behind ``SCHEMA_VERSION``.
        """
        current_version = self._user_version()
        if current_version > SCHEMA_VERSION:
            raise self._schema_too_new(current_version)
        if current_version == SCHEMA_VERSION:
            if not bridge_group_store.exists(self.db):  # version 11 as it was before the group tables joined it
                with self._transaction():
                    for statement in bridge_group_store.TABLES:
                        self.db.execute(statement)
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have migrated while this one waited for the write lock.
            current_version = self._user_version()
            if current_version > SCHEMA_VERSION:
                raise self._schema_too_new(current_version)
            if current_version < SCHEMA_VERSION:
                self._backup_before_migration(current_version)
                self._migrate(current_version)
                self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        self._secure_sqlite_files()

    def _backups(self) -> list[tuple[str, int, Path]]:
        """Backups made next to this database, as (UTC timestamp, schema version before the migration, path), oldest first."""
        found: list[tuple[str, int, Path]] = []
        for candidate in self.path.parent.glob(f"{glob.escape(self.path.name)}.v*-*.bak"):
            match = _BACKUP_NAME.fullmatch(candidate.name[len(self.path.name):])
            if match:
                found.append((match.group(2), int(match.group(1)), candidate))
        return sorted(found)

    def _schema_too_new(self, found: int) -> SchemaTooNew:
        """The refusal for a database newer than ``SCHEMA_VERSION``; names the newest backup this llm-bridge can open."""
        usable = [path for _stamp, version, path in self._backups() if version <= SCHEMA_VERSION]
        advice = (f"upgrade llm-tools, or restore the backup {usable[-1]} made before the upgrade (copy it over {self.path})"
                  if usable else f"upgrade llm-tools (no backup of {self.path} was found next to it)")
        return SchemaTooNew(f"this Bridge database is schema {found} but this llm-bridge understands up to {SCHEMA_VERSION}; {advice}")

    def _backup_before_migration(self, old_version: int) -> None:
        """Copy the database to ``<name>.v<old>-<UTC timestamp>.bak`` (0600) before a migration changes it.

        Runs inside the migration's write transaction, so the copy is the last committed state and
        no other process can change it meanwhile. A database with no tables yet is new and has nothing to
        keep. The path is kept in ``migration_backup`` and appended to ``migrations.log``
        beside the database.
        """
        import sqlite3

        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone() is None:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = self.path.with_name(f"{self.path.name}.v{old_version}-{stamp}.bak")
        counter = 0
        while True:
            try:
                descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                counter += 1
                target = self.path.with_name(f"{self.path.name}.v{old_version}-{stamp}-{counter}.bak")
        os.close(descriptor)
        # A second, read-only connection reads the last committed state while this one holds the write
        # lock. (Backing up from the connection that holds the lock waits on itself forever.)
        source = sqlite3.connect(f"file:{_sqlite_uri_path(self.path)}?mode=ro", uri=True, timeout=10.0)
        copy = sqlite3.connect(target)
        try:
            source.backup(copy)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        finally:
            copy.close()
            source.close()
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        target.chmod(0o600)
        self.migration_backup = target
        line = f"{utc_now()} schema {old_version} -> {SCHEMA_VERSION}; backup {target}\n"
        log = os.open(self.path.with_name("migrations.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(log, line.encode("utf-8"))
        finally:
            os.close(log)

    def _migrate(self, current_version: int) -> None:
        """Create missing tables, columns and indexes, then run the one-time data backfills."""
        for statement in _BASE_SCHEMA:
            self.db.execute(statement)
        self._ensure_column("missions", "config_json", "TEXT NOT NULL DEFAULT '{}'" )
        # Schema 11 (ORCH-001): a mission may run in its own git worktree. ``cwd`` and ``repo_identity``
        # then name that worktree, so the one-active-mission index below is per effective directory.
        self._ensure_column("missions", "isolation", "TEXT NOT NULL DEFAULT 'none'")
        for column in ("origin_cwd", "branch", "base_commit", "worktree_path", "origin_branch"):
            self._ensure_column("missions", column, "TEXT")
        self._ensure_column("tasks", "original_prompt", "TEXT NOT NULL DEFAULT ''")
        self._ensure_column("tasks", "ordinal", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("tasks", "origin", "TEXT NOT NULL DEFAULT 'operator'")
        self._ensure_column("tasks", "proposal_status", "TEXT NOT NULL DEFAULT 'NONE'")
        self._ensure_column("tasks", "proposed_by_operation", "TEXT")
        self._ensure_column("operations", "route_id", "TEXT")
        self._ensure_column("operations", "model", "TEXT")
        self._ensure_column("operations", "pane_id", "TEXT")
        self._ensure_column("operations", "process_pid", "INTEGER")
        self._ensure_column("operations", "process_start", "TEXT")
        self._ensure_column("operations", "native_session_id", "TEXT")
        self._ensure_column("operations", "restoration_state", "TEXT NOT NULL DEFAULT 'unknown'")
        self._ensure_column("events", "schema_version", f"INTEGER NOT NULL DEFAULT {EVENT_SCHEMA_VERSION}")
        self.db.execute("CREATE INDEX IF NOT EXISTS events_mission_kind_id ON events(mission_id,kind,id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS tasks_mission_proposal_status ON tasks(mission_id,origin,proposal_status,status)")
        if current_version < 7:
            self.db.execute("UPDATE tasks SET original_prompt=prompt WHERE original_prompt=''")
            # Per-mission task numbers: rows from before schema 7 are numbered by
            # creation order (the AUTOINCREMENT id) within their mission. Rows
            # that already have an ordinal keep it, so this is safe to repeat.
            self.db.execute(
                "UPDATE tasks SET ordinal=(SELECT COUNT(*) FROM tasks earlier WHERE earlier.mission_id=tasks.mission_id AND earlier.id<=tasks.id) WHERE ordinal=0"
            )
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS tasks_mission_ordinal ON tasks(mission_id,ordinal)")
        if current_version < 7:
            for mission in self.db.execute("SELECT id,cwd,repo_identity FROM missions").fetchall():
                # Historical worktrees may have been removed. Preserve
                # their durable identity during migration instead of
                # making the database impossible to open.
                try:
                    identity = repository_identity(mission["cwd"])
                except (OSError, RuntimeError, ValueError):
                    identity = str(mission["repo_identity"] or mission["cwd"])
                self.db.execute("UPDATE missions SET repo_identity=? WHERE id=?", (identity, mission["id"]))
            self.db.execute("DROP INDEX IF EXISTS one_active_mission_per_worktree")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_mission_per_worktree ON missions(repo_identity) WHERE status IN ('RUNNING','PAUSED','STOPPING')")
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_unresolved_operation_per_task ON operations(task_id) WHERE status IN ('INTENT','PREPARED','RUNNING')")
        if current_version < 8:
            # A task's or operation's recent history reads a bounded slice of its own
            # events, not the mission's whole log. Mission-level events (heartbeats,
            # capacity refreshes) carry neither column, so the partial indexes stay small.
            self.db.execute("CREATE INDEX IF NOT EXISTS events_task_id ON events(task_id,id) WHERE task_id IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS events_operation_id ON events(operation_id,id) WHERE operation_id IS NOT NULL")
        if current_version < 9:
            # The status page reads one bounded slice of a mission's tasks (queue order or
            # task-list order) and maintained counters, so its cost no longer grows with
            # the length of the queue.
            self.db.execute("CREATE INDEX IF NOT EXISTS tasks_mission_page ON tasks(mission_id,priority DESC,ordering,id)")
            self.db.execute("CREATE INDEX IF NOT EXISTS tasks_mission_ordering ON tasks(mission_id,ordering,id)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS mission_task_counts ("
                "mission_id TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (mission_id,scope,key)) WITHOUT ROWID"
            )
            for trigger in ("tasks_counts_insert", "tasks_counts_update", "tasks_counts_delete"):
                self.db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            self.rebuild_task_counts()
            for statement in _TASK_COUNT_TRIGGERS:
                self.db.execute(statement)
        if current_version < 10:
            # Home screen and mission list: the one running/ready task of each mission,
            # and each mission's newest operation, without reading every task or operation.
            self.db.execute("CREATE INDEX IF NOT EXISTS tasks_current ON tasks(mission_id,status) WHERE status IN ('RUNNING','VERIFYING','READY')")
            self.db.execute("CREATE INDEX IF NOT EXISTS operations_mission_recent ON operations(mission_id,created_at DESC,id DESC)")

    def rebuild_task_counts(self) -> None:
        """Recompute ``mission_task_counts`` from the tasks table (the migration backfill, and a repair)."""
        effective = "(origin='operator' OR proposal_status='ACCEPTED')"
        self.db.execute("DELETE FROM mission_task_counts")
        self.db.execute("INSERT INTO mission_task_counts SELECT mission_id,'all','total',COUNT(*) FROM tasks GROUP BY mission_id")
        self.db.execute(f"INSERT INTO mission_task_counts SELECT mission_id,'status',status,COUNT(*) FROM tasks WHERE {effective} GROUP BY mission_id,status")
        self.db.execute("INSERT INTO mission_task_counts SELECT mission_id,'proposal',proposal_status,COUNT(*) FROM tasks WHERE origin='agent-proposal' GROUP BY mission_id,proposal_status")
        self.db.execute(f"INSERT INTO mission_task_counts SELECT mission_id,'criteria','total',COALESCE(SUM(json_array_length(acceptance_json)),0) FROM tasks WHERE {effective} GROUP BY mission_id")
        self.db.execute(
            "INSERT INTO mission_task_counts SELECT mission_id,'criteria','verified',COALESCE(SUM(json_array_length(acceptance_json)),0) "
            f"FROM tasks WHERE {effective} AND status='COMPLETED' GROUP BY mission_id"
        )

    def task_counters(self, mission_id: str) -> dict[str, Any]:
        """Maintained task totals for a mission, read from one primary-key range.

        ``status`` and ``proposal`` map a state to its task count (states with no
        tasks are absent, as in a ``GROUP BY``). ``total`` counts every task of the
        mission. ``criteria_total`` and ``criteria_verified`` sum acceptance
        criteria over queue tasks, the latter over completed ones.
        """
        status: dict[str, int] = {}
        proposal: dict[str, int] = {}
        other: dict[tuple[str, str], int] = {}
        for row in self.db.execute("SELECT scope,key,n FROM mission_task_counts WHERE mission_id=?", (mission_id,)):
            scope, key, count = str(row[0]), str(row[1]), int(row[2])
            if scope == "status" and count > 0:
                status[key] = count
            elif scope == "proposal" and count > 0:
                proposal[key] = count
            else:
                other[(scope, key)] = count
        return {
            "status": status,
            "proposal": proposal,
            "total": other.get(("all", "total"), 0),
            "criteria_total": other.get(("criteria", "total"), 0),
            "criteria_verified": other.get(("criteria", "verified"), 0),
        }

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        columns = {str(row[1]) for row in self.db.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    _files_secured = False

    def _secure_sqlite_files(self) -> None:
        """Restrict the database and its WAL/shared-memory files to the owner.

        Opening the store creates all three files and secures them; SQLite gives a recreated WAL file the
        database file's mode, so one pass after this connection's first write is enough. Repeating the three
        stat/chmod calls after every transaction cost an idle controller dozens of system calls per second.
        """
        if self._files_secured:
            return
        for path in (self.path, Path(str(self.path) + "-wal"), Path(str(self.path) + "-shm")):
            try:
                if path.exists():
                    path.chmod(0o600)
            except OSError:
                pass
        if not self.readonly:
            self._files_secured = True

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if self.db.in_transaction:
            savepoint = "bridge_" + uuid.uuid4().hex
            self.db.execute(f"SAVEPOINT {savepoint}")
            try:
                yield
                self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                self._secure_sqlite_files()
                raise
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            self._secure_sqlite_files()
            raise
        self._secure_sqlite_files()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    @classmethod
    def _shortened_event_data(cls, data: dict[str, Any], payload_bytes: int) -> dict[str, Any]:
        """``data`` with long strings cut and lists and dicts replaced by a cut JSON summary; no field is dropped."""
        def short(value: Any) -> Any:
            text = value if isinstance(value, str) else cls._json(value)
            if isinstance(value, (bool, int, float)) or value is None or len(text) <= EVENT_VALUE_CHARS:
                return value
            return f"{text[:EVENT_VALUE_CHARS]}…[truncated, {len(text)} chars]"

        result = {key: short(value) for key, value in data.items()}
        result.update(truncated=True, payload_bytes=payload_bytes)
        if len(cls._json(result).encode("utf-8")) > EVENT_PAYLOAD_BYTES:  # very many fields: keep the names only
            result = {"truncated": True, "payload_bytes": payload_bytes, "fields": sorted(data)[:200]}
        return result

    def _event(
        self,
        mission_id: str,
        kind: str,
        data: dict[str, Any],
        *,
        task_id: int | None = None,
        operation_id: str | None = None,
    ) -> None:
        encoded = self._json(data)
        # Encoding costs a copy, so it is done only when the payload could exceed the cap in bytes: a character
        # is at most 4 bytes, and a payload with at most cap/4 characters cannot.
        if len(encoded) * 4 > EVENT_PAYLOAD_BYTES and len(encoded.encode("utf-8")) > EVENT_PAYLOAD_BYTES:
            encoded = self._json(self._shortened_event_data(data, len(encoded.encode("utf-8"))))
        self.db.execute(
            "INSERT INTO events(mission_id,task_id,operation_id,schema_version,kind,data_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (mission_id, task_id, operation_id, EVENT_SCHEMA_VERSION, kind, encoded, utc_now()),
        )

    def mission_id_if_exists(self, mission_id: str) -> str | None:
        """The ID itself when a mission has exactly this ID, else ``None``."""
        row = self.db.execute("SELECT id FROM missions WHERE id=?", (mission_id,)).fetchone()
        return None if row is None else str(row["id"])

    def missions_with_id_prefix(self, prefix: str) -> list[sqlite3.Row]:
        """Missions (id, name, status, updated_at) whose ID starts with ``prefix``."""
        return self.db.execute(
            "SELECT id,name,status,updated_at FROM missions WHERE substr(id,1,?)=?", (len(prefix), prefix)
        ).fetchall()

    def missions_named(self, name: str) -> list[sqlite3.Row]:
        """Missions (id, name, status, updated_at) with exactly this name."""
        return self.db.execute("SELECT id,name,status,updated_at FROM missions WHERE name=?", (name,)).fetchall()

    def missions_newest_first(self) -> list[sqlite3.Row]:
        """Every mission (id, name, status, cwd, origin_cwd, updated_at), most recently updated first."""
        return self.db.execute("SELECT id,name,status,cwd,origin_cwd,updated_at FROM missions ORDER BY updated_at DESC,id").fetchall()

    def _mission_row(self, mission_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM missions WHERE id=?", (mission_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown mission: {str(mission_id)[:8]}")
        return row

    def _task_row(self, task_id: int) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown task: {task_id}")
        return row

    def _dependencies_complete(self, task_id: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM task_dependencies d JOIN tasks prerequisite ON prerequisite.id=d.depends_on WHERE d.task_id=? AND prerequisite.status!='COMPLETED' LIMIT 1",
            (task_id,),
        ).fetchone() is None

    def _task_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return self._task_dicts([row])[0]

    def _task_dicts(self, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        """Task dictionaries for ``rows`` with their dependencies read in batches, not one query per task."""
        tasks = []
        for row in rows:
            task = dict(row)
            task["acceptance"] = json.loads(task.pop("acceptance_json"))
            task["evidence"] = json.loads(task.pop("evidence_json"))
            task["pending"] = json.loads(task.pop("pending_json"))
            task["status_label"] = status_label(task["status"])
            tasks.append(task)
        dependencies: dict[int, list[tuple[int, int]]] = {int(task["id"]): [] for task in tasks}
        ids = list(dependencies)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for task_id, depends_on, ordinal in self.db.execute(
                "SELECT d.task_id, d.depends_on, t.ordinal FROM task_dependencies d JOIN tasks t ON t.id=d.depends_on "
                f"WHERE d.task_id IN ({marks}) ORDER BY d.task_id, d.depends_on",
                chunk,
            ):
                dependencies[int(task_id)].append((int(depends_on), int(ordinal)))
        for task in tasks:
            found = dependencies[int(task["id"])]
            task["depends_on"] = [dep for dep, _ in found]
            task["depends_on_ordinals"] = sorted(ordinal for _, ordinal in found)
        bridge_verifier_result.attach(self.db, tasks)
        return tasks

    def _next_ordinal(self, mission_id: str) -> int:
        """The next per-mission task number. Tasks are never deleted, so numbers are never reused."""
        return int(self.db.execute("SELECT COALESCE(MAX(ordinal),0)+1 FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0])

    def task_by_ordinal(self, mission_id: str, ordinal: int) -> dict[str, Any]:
        """The mission's task with this per-mission number, or a TransitionError naming the valid range."""
        self._mission_row(mission_id)
        row = self.db.execute("SELECT * FROM tasks WHERE mission_id=? AND ordinal=?", (mission_id, int(ordinal))).fetchone()
        if row is not None:
            return self._task_dict(row)
        count = int(self.db.execute("SELECT COUNT(*) FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0])
        short = str(mission_id)[:8]
        if count == 0:
            raise TaskNotFound(f"mission {short} has no tasks; there is no task {ordinal}")
        highest = int(self.db.execute("SELECT MAX(ordinal) FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0])
        span = "task 1" if highest == 1 else f"tasks 1\u2013{highest}"
        raise TaskNotFound(f"mission {short} has {span}; there is no task {ordinal}")

    def create_mission(
        self,
        name: str,
        objective: str,
        *,
        cwd: str | Path,
        mission_id: str | None = None,
        initial_prompt: str | None = None,
        initial_acceptance: list[str] | tuple[str, ...] = (),
        config: dict[str, Any] | None = None,
        isolation: dict[str, Any] | None = None,
        group: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        """Create a mission; ``cwd`` is its effective working directory.

        ``isolation`` (from ``bridge_isolation.prepare``) records that ``cwd`` is a worktree of
        ``origin_cwd``; the one-active-mission rule applies to ``cwd``, not to the source repository.
        """
        import sqlite3

        if not name.strip() or not objective:
            raise ValueError("mission name and objective must be non-empty")
        canonical_cwd = str(Path(cwd).expanduser().resolve(strict=True))
        repo_root = repository_identity(canonical_cwd)
        mid = mission_id or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", mid) or mid in {".", ".."}:
            # The id names lock files and runtime directories.
            raise ValueError("invalid mission id: use letters, digits, '_', '.' and '-' only")
        now = utc_now()
        try:
            with self._transaction():
                active = self.db.execute("SELECT id,cwd,repo_identity FROM missions WHERE status IN ('RUNNING','PAUSED','STOPPING')").fetchall()
                wanted = Path(canonical_cwd)
                owned = next((row for row in active if row["repo_identity"] == repo_root or wanted == Path(row["cwd"]) or wanted.is_relative_to(Path(row["cwd"])) or Path(row["cwd"]).is_relative_to(wanted)), None)
                if owned:
                    raise TransitionError(f"an active mission already owns worktree: {canonical_cwd}")
                self.db.execute(
                    "INSERT INTO missions(id,name,objective,cwd,repo_identity,config_json,status,created_at,updated_at,"
                    "isolation,origin_cwd,branch,base_commit,worktree_path,origin_branch) VALUES(?,?,?,?,?,?,'CREATED',?,?,?,?,?,?,?,?)",
                    (mid, name.strip(), objective, canonical_cwd, repo_root, self._json(config or {}), now, now,
                     (isolation or {}).get("isolation", "none"), (isolation or {}).get("origin_cwd"), (isolation or {}).get("branch"),
                     (isolation or {}).get("base_commit"), (isolation or {}).get("worktree_path"), (isolation or {}).get("origin_branch")),
                )
                self._event(mid, "mission-created", {"name": name.strip(), "cwd": canonical_cwd})
                task_id: int | None = None
                if initial_prompt is not None:
                    task_title = derive_title(initial_prompt, name.strip())
                    cur = self.db.execute(
                        "INSERT INTO tasks(mission_id,ordinal,title,original_prompt,prompt,acceptance_json,created_at,updated_at) VALUES(?,1,?,?,?,?,?,?)",
                        (mid, task_title, initial_prompt, initial_prompt, self._json(list(initial_acceptance)), now, now),
                    )
                    task_id = int(cur.lastrowid)  # type: ignore[arg-type]  # lastrowid is set after INSERT
                    self._event(mid, "task-added", {"title": task_title, "priority": 0}, task_id=task_id)
                if group is not None:
                    self._join_group(group[0], mid, group[1])
        except sqlite3.IntegrityError as exc:
            if "one_active_mission_per_worktree" in str(exc) or "missions.cwd" in str(exc):
                raise TransitionError(f"an active mission already owns worktree: {canonical_cwd}") from exc
            raise
        result = self.get_mission(mid)
        if task_id is not None:
            result["initial_task_id"] = task_id
        return result

    def create_mission_with_tasks(
        self,
        name: str,
        objective: str,
        tasks: list[dict[str, Any]],
        *,
        cwd: str | Path,
        config: dict[str, Any] | None = None,
        mission_id: str | None = None,
        isolation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a mission, its tasks and their dependencies in one transaction; a failure leaves nothing behind.

        Each task is ``{"id", "title", "body", "acceptance", "depends_on": [ids of tasks in this list]}``.
        """
        with self._transaction():
            mission = self.create_mission(name, objective, cwd=cwd, config=config, mission_id=mission_id, isolation=isolation)
            ids = {task["id"]: self.add_task(mission["id"], task["body"], title=task["title"], acceptance=task["acceptance"]) for task in tasks}
            for task in tasks:
                for dep in task["depends_on"]:
                    self.add_dependency(mission["id"], ids[task["id"]], ids[dep])
            result = self.get_mission(mission["id"])
        result["initial_task_id"] = ids[tasks[0]["id"]]
        return result

    def get_mission(self, mission_id: str) -> dict[str, Any]:
        result = dict(self._mission_row(mission_id))
        result["config"] = _with_mode(json.loads(result.pop("config_json")))
        return result

    def list_missions(self) -> list[dict[str, Any]]:
        result = []
        for row in self.db.execute("SELECT * FROM missions ORDER BY created_at,id"):
            item = dict(row)
            item["config"] = _with_mode(json.loads(item.pop("config_json")))
            result.append(item)
        return result

    def set_mission_status(self, mission_id: str, status: str) -> None:
        status = status.upper()
        if status not in MISSION_STATES:
            raise ValueError(f"invalid mission status: {status}")
        with self._transaction():
            mission = self._mission_row(mission_id)
            old = str(mission["status"])
            if status != old and status not in MISSION_TRANSITIONS[old]:
                raise TransitionError(mission_transition_message(mission_id, old, status))
            if status == "COMPLETED":
                counts = self.db.execute(
                    "SELECT COUNT(*) AS total, SUM(CASE WHEN status='COMPLETED' THEN 1 ELSE 0 END) AS completed, "
                    "SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) AS cancelled FROM tasks WHERE mission_id=? AND (origin='operator' OR proposal_status='ACCEPTED')",
                    (mission_id,),
                ).fetchone()
                # A cancelled task is finished (the operator dropped it), but at least one task must have completed.
                if not counts["completed"] or counts["total"] != counts["completed"] + counts["cancelled"]:
                    raise TransitionError("mission cannot complete while tasks are not complete")
            self.db.execute("UPDATE missions SET status=?,updated_at=? WHERE id=?", (status, utc_now(), mission_id))
            self._event(mission_id, "mission-status", {"from": old, "to": status})

    def add_task(
        self,
        mission_id: str,
        prompt: str,
        *,
        title: str = "",
        priority: int = 0,
        order: int | None = None,
        depends_on: list[int] | tuple[int, ...] = (),
        acceptance: list[str] | tuple[str, ...] = (),
        config_values: dict[str, Any] | None = None,
    ) -> int:
        """Add a task; ``config_values`` are saved in the same transaction (pull request feedback marks what it used)."""
        if not prompt:
            raise ValueError("task prompt must be non-empty")
        now = utc_now()
        with self._transaction():
            mission = self._mission_row(mission_id)
            if mission["status"] == "CANCELLED":
                raise TransitionError(f"mission {str(mission_id)[:8]} was cancelled; create a new mission instead of adding a task")
            next_order = int(self.db.execute("SELECT COALESCE(MAX(ordering),0)+10 FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0])
            cur = self.db.execute(
                "INSERT INTO tasks(mission_id,ordinal,title,original_prompt,prompt,priority,ordering,acceptance_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (mission_id, self._next_ordinal(mission_id), title or derive_title(prompt), prompt, prompt, int(priority), next_order if order is None else int(order), self._json(list(acceptance)), now, now),
            )
            task_id = int(cur.lastrowid)  # type: ignore[arg-type]  # lastrowid is set after INSERT
            for dep in depends_on:
                self._add_dependency_locked(mission_id, task_id, int(dep))
            self._event(mission_id, "task-added", {"title": title or derive_title(prompt), "priority": int(priority)}, task_id=task_id)
            if config_values:
                self.set_mission_config_values(mission_id, config_values, event_kind="pull-request-updated")
            if mission["status"] == "COMPLETED":
                # A finished mission takes follow-up work: it goes back to the
                # not-started state, which `start` continues from.  This is the one
                # way out of COMPLETED, so it is not in MISSION_TRANSITIONS.
                self.db.execute("UPDATE missions SET status=?,updated_at=? WHERE id=?", (REOPENED_MISSION_STATUS, now, mission_id))
                self._event(mission_id, "mission-reopened", {"from": "COMPLETED", "to": REOPENED_MISSION_STATUS, "reason": "task-added"}, task_id=task_id)
        return task_id

    def _add_dependency_locked(self, mission_id: str, task_id: int, depends_on: int) -> None:
        task = self._task_row(task_id)
        dep = self._task_row(depends_on)
        if task["mission_id"] != mission_id or dep["mission_id"] != mission_id:
            raise TransitionError("a task can only wait for a task of the same mission")
        if task["status"] in {"RUNNING", "VERIFYING"}:
            raise TransitionError(f"cannot add a dependency to {str(task['status']).lower()} task {task['ordinal']}; dependencies can change only while a task waits to run")
        if task["status"] in FINISHED_TASK_STATUSES:
            raise TransitionError(f"task {task['ordinal']} is {str(task['status']).lower()} and its dependencies can no longer change")
        if task_id == depends_on:
            raise TransitionError("a task cannot depend on itself")
        cycle = self.db.execute(
            "WITH RECURSIVE ancestors(id) AS (SELECT depends_on FROM task_dependencies WHERE task_id=? UNION SELECT d.depends_on FROM task_dependencies d JOIN ancestors a ON d.task_id=a.id) SELECT 1 FROM ancestors WHERE id=? LIMIT 1",
            (depends_on, task_id),
        ).fetchone()
        if cycle:
            raise TransitionError(f"that dependency would create a cycle: task {dep['ordinal']} already waits for task {task['ordinal']}")
        self.db.execute("INSERT OR IGNORE INTO task_dependencies(task_id,depends_on) VALUES(?,?)", (task_id, depends_on))

    def propose_task(
        self,
        mission_id: str,
        prompt: str,
        *,
        source_operation_id: str,
        title: str = "",
        priority: int = 0,
        depends_on: list[int] | tuple[int, ...] = (),
        acceptance: list[str] | tuple[str, ...] = (),
    ) -> int:
        """Store an agent-originated task proposal without scheduling it."""
        if not prompt.strip() or not source_operation_id:
            raise ValueError("proposal prompt and source operation are required")
        if len(prompt.encode("utf-8")) > MAX_PROPOSAL_BYTES:
            raise ValueError(f"proposal prompt is larger than {MAX_PROPOSAL_BYTES // 1024} KiB; split it into smaller proposals")
        now = utc_now()
        with self._transaction():
            mission = self._mission_row(mission_id)
            if mission["status"] in FINISHED_MISSION_STATUSES:
                raise TransitionError(f"mission {str(mission_id)[:8]} is {str(mission['status']).lower()}; it takes no new proposals")
            source = self.db.execute("SELECT mission_id FROM operations WHERE id=?", (source_operation_id,)).fetchone()
            if source is None or source["mission_id"] != mission_id:
                raise TransitionError("proposal source operation must belong to the same mission")
            made = self.db.execute("SELECT COUNT(*) FROM tasks WHERE proposed_by_operation=?", (source_operation_id,)).fetchone()[0]
            if int(made) >= MAX_PROPOSALS_PER_OPERATION:
                raise TransitionError(f"this operation already made {MAX_PROPOSALS_PER_OPERATION} proposals; the operator must review them first")
            next_order = int(self.db.execute("SELECT COALESCE(MAX(ordering),0)+10 FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0])
            task_title = title or derive_title(prompt)
            cur = self.db.execute(
                "INSERT INTO tasks(mission_id,ordinal,title,original_prompt,prompt,priority,ordering,acceptance_json,origin,proposal_status,proposed_by_operation,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mission_id, self._next_ordinal(mission_id), task_title, prompt, prompt, int(priority), next_order, self._json(list(acceptance)), "agent-proposal", "PENDING", source_operation_id, now, now),
            )
            task_id = int(cur.lastrowid)  # type: ignore[arg-type]  # lastrowid is set after INSERT
            for dependency in depends_on:
                self._add_dependency_locked(mission_id, task_id, int(dependency))
            self._event(mission_id, "task-proposed", {
                "title": task_title,
                "priority": int(priority),
                "source_operation_id": source_operation_id,
            }, task_id=task_id, operation_id=source_operation_id)
            return task_id

    def decide_proposal(self, mission_id: str, task_id: int, *, accept: bool, reason: str = "") -> dict[str, Any]:
        """Accept an agent proposal into the operator queue or reject it."""
        with self._transaction():
            task = self._task_row(task_id)
            if task["mission_id"] != mission_id:
                raise TransitionError(f"task {task['ordinal']} is not a proposal of mission {str(mission_id)[:8]}")
            if task["origin"] != "agent-proposal" or task["proposal_status"] != "PENDING":
                raise TransitionError(f"task {task['ordinal']} is not a pending proposal")
            if accept:
                mission = self._mission_row(mission_id)
                if mission["status"] in FINISHED_MISSION_STATUSES:
                    raise TransitionError(f"mission {str(mission_id)[:8]} is {str(mission['status']).lower()}; it takes no new proposals")
                self.db.execute("UPDATE tasks SET proposal_status='ACCEPTED',updated_at=? WHERE id=?", (utc_now(), task_id))
                self._event(mission_id, "task-proposal-accepted", {"source_operation_id": task["proposed_by_operation"]}, task_id=task_id)
            else:
                self.db.execute("UPDATE tasks SET proposal_status='REJECTED',status='CANCELLED',updated_at=? WHERE id=?", (utc_now(), task_id))
                self._event(mission_id, "task-proposal-rejected", {
                    "source_operation_id": task["proposed_by_operation"],
                    "reason": reason[:1000],
                }, task_id=task_id)
        return self.get_task(task_id)

    def add_dependency(self, mission_id: str, task_id: int, depends_on: int) -> None:
        with self._transaction():
            self._add_dependency_locked(mission_id, task_id, depends_on)
            dep = self._task_row(depends_on)
            task = self._task_row(task_id)
            if dep["status"] != "COMPLETED" and task["status"] == "READY":
                self.db.execute("UPDATE tasks SET status='QUEUED',updated_at=? WHERE id=?", (utc_now(), task_id))
                self._event(mission_id, "task-status", {"from": "READY", "to": "QUEUED", "reason": "dependency-added"}, task_id=task_id)
            self._event(mission_id, "dependency-added", {"depends_on": depends_on, "depends_on_ordinal": int(dep["ordinal"])}, task_id=task_id)

    def get_task(self, task_id: int) -> dict[str, Any]:
        return self._task_dict(self._task_row(task_id))

    # A task that still competes for a run: the scheduler picks the next one by priority (highest first),
    # then ordering (lowest first), then creation.  Finished tasks sort after every other task.
    _RUN_ORDER_SQL = "ORDER BY (status IN ('COMPLETED','CANCELLED')), priority DESC, ordering, id"
    _WAITING_TO_RUN = ("QUEUED", "READY", "RUNNING")

    def list_tasks(self, mission_id: str, *, limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
        """The mission's tasks in the order the scheduler runs them, finished tasks last.

        ``limit``/``offset`` select one page of that order.  Each task carries ``run_position``:
        its place among the tasks still waiting to run (1 = next), or ``None`` for any other task.
        """
        self._mission_row(mission_id)
        query = f"SELECT * FROM tasks WHERE mission_id=? {self._RUN_ORDER_SQL}"
        params: tuple[Any, ...] = (mission_id,)
        if limit is not None or offset:
            query += " LIMIT ? OFFSET ?"
            params += (-1 if limit is None else max(0, int(limit)), max(0, int(offset)))
        tasks = self._task_dicts(self.db.execute(query, params).fetchall())
        if tasks:
            positions = self.run_positions(mission_id)
            for task in tasks:
                task["run_position"] = positions.get(int(task["id"]))
        return tasks

    def run_positions(self, mission_id: str) -> dict[int, int]:
        """Task ID -> place in the run order (1 = next) for every task still waiting to run or running."""
        marks = ",".join("?" for _ in self._WAITING_TO_RUN)
        rows = self.db.execute(
            f"SELECT id FROM tasks WHERE mission_id=? AND status IN ({marks}) ORDER BY priority DESC, ordering, id",
            (mission_id, *self._WAITING_TO_RUN),
        )
        return {int(row[0]): position for position, row in enumerate(rows, 1)}

    def runs_after(self, task_id: int) -> list[int]:
        """Numbers of the tasks that run before this one, in run order (empty when it is next or not waiting)."""
        task = self._task_row(task_id)
        marks = ",".join("?" for _ in self._WAITING_TO_RUN)
        rows = self.db.execute(
            f"SELECT id,ordinal FROM tasks WHERE mission_id=? AND status IN ({marks}) ORDER BY priority DESC, ordering, id",
            (task["mission_id"], *self._WAITING_TO_RUN),
        ).fetchall()
        ahead: list[int] = []
        for row in rows:
            if int(row[0]) == int(task_id):
                return ahead
            ahead.append(int(row[1]))
        return []

    def list_proposals(self, mission_id: str, *, status: str = "PENDING", limit: int = 100, after_task_id: int = 0) -> list[dict[str, Any]]:
        """List proposal records with a bounded, stable task-id cursor."""
        self._mission_row(mission_id)
        normalized = status.upper()
        if normalized not in {"PENDING", "ACCEPTED", "REJECTED", "ALL"}:
            raise ValueError("proposal status must be PENDING, ACCEPTED, REJECTED, or ALL")
        bounded_limit = max(1, min(500, int(limit)))
        status_clause = "" if normalized == "ALL" else " AND proposal_status=?"
        params: tuple[Any, ...] = (mission_id, after_task_id, normalized, bounded_limit) if status_clause else (mission_id, after_task_id, bounded_limit)
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE mission_id=? AND origin='agent-proposal' AND id>?" + status_clause + " ORDER BY id LIMIT ?",
            params,
        )
        return self._task_dicts(rows.fetchall())

    def ready_tasks(self, mission_id: str, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Return runnable tasks in priority-descending, stable queue order.

        Every runnable queued task is promoted to READY whatever ``limit`` is; the
        limit only bounds how many task dictionaries are built and returned (the
        controller needs the first one, and building a dictionary costs a
        dependency read per task).
        """
        with self._transaction():
            self._mission_row(mission_id)
            ready = self.db.execute(
                "SELECT t.id FROM tasks t WHERE t.mission_id=? AND t.status='QUEUED' AND (t.origin='operator' OR t.proposal_status='ACCEPTED') AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id AND p.status!='COMPLETED')",
                (mission_id,),
            ).fetchall()
            for row in ready:
                self.db.execute("UPDATE tasks SET status='READY',updated_at=? WHERE id=?", (utc_now(), row["id"]))
                self._event(mission_id, "task-ready", {"from": "QUEUED", "to": "READY"}, task_id=row["id"])
            rows = self.db.execute(
                "SELECT * FROM tasks t WHERE mission_id=? AND status='READY' AND (t.origin='operator' OR t.proposal_status='ACCEPTED') AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id AND p.status!='COMPLETED') ORDER BY priority DESC,ordering,id LIMIT ?",
                (mission_id, -1 if limit is None else max(0, int(limit))),
            )
            return self._task_dicts(rows.fetchall())

    def runnable_task_ids(self, mission_id: str, *, limit: int | None = None) -> list[int]:
        """IDs ``ready_tasks`` would return, in its order, without promoting or writing anything.

        The controller's idle loop and capacity waits call this every poll; it takes no write lock.
        """
        rows = self.db.execute(
            "SELECT t.id FROM tasks t WHERE t.mission_id=? AND t.status IN ('QUEUED','READY') AND (t.origin='operator' OR t.proposal_status='ACCEPTED') "
            "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id AND p.status!='COMPLETED') "
            "ORDER BY t.priority DESC,t.ordering,t.id LIMIT ?",
            (mission_id, -1 if limit is None else max(0, int(limit))),
        )
        return [int(row["id"]) for row in rows]

    _AMENDABLE_COLUMNS = {"prompt": "prompt", "title": "title", "priority": "priority", "acceptance": "acceptance_json"}

    def _apply_pending_amendment(
        self,
        task: Any,
        pending: dict[str, Any],
        event_data: dict[str, Any],
        *,
        reset_to_ready: bool = False,
        require_fields: bool = False,
    ) -> None:
        """Copy a task's pending amendment into the task and record that it was applied.

        Must run inside a transaction. Writes the amended fields, clears
        ``pending_json``, marks the task's pending amendment rows APPLIED and
        emits ``task-amendment-applied`` with ``event_data``. With
        ``reset_to_ready`` the task also returns to READY with its evidence
        cleared, because verification evidence belongs to the previous text.
        With ``require_fields`` nothing is written when ``pending`` holds no
        amendable field.
        """
        task_id = task["id"]
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in pending.items():
            if key in self._AMENDABLE_COLUMNS:
                assignments.append(self._AMENDABLE_COLUMNS[key] + "=?")
                values.append(self._json(value) if key == "acceptance" else value)
        if require_fields and not assignments:
            return
        assignments.append("pending_json='{}'")
        if reset_to_ready:
            assignments.extend(["evidence_json='[]'", "status='READY'"])
        values.extend([utc_now(), task_id])
        self.db.execute(f"UPDATE tasks SET {','.join(assignments)},updated_at=? WHERE id=?", values)
        self.db.execute("UPDATE amendments SET status='APPLIED',applied_at=? WHERE task_id=? AND status='PENDING'", (utc_now(), task_id))
        self._event(task["mission_id"], "task-amendment-applied", event_data, task_id=task_id)

    def amend_task(self, task_id: int, *, prompt: str | None = None, title: str | None = None, priority: int | None = None, acceptance: list[str] | None = None) -> int:
        with self._transaction():
            task = self._task_row(task_id)
            if task["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                raise TransitionError(f"task {task['ordinal']} is {str(task['status']).lower()} and cannot be amended")
            pending = json.loads(task["pending_json"])
            if prompt is not None and title is None and task["title"] == derive_title(task["prompt"]) and "title" not in pending:
                title = derive_title(prompt) or None  # the title came from the first prompt line, so it follows the new one
            for key, value in (("prompt", prompt), ("title", title), ("priority", priority), ("acceptance", acceptance)):
                if value is not None:
                    pending[key] = value
            revision = int(task["revision"]) + 1
            self.db.execute("UPDATE tasks SET pending_json=?,revision=?,updated_at=? WHERE id=?", (self._json(pending), revision, utc_now(), task_id))
            self.db.execute("INSERT INTO amendments(task_id,revision,changes_json,status,created_at) VALUES(?,?,?,'PENDING',?)", (task_id, revision, self._json(pending), utc_now()))
            running = self.db.execute("SELECT 1 FROM operations WHERE task_id=? AND status IN ('INTENT','PREPARED','RUNNING') LIMIT 1", (task_id,)).fetchone()
            if task["status"] != "VERIFYING" and running is None:
                # No provider step is using the old text, so there is no boundary
                # to wait for: the new revision takes effect now.
                self._apply_pending_amendment(task, pending, {"revision": revision, "reason": "no-active-step"}, require_fields=True)
            if task["status"] == "VERIFYING":
                self._apply_pending_amendment(task, pending, {"revision": revision, "reason": "after-verification-result"}, reset_to_ready=True)
            self._event(task["mission_id"], "task-amended", {"revision": revision, "fields": sorted(pending)}, task_id=task_id)
            return revision

    def set_task_priority(self, task_id: int, priority: int) -> None:
        with self._transaction():
            task = self._task_row(task_id)
            if task["status"] in FINISHED_TASK_STATUSES:
                raise TransitionError(f"task {task['ordinal']} is {str(task['status']).lower()} and cannot be reprioritized")
            self.db.execute("UPDATE tasks SET priority=?,updated_at=? WHERE id=?", (int(priority), utc_now(), task_id))
            self._event(task["mission_id"], "task-priority", {"priority": int(priority)}, task_id=task_id)

    def reorder_task(self, task_id: int, ordering: int) -> None:
        with self._transaction():
            task = self._task_row(task_id)
            if task["status"] in FINISHED_TASK_STATUSES:
                raise TransitionError(f"task {task['ordinal']} is {str(task['status']).lower()} and cannot be reordered")
            self.db.execute("UPDATE tasks SET ordering=?,updated_at=? WHERE id=?", (int(ordering), utc_now(), task_id))
            self._event(task["mission_id"], "task-reordered", {"ordering": int(ordering)}, task_id=task_id)

    def enqueue_command(self, mission_id: str, payload: dict[str, Any], *, command_id: str | None = None) -> dict[str, Any]:
        """Persist an idempotently keyed operator request before it is applied."""
        cid = command_id or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", cid):
            raise ValueError("invalid command id")
        now = utc_now()
        with self._transaction():
            self._mission_row(mission_id)
            prior = self.db.execute("SELECT * FROM commands WHERE id=?", (cid,)).fetchone()
            if prior is not None:
                if prior["mission_id"] != mission_id or prior["payload_json"] != self._json(payload):
                    raise TransitionError("command id was already used for a different request")
                return self.get_command(cid)
            self.db.execute("INSERT INTO commands(id,mission_id,payload_json,status,created_at,updated_at) VALUES(?,?,?,'QUEUED',?,?)", (cid, mission_id, self._json(payload), now, now))
            self._event(mission_id, "command-queued", {"command_id": cid, "command": payload.get("action", "unknown")})
        return self.get_command(cid)

    def get_command(self, command_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown command: {command_id}")
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        result["result"] = json.loads(result.pop("result_json")) if result["result_json"] else None
        result.pop("result_json", None)
        return result

    def pending_commands(self, mission_id: str) -> list[dict[str, Any]]:
        self._mission_row(mission_id)
        return [self.get_command(row[0]) for row in self.db.execute("SELECT id FROM commands INDEXED BY commands_mission_fifo WHERE mission_id=? AND status='QUEUED' ORDER BY rowid", (mission_id,))]

    def _event_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """The command result as the event records it: whole when small, else its short fields and a size.

        ``task.add`` returns the task, prompt included; copying a large prompt
        into the event would store it a second time. The commands table keeps
        the complete result.
        """
        encoded = len(self._json(result).encode("utf-8"))
        if encoded <= COMMAND_EVENT_RESULT_BYTES:
            return result
        short = {key: value for key, value in result.items() if isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= 200)}
        return {**short, "truncated": True, "result_bytes": encoded}

    def finish_command(self, command_id: str, *, status: str, result: dict[str, Any] | None = None) -> dict[str, Any]:
        status = status.upper()
        if status not in {"APPLIED", "REJECTED", "FAILED"}:
            raise ValueError("command status must be APPLIED, REJECTED, or FAILED")
        with self._transaction():
            row = self.db.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown command: {command_id}")
            if row["status"] != "QUEUED":
                return self.get_command(command_id)
            self.db.execute("UPDATE commands SET status=?,result_json=?,updated_at=? WHERE id=?", (status, self._json(result or {}), utc_now(), command_id))
            try:
                action = json.loads(row["payload_json"]).get("action")
            except (ValueError, AttributeError):
                action = None
            data: dict[str, Any] = {"command_id": command_id, "result": self._event_result(result or {})}
            if action:
                data["command"] = str(action)  # the queued event names it too; the outcome should say which command it was
            self._event(row["mission_id"], "command-" + status.lower(), data)
        return self.get_command(command_id)

    def begin_iteration(self, task_id: int) -> dict[str, Any]:
        with self._transaction():
            task = self._task_row(task_id)
            pending = json.loads(task["pending_json"])
            if pending:
                self._apply_pending_amendment(task, pending, {"revision": task["revision"]})
            return self.get_task(task_id)

    def begin_operation(self, task_id: int, *, iteration: int, station: str, gone: Collection[str] = (), absent: Collection[str] = (), rivals: Collection[str] = ()) -> str:
        if iteration < 1 or not station:
            raise ValueError("iteration must be positive and station must be non-empty")
        with self._transaction():
            task = self._task_row(task_id)
            mission = self._mission_row(str(task["mission_id"]))
            if mission["status"] != "RUNNING":
                raise TransitionError("mission is not running; refusing a new operation intent")
            if task["status"] not in {"QUEUED", "READY", "RUNNING"}:
                raise TransitionError(f"task is not runnable: {task['status']}")
            if task["origin"] == "agent-proposal" and task["proposal_status"] != "ACCEPTED":
                raise TransitionError("agent proposal requires operator acceptance before scheduling")
            existing_op = self.db.execute("SELECT id FROM operations WHERE task_id=? AND status IN ('INTENT','PREPARED','RUNNING') LIMIT 1", (task_id,)).fetchone()
            if existing_op:
                raise TransitionError(f"task already has unresolved operation {existing_op[0]}")
            if not self._dependencies_complete(task_id):
                raise TransitionError("task dependency is incomplete")
            if self._take_group_place(str(task["mission_id"]), gone, absent):
                if rivals and not bridge_group_store.used_stations(self.db, str(task["mission_id"]), gone).isdisjoint(rivals):
                    raise bridge_group_store.ProviderBusy(f"{station} is low and another mission uses it")
                pending = json.loads(task["pending_json"])
                if pending:
                    self._apply_pending_amendment(task, pending, {"revision": task["revision"]})
                    task = self._task_row(task_id)
                op_id = uuid.uuid4().hex
                now = utc_now()
                self.db.execute("UPDATE tasks SET status='RUNNING',updated_at=? WHERE id=?", (now, task_id))
                self.db.execute(
                    "INSERT INTO operations(id,mission_id,task_id,iteration,station,status,created_at,updated_at) VALUES(?,?,?,?,?,'PREPARED',?,?)",
                    (op_id, task["mission_id"], task_id, iteration, station, now, now),
                )
                self._event(task["mission_id"], "operation-prepared", {"iteration": iteration, "station": station}, task_id=task_id, operation_id=op_id)
                return op_id
        raise bridge_group_store.GroupFull("every place of the mission group is taken")

    def mark_operation_running(self, operation_id: str, *, pane_id: str = "", process_pid: int | None = None, process_start: str = "", route_id: str = "", model: str = "") -> None:
        with self._transaction():
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if op is None:
                raise KeyError(f"unknown operation: {operation_id}")
            if op["status"] != "PREPARED":
                raise TransitionError(f"operation cannot start from {op['status']}")
            mission = self._mission_row(str(op["mission_id"]))
            task = self._task_row(int(op["task_id"]))
            if mission["status"] != "RUNNING" or task["status"] != "RUNNING":
                raise TransitionError("operator state change won before provider launch")
            now = utc_now()
            self.db.execute(
                "UPDATE operations SET status='RUNNING',pane_id=?,process_pid=?,process_start=?,route_id=?,model=?,updated_at=? WHERE id=?",
                (pane_id or None, process_pid, process_start or None, route_id or None, model or None, now, operation_id),
            )
            self._event(op["mission_id"], "operation-running", {"pane_id": pane_id, "process_pid": process_pid, "route_id": route_id, "model": model}, task_id=op["task_id"], operation_id=operation_id)

    def abort_prepared_operation(self, operation_id: str, *, reason: str) -> dict[str, Any]:
        """Close a prepared intent when pause/cancel wins before any launch."""
        with self._transaction():
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if op is None:
                raise KeyError(f"unknown operation: {operation_id}")
            if op["status"] != "PREPARED":
                raise TransitionError(f"only a prepared operation can be aborted before launch: {op['status']}")
            mission = self._mission_row(str(op["mission_id"]))
            task = self._task_row(int(op["task_id"]))
            if task["status"] in {"PAUSED", "CANCELLED"}:
                target = str(task["status"])
            elif mission["status"] in HALTED_MISSION_STATUSES:
                target = "READY"
            elif mission["status"] == "CANCELLED":
                target = "CANCELLED"
            else:
                raise TransitionError("prepared operation is still eligible to launch")
            now = utc_now()
            self.db.execute("UPDATE operations SET status='EXITED',exit_code=143,updated_at=? WHERE id=?", (now, operation_id))
            self.db.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (target, now, task["id"]))
            self._event(op["mission_id"], "operation-aborted-before-launch", {
                "reason": reason,
                "exit_code": 143,
                "provider_started": False,
                "task_status": target,
            }, task_id=task["id"], operation_id=operation_id)
        return self.get_task(int(op["task_id"]))

    def record_operation_process(self, operation_id: str, *, process_pid: int, process_start: str) -> None:
        if process_pid < 1 or not process_start:
            raise ValueError("process identity requires a positive pid and start token")
        with self._transaction():
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if op is None:
                raise KeyError(f"unknown operation: {operation_id}")
            if op["status"] != "RUNNING":
                raise TransitionError(f"operation is not running: {op['status']}")
            self.db.execute(
                "UPDATE operations SET process_pid=?,process_start=?,updated_at=? WHERE id=?",
                (int(process_pid), process_start, utc_now(), operation_id),
            )
            self._event(op["mission_id"], "operation-process", {"process_pid": int(process_pid), "process_start": process_start}, task_id=op["task_id"], operation_id=operation_id)

    def record_operation_log_path(self, operation_id: str, logs_path: str) -> None:
        """Note where a running operation's log is, so `task output --follow` can read it before the run ends."""
        with self._transaction():
            self.db.execute(
                "UPDATE operations SET logs_path=? WHERE id=? AND status='RUNNING' AND logs_path IS NULL",
                (logs_path, operation_id),
            )

    def record_operation_session(
        self,
        operation_id: str,
        *,
        restoration_state: str,
        provider: str,
        session_id: str | None = None,
        cwd: str | None = None,
        source: str | None = None,
    ) -> None:
        """Persist an exactly confirmed provider session and its operation state."""
        allowed = {"RESTORING", "NATIVE_CREATED", "RESTORED_NATIVE", "RECONSTRUCTED", "UNAVAILABLE"}
        if restoration_state not in allowed:
            raise ValueError("unknown native session restoration state")
        has_identity = bool(session_id and cwd and source)
        if restoration_state in {"NATIVE_CREATED", "RESTORED_NATIVE"} and not has_identity:
            raise ValueError("native session state requires a confirmed session identity")
        with self._transaction():
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if op is None:
                raise KeyError(f"unknown operation: {operation_id}")
            mission = self._mission_row(str(op["mission_id"]))
            config = json.loads(mission["config_json"])
            sessions = config.get("native_sessions")
            if not isinstance(sessions, dict):
                sessions = {}
            if restoration_state in {"NATIVE_CREATED", "RESTORED_NATIVE"}:
                sessions[provider] = {
                    "owned_by_bridge": True,
                    "provider": provider,
                    "session_id": session_id,
                    "cwd": cwd,
                    "source": source,
                }
                config["native_sessions"] = sessions
            self.db.execute(
                "UPDATE missions SET config_json=?,updated_at=? WHERE id=?",
                (json.dumps(config, ensure_ascii=False, sort_keys=True), utc_now(), op["mission_id"]),
            )
            self.db.execute(
                "UPDATE operations SET native_session_id=?,restoration_state=?,updated_at=? WHERE id=?",
                (session_id if has_identity else None, restoration_state, utc_now(), operation_id),
            )
            self._event(op["mission_id"], "native-session-restoration", {
                "provider": provider,
                "session_id": session_id if has_identity else None,
                "restoration_state": restoration_state,
                "cwd": cwd if has_identity else None,
                "source": source if has_identity else None,
            }, task_id=op["task_id"], operation_id=operation_id)

    def get_operation(self, operation_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown operation: {operation_id}")
        return dict(row)

    def finish_operation(self, operation_id: str, *, exit_code: int, logs_path: str | None = None, cause: str = "") -> dict[str, Any]:
        """Record how a provider run ended. ``cause`` (``usage-limit``) says why when the exit status alone does not."""
        with self._transaction():
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if op is None:
                raise KeyError(f"unknown operation: {operation_id}")
            if op["status"] not in ACTIVE_OPERATION_STATUSES:
                raise TransitionError(f"operation already resolved: {op['status']}")
            task = self._task_row(int(op["task_id"]))
            mission = self._mission_row(str(op["mission_id"]))
            requested_status = str(task["status"])
            if requested_status == "CANCELLED":
                boundary_status = "CANCELLED"
            elif requested_status == "PAUSED":
                boundary_status = "PAUSED"
            else:
                boundary_status = None
            if exit_code == 0:
                pending = json.loads(task["pending_json"])
                if pending:
                    self._apply_pending_amendment(task, pending, {"revision": task["revision"], "before_verification": True}, reset_to_ready=True)
                    status = "READY"
                else:
                    status = "VERIFYING"
            elif exit_code in (75, OPERATOR_DECLINED_EXIT_CODE):
                status = "BLOCKED"
            elif exit_code == 143 and mission["status"] in HALTED_MISSION_STATUSES:
                # No provider process was launched: a long readiness wait was
                # interrupted at the operator boundary. Keep the task runnable
                # for a later resume without fabricating provider evidence.
                status = "READY"
            else:
                status = "FAILED"
            if boundary_status is not None:
                status = boundary_status
            now = utc_now()
            self.db.execute("UPDATE operations SET status='EXITED',exit_code=?,logs_path=?,updated_at=? WHERE id=?", (int(exit_code), logs_path, now, operation_id))
            self.db.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (status, now, task["id"]))
            self._event(op["mission_id"], "operation-exited", {"exit_code": int(exit_code), "task_status": status, "logs_path": logs_path, "provider_started": exit_code not in (143, 78), **({"cause": cause} if cause else {})}, task_id=task["id"], operation_id=operation_id)
        return self.get_task(int(op["task_id"]))

    def reconcile_interrupted_operations(self, mission_id: str, *, cause: str = "") -> int:
        """Mark unresolved operations UNCERTAIN and block their tasks that are still queued, ready or running.

        ``cause`` names an operator action that interrupted them (``stop-force``).
        The event then says so, and ``release_interrupted_tasks`` can resume the
        task when the mission is started again; without a cause the interruption
        is a crash, and the task waits for the operator.
        """
        count = 0
        reason = {"stop-force": "interrupted by stop --force"}.get(cause, "operation outcome was not committed before controller exit")
        data = {"reason": reason, **({"cause": cause} if cause else {})}
        with self._transaction():
            self._mission_row(mission_id)
            rows = self.db.execute("SELECT * FROM operations WHERE mission_id=? AND status IN ('INTENT','PREPARED','RUNNING')", (mission_id,)).fetchall()
            for op in rows:
                task = self._task_row(int(op["task_id"]))
                now = utc_now()
                self.db.execute("UPDATE operations SET status='UNCERTAIN',updated_at=? WHERE id=?", (now, op["id"]))
                # An operator's CANCELLED or PAUSED task (or one already past the run, VERIFYING or finished) keeps its status.
                self.db.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=? AND status IN ('QUEUED','READY','RUNNING')", (now, task["id"]))
                self._event(mission_id, "operation-uncertain", data, task_id=task["id"], operation_id=op["id"])
                count += 1
        return count

    def declined_operation(self, mission_id: str, task_id: int) -> dict[str, Any] | None:
        """The task's latest operation when the operator declined the provider's trust prompt, else ``None``."""
        row = self.db.execute(
            "SELECT id,station,exit_code,updated_at FROM operations WHERE mission_id=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
            (mission_id, task_id),
        ).fetchone()
        if row is None or row["exit_code"] != OPERATOR_DECLINED_EXIT_CODE:
            return None
        return dict(row)

    def release_declined_tasks(self, mission_id: str) -> list[int]:
        """Make tasks held after a declined trust prompt runnable again; returns their ordinals.

        Called when the operator starts the mission again, which is how they say
        they have dealt with the prompt. A task is released only while its latest
        operation is the declined one, so a task that was held for another reason
        or has since been retried is not touched.
        """
        released: list[int] = []
        with self._transaction():
            self._mission_row(mission_id)
            rows = self.db.execute("SELECT id,ordinal FROM tasks WHERE mission_id=? AND status='BLOCKED'", (mission_id,)).fetchall()
            for task in rows:
                operation = self.declined_operation(mission_id, int(task["id"]))
                if operation is None:
                    continue
                self.db.execute("UPDATE tasks SET status='READY',updated_at=? WHERE id=?", (utc_now(), task["id"]))
                self._event(mission_id, "task-declined-released", {"operation_id": operation["id"], "from": "BLOCKED", "to": "READY"}, task_id=task["id"], operation_id=operation["id"])
                released.append(int(task["ordinal"]))
        return released

    def release_interrupted_tasks(self, mission_id: str) -> list[int]:
        """Make tasks that ``stop --force`` interrupted runnable again; returns their ordinals.

        Called when the operator starts the mission again. A task is released
        only while its latest operation is the one the forced stop interrupted,
        so a task that crashed, was retried since, or was blocked for another
        reason is not touched.
        """
        released: list[int] = []
        with self._transaction():
            self._mission_row(mission_id)
            rows = self.db.execute("SELECT id,ordinal FROM tasks WHERE mission_id=? AND status='BLOCKED'", (mission_id,)).fetchall()
            for task in rows:
                latest = self.db.execute(
                    "SELECT id,status FROM operations WHERE mission_id=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
                    (mission_id, task["id"]),
                ).fetchone()
                if latest is None or latest["status"] != "UNCERTAIN":
                    continue
                forced = self.db.execute(
                    "SELECT 1 FROM events WHERE mission_id=? AND operation_id=? AND kind='operation-uncertain' "
                    "AND json_extract(data_json,'$.cause')='stop-force' LIMIT 1",
                    (mission_id, latest["id"]),
                ).fetchone()
                if forced is None:
                    continue
                self.db.execute("UPDATE tasks SET status='READY',updated_at=? WHERE id=?", (utc_now(), task["id"]))
                self._event(mission_id, "task-interrupted-released", {"operation_id": latest["id"], "from": "BLOCKED", "to": "READY"}, task_id=task["id"], operation_id=latest["id"])
                released.append(int(task["ordinal"]))
        return released

    def pending_question(self, mission_id: str, task_id: int) -> dict[str, Any] | None:
        """The question a task's latest provider run stopped on, or ``None``.

        Read from the ``task-awaiting-answer`` event Bridge records when the scheduler
        watchdog stops a run that ended on an unanswered question. It counts only while
        no later operation has run for the task.
        """
        row = self.db.execute(
            "SELECT data_json FROM events INDEXED BY events_mission_kind_id WHERE mission_id=? AND kind='task-awaiting-answer' "
            "AND json_extract(data_json,'$.task_id')=? ORDER BY id DESC LIMIT 1", (mission_id, int(task_id)),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row["data_json"])
        latest = self.db.execute("SELECT id FROM operations WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (int(task_id),)).fetchone()
        if latest is None or data.get("operation_id") != latest["id"]:
            return None
        return dict(data)

    def continue_task_after_provider_failure(self, operation_id: str, *, max_failures: int, max_autonomy_aborts: int = 0, cause: str = "") -> dict[str, Any] | None:
        """Requeue known provider failures at a safe boundary, within a budget.

        ``max_autonomy_aborts`` is how many runs per task that the scheduler's
        own watchdog stopped (exit status 75: no progress, a question nobody
        answered, a blocked prompt) may be handed to the next rotation entry.
        The default of 0 never requeues one.

        This is deliberately separate from crash reconciliation: only an
        operation with a committed exit status can be handed to another route.
        An interrupted RUNNING operation remains UNCERTAIN/BLOCKED forever
        until an operator resolves it.
        """
        if max_failures < 1:
            raise ValueError("max_failures must be positive")
        # A run that ended at a confirmed usage limit is no failure of the provider; after any limit notice it is no stop by the watchdog.
        def without(field: str, value: str) -> str:
            return ("NOT EXISTS (SELECT 1 FROM events e WHERE e.mission_id=o.mission_id AND e.kind='provider-result-diagnosed' "
                    f"AND json_extract(e.data_json,'$.operation_id')=o.id AND json_extract(e.data_json,'$.failure.{field}')='{value}')")

        with self._transaction():
            op = self.db.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
            if op is None:
                raise KeyError(f"unknown operation: {operation_id}")
            if op["status"] != "EXITED" or op["exit_code"] in (None, 0, OPERATOR_DECLINED_EXIT_CODE):
                # A declined trust prompt waits for the operator; another provider cannot answer it.
                return None
            task = self._task_row(int(op["task_id"]))
            mission = self._mission_row(str(op["mission_id"]))
            if mission["status"] != "RUNNING" or task["status"] not in {"BLOCKED", "FAILED"}:
                return None
            if json.loads(task["pending_json"]) or not self._dependencies_complete(int(task["id"])):
                return None
            if op["exit_code"] == AUTONOMY_ABORT_EXIT_CODE:
                aborts = int(self.db.execute(
                    "SELECT COUNT(*) FROM operations o WHERE o.task_id=? AND o.status='EXITED' AND o.exit_code=? "
                    f"AND {without('cause', 'provider-quota')}",
                    (task["id"], AUTONOMY_ABORT_EXIT_CODE),
                ).fetchone()[0])
                if aborts > max_autonomy_aborts:
                    # The task stays BLOCKED for the operator; a second watchdog stop
                    # on another route is not a transient false alarm.
                    if max_autonomy_aborts > 0:
                        self._event(op["mission_id"], "provider-handoff-exhausted", {
                            "operation_id": operation_id,
                            "exit_code": AUTONOMY_ABORT_EXIT_CODE,
                            "autonomy_aborts": aborts,
                            "max_autonomy_aborts": max_autonomy_aborts,
                        }, task_id=task["id"], operation_id=operation_id)
                    return None
            # A quota failure is recoverable: the capacity wait resumes the task
            # when credits return, so it must not use up the budget meant for
            # crashes and broken CLIs. Otherwise repeated quota windows would
            # eventually leave the task BLOCKED with nothing for the loop to run.
            failures = int(self.db.execute(
                "SELECT COUNT(*) FROM operations o WHERE o.task_id=? AND o.status='EXITED' AND o.exit_code<>0 AND o.exit_code<>? "
                f"AND {without('class', 'capacity')}",
                (task["id"], OPERATOR_DECLINED_EXIT_CODE),
            ).fetchone()[0])
            if failures > max_failures:
                self._event(op["mission_id"], "provider-handoff-exhausted", {
                    "operation_id": operation_id,
                    "failures": failures,
                    "max_failures": max_failures,
                }, task_id=task["id"], operation_id=operation_id)
                return None
            now = utc_now()
            old = str(task["status"])
            self.db.execute("UPDATE tasks SET status='READY',updated_at=? WHERE id=?", (now, task["id"]))
            self._event(op["mission_id"], "provider-handoff", {
                "operation_id": operation_id,
                "exit_code": int(op["exit_code"]),
                "failure_count": failures,
                "max_failures": max_failures,
                "from": old,
                "to": "READY",
                **({"cause": cause} if cause else {}),
            }, task_id=task["id"], operation_id=operation_id)
        return self.get_task(int(op["task_id"]))

    def verify_task(
        self,
        task_id: int,
        *,
        evidence: str = "",
        approved: bool = False,
        source: str = "operator",
        metadata: dict[str, Any] | None = None,
        record_only: bool = False,
    ) -> dict[str, Any]:
        """Record evidence and, unless ``record_only`` without approval, complete the task.

        The operator CLI passes ``record_only=True`` for ``task verify`` without
        ``--approve`` so a note never completes the task by itself.
        """
        if not evidence.strip() and not approved:
            raise TransitionError("completion requires verification evidence or explicit operator approval")
        if source not in {"operator", "verifier"}:
            raise ValueError("verification evidence source must be operator or verifier")
        completes = approved or not record_only
        with self._transaction():
            task = self._task_row(task_id)
            if task["status"] != "VERIFYING":
                raise TransitionError(f"task {task['ordinal']} is {str(task['status']).lower()}, not awaiting verification")
            if task["pending_json"] != "{}":
                raise TransitionError(f"task {task['ordinal']} has an amendment that has not been applied yet and cannot be verified")
            if not self._dependencies_complete(task_id):
                raise TransitionError(f"task {task['ordinal']} has a dependency that is not complete yet and cannot be verified")
            all_evidence = json.loads(task["evidence_json"])
            if evidence.strip():
                entry = {"text": evidence, "at": utc_now(), "source": source, "revision": int(task["revision"])}
                if metadata:
                    entry.update(metadata)
                all_evidence.append(entry)
            if approved:
                all_evidence.append({"text": "operator approved", "at": utc_now(), "source": "approval", "revision": int(task["revision"])})
            if completes:
                self.db.execute("UPDATE tasks SET status='COMPLETED',evidence_json=?,updated_at=? WHERE id=?", (self._json(all_evidence), utc_now(), task_id))
                self._event(task["mission_id"], "task-verified", {"evidence_count": len(all_evidence), "approved": bool(approved)}, task_id=task_id)
            else:
                self.db.execute("UPDATE tasks SET evidence_json=?,updated_at=? WHERE id=?", (self._json(all_evidence), utc_now(), task_id))
                self._event(task["mission_id"], "task-evidence-recorded", {"evidence_count": len(all_evidence)}, task_id=task_id)
        return self.get_task(task_id)

    def reject_task(self, task_id: int, reason: str, *, origin: str = "operator") -> dict[str, Any]:
        """Send a task awaiting verification back for another attempt.

        VERIFYING -> FAILED -> QUEUED happens in one transaction, with a
        ``task-rejected`` event that carries the operator's reason, so no
        reader can observe the intermediate FAILED state.
        """
        text = reason.strip()
        if not text:
            raise ValueError("a rejection reason is required")
        if len(text) > REJECTION_REASON_LIMIT:
            raise ValueError(f"rejection reason must be at most {REJECTION_REASON_LIMIT} characters")
        with self._transaction():
            task = self._task_row(task_id)
            if task["status"] != "VERIFYING":
                raise TransitionError(f"task {task['ordinal']} is {str(task['status']).lower()}, not awaiting verification")
            self.set_task_status(task_id, "FAILED")
            self._event(task["mission_id"], "task-rejected", {"reason": text, "origin": origin, "revision": int(task["revision"])}, task_id=task_id)
            self.set_task_status(task_id, "QUEUED")
        return self.get_task(task_id)

    def latest_rejection_reason(self, mission_id: str, task_id: int) -> str:
        """The operator's most recent rejection reason for a task, or ``""``."""
        row = self.db.execute(
            "SELECT data_json FROM events WHERE mission_id=? AND kind='task-rejected' AND task_id=? ORDER BY id DESC LIMIT 1",
            (mission_id, task_id),
        ).fetchone()
        if row is None:
            return ""
        reason = json.loads(row["data_json"]).get("reason", "")
        return reason if isinstance(reason, str) else ""

    # -- review hold -----------------------------------------------------------------
    #
    # A native mission is interactive: when a provider run ends with a task in
    # VERIFYING the controller does not start further tasks until the operator
    # decides on that task (approve, reject) or releases the hold with
    # ``continue``. The hold is derived from durable task state, so it has no
    # separate flag that could drift from the tasks.

    @staticmethod
    def auto_continue_default(config: dict[str, Any]) -> bool:
        """Whether a mission with this config starts further tasks without waiting for review."""
        if "auto_continue" in config:
            return bool(config["auto_continue"])
        return not config.get("native_tui") or bool(config.get("headless"))

    def _verifying_marker(self, task_id: int) -> tuple[int, str]:
        """The event that moved a task into VERIFYING; it identifies one review round."""
        row = self.db.execute(
            "SELECT id,created_at FROM events WHERE task_id=? AND kind='operation-exited' "
            "AND json_extract(data_json,'$.task_status')='VERIFYING' ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is not None:
            return int(row["id"]), str(row["created_at"])
        fallback = self.db.execute("SELECT updated_at FROM tasks WHERE id=?", (task_id,)).fetchone()
        return 0, str(fallback["updated_at"]) if fallback else ""

    @staticmethod
    def _released_markers(config: dict[str, Any]) -> set[int]:
        return {int(value) for value in config.get("released_reviews", []) if isinstance(value, int)}

    def review_hold(self, mission_id: str) -> dict[str, Any] | None:
        """The hold that keeps the controller from starting another task, or ``None``.

        ``{"reason": "review", "task_ordinal", "task_id", "tasks": [ordinals],
        "since", "marker"}``. A hold exists only while a task awaits review, no
        task is running, another task could start, and the review has not been
        released with ``continue``.
        """
        mission = self.get_mission(mission_id)
        config = mission["config"]
        if self.auto_continue_default(config) or mission["status"] in ENDED_MISSION_STATUSES:
            return None
        counted = "(origin='operator' OR proposal_status='ACCEPTED')"
        if self.db.execute(f"SELECT 1 FROM tasks WHERE mission_id=? AND status='RUNNING' AND {counted} LIMIT 1", (mission_id,)).fetchone():
            return None
        released = self._released_markers(config)
        waiting = []
        for row in self.db.execute(f"SELECT id,ordinal FROM tasks WHERE mission_id=? AND status='VERIFYING' AND {counted} ORDER BY ordinal", (mission_id,)):
            marker, since = self._verifying_marker(int(row["id"]))
            if marker not in released:
                waiting.append((int(row["id"]), int(row["ordinal"]), marker, since))
        if not waiting:
            return None
        runnable = self.db.execute(
            "SELECT 1 FROM tasks t WHERE t.mission_id=? AND t.status IN ('QUEUED','READY') "
            "AND (t.origin='operator' OR t.proposal_status='ACCEPTED') "
            "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on WHERE d.task_id=t.id AND p.status!='COMPLETED') LIMIT 1",
            (mission_id,),
        ).fetchone()
        if runnable is None:
            return None
        task_id, ordinal, marker, since = waiting[0]
        return {"reason": "review", "task_ordinal": ordinal, "task_id": task_id, "tasks": [item[1] for item in waiting], "since": since, "marker": marker}

    def release_review_hold(self, mission_id: str) -> dict[str, Any]:
        """Release the current hold once (``continue``); reviewed tasks stay VERIFYING.

        The reviewed tasks are remembered by the event that moved them into
        VERIFYING, so a task that is rejected and later reaches VERIFYING again
        holds the mission again. ``released`` lists the task numbers released and
        is empty when nothing was holding.
        """
        with self._transaction():
            hold = self.review_hold(mission_id)
            if hold is None:
                return {"released": [], "noop": True, "detail": "Nothing to continue · no task is holding the next one back"}
            config = self.get_mission(mission_id)["config"]
            markers = sorted(self._released_markers(config))
            marks = ",".join("?" for _ in hold["tasks"])
            for row in self.db.execute(f"SELECT id FROM tasks WHERE mission_id=? AND status='VERIFYING' AND ordinal IN ({marks})", (mission_id, *hold["tasks"])).fetchall():
                marker = self._verifying_marker(int(row["id"]))[0]
                if marker not in markers:
                    markers.append(marker)
            config["released_reviews"] = markers[-200:]
            config.pop("mode", None)  # derived on read from the two saved mode booleans, never stored
            self.db.execute("UPDATE missions SET config_json=?,updated_at=? WHERE id=?", (self._json(config), utc_now(), mission_id))
            self.sync_review_hold_events(mission_id)
        ordinals = hold["tasks"]
        noun = f"task {ordinals[0]}" if len(ordinals) == 1 else f"tasks {', '.join(map(str, ordinals))}"
        return {"released": ordinals, "detail": f"Continuing · {noun} stays in REVIEW while the next task starts"}

    def sync_review_hold_events(self, mission_id: str) -> dict[str, Any] | None:
        """Make ``review-hold`` / ``review-hold-released`` events match the current hold.

        Idempotent. The controller calls it on every loop and ``continue`` calls
        it at once, so each hold has exactly one start and one end event.
        Returns the current hold.
        """
        hold = self.review_hold(mission_id)
        last = self.db.execute(
            "SELECT kind,task_id,data_json FROM events WHERE mission_id=? AND kind IN ('review-hold','review-hold-released') ORDER BY id DESC LIMIT 1",
            (mission_id,),
        ).fetchone()
        open_task = int(last["task_id"]) if last is not None and last["kind"] == "review-hold" and last["task_id"] is not None else None
        open_marker = int(json.loads(last["data_json"]).get("marker") or 0) if open_task is not None else 0
        still_open = hold is not None and open_task is not None and hold["task_id"] == open_task and hold["marker"] == open_marker
        if still_open or (hold is None and open_task is None):
            return hold
        with self._transaction():
            if open_task is not None:
                self._record_hold_release(mission_id, open_task, open_marker)
            if hold is not None:
                n = hold["task_ordinal"]
                self._event(mission_id, "review-hold", {
                    "task_ordinal": n, "marker": hold["marker"],
                    "summary": f"holding before the next task · task {n} awaits your review",
                }, task_id=hold["task_id"])
        return hold

    def _record_hold_release(self, mission_id: str, task_id: int, marker: int) -> None:
        task = self._task_row(task_id)
        ordinal = int(task["ordinal"])
        status = str(task["status"])
        same_round = self._verifying_marker(task_id)[0] == marker
        if status == "VERIFYING" and same_round:
            continued = marker in self._released_markers(self.get_mission(mission_id)["config"])
            how, text = ("continue", "continuing") if continued else ("auto-continue", "auto-continue is on")
            text = f"task {ordinal} still awaits your review; {text} and the next task may start"
        elif status == "COMPLETED":
            how, text = "approved", f"task {ordinal} approved"
        elif status in {"VERIFYING", "QUEUED", "READY", "FAILED"}:
            how, text = "rejected", f"task {ordinal} sent back for another attempt"
        else:
            how, text = status.lower(), f"task {ordinal} is {status.lower()}"
        self._event(mission_id, "review-hold-released", {"task_ordinal": ordinal, "marker": marker, "how": how, "summary": f"hold released · {text}"}, task_id=task_id)

    def verifier_running_tasks(self, mission_id: str, *, earlier_owner: Mapping[str, Any] | None = None) -> list[sqlite3.Row]:
        """``id`` and ``ordinal`` of VERIFYING tasks whose verifier a live controller has yet to finish.

        The controller writes ``verifier-due``, with its own identity, before a run can reach VERIFYING,
        and ``verifier-done`` when its verifier returns. A due event counts only while that controller
        holds the mission lock, so neither a crash nor a restart keeps the operator from deciding.
        ``earlier_owner`` is the holder seen before a read transaction began: one that has exited
        since is still the verifying controller in that older view.
        """
        rows = self.db.execute(
            "SELECT t.id,t.ordinal,json_extract(e.data_json,'$.controller.pid') AS pid,"
            "json_extract(e.data_json,'$.controller.process_start') AS process_start "
            "FROM tasks t JOIN events e ON e.id="
            "(SELECT MAX(d.id) FROM events d WHERE d.mission_id=t.mission_id AND d.kind='verifier-due' AND json_extract(d.data_json,'$.task_id')=t.id) "
            "WHERE t.mission_id=? AND t.status='VERIFYING' AND NOT EXISTS "
            "(SELECT 1 FROM events f WHERE f.mission_id=t.mission_id AND f.kind='verifier-done' AND json_extract(f.data_json,'$.task_id')=t.id AND f.id>e.id)",
            (mission_id,),
        ).fetchall()
        if not rows:
            return []
        owners = [self.controller_owner(mission_id), earlier_owner or {}]
        return [row for row in rows if row["pid"] is not None and any((row["pid"], row["process_start"]) == (owner.get("pid"), owner.get("process_start")) for owner in owners if owner)]

    def controller_owner(self, mission_id: str) -> dict[str, Any]:
        """The identity of the controller that holds the mission lock now, or ``{}``."""
        try:
            return MissionLock.read_owner(default_state_dir() / "locks", mission_id)
        except (OSError, ValueError):
            return {}

    def record_verification_attempt(self, task_id: int, result: dict[str, Any]) -> None:
        with self._transaction():
            task = self._task_row(task_id)
            if task["status"] != "VERIFYING":
                raise TransitionError(f"task is not awaiting verification: {task['status']}")
            self._event(str(task["mission_id"]), "verification-failed", result, task_id=task_id)

    def set_task_status(self, task_id: int, status: str) -> dict[str, Any]:
        status = status.upper()
        if status not in TASK_STATES:
            raise ValueError(f"invalid task status: {status}")
        with self._transaction():
            task = self._task_row(task_id)
            old = str(task["status"])
            if status != old and status not in TASK_TRANSITIONS[old]:
                raise TransitionError(f"task {task['ordinal']} is {old.lower()} and cannot become {status.lower()}")
            if status == "READY" and not self._dependencies_complete(task_id):
                raise TransitionError("task dependency is incomplete and prevents readiness")
            self.db.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (status, utc_now(), task_id))
            self._event(task["mission_id"], "task-status", {"from": old, "to": status}, task_id=task_id)
        return self.get_task(task_id)

    def _event_filter(self, mission_id: str, after: int, since_seconds: int, exclude_kinds: Iterable[str]) -> tuple[str, tuple[Any, ...]]:
        """WHERE clause and parameters for the events of one mission above a cursor, newer than an age, without some kinds."""
        where = "e.mission_id=? AND e.id>?"
        params: list[Any] = [mission_id, after]
        if since_seconds > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=since_seconds)
            where += " AND e.created_at>=?"
            params.append(cutoff.isoformat(timespec="seconds"))
        excluded = sorted(set(exclude_kinds))
        if excluded:
            where += f" AND e.kind NOT IN ({','.join('?' * len(excluded))})"
            params.extend(excluded)
        return where, tuple(params)

    def events(
        self,
        mission_id: str,
        *,
        after: int = 0,
        limit: int | None = None,
        newest: bool = False,
        since_seconds: int = 0,
        exclude_kinds: Iterable[str] = (),
    ) -> list[dict[str, Any]]:
        """A mission's events in ascending ID order.

        By default these are the first ``limit`` events above ``after``. With ``newest`` they are the
        last ``limit`` events that match, still returned oldest to newest. ``since_seconds`` keeps
        events at most that old, and ``exclude_kinds`` leaves kinds out before the limit applies.
        """
        self._mission_row(mission_id)
        if limit is not None and not 0 <= limit <= 1000:
            raise ValueError("event page limit must be between 0 and 1000")
        where, params = self._event_filter(mission_id, after, since_seconds, exclude_kinds)
        # A runtime event names its task in the data only.
        query = f"SELECT e.*, t.ordinal AS task_ordinal FROM events e LEFT JOIN tasks t ON t.id=COALESCE(e.task_id,json_extract(e.data_json,'$.task_id')) WHERE {where} ORDER BY e.id" + (" DESC" if newest else "")
        if limit is not None:
            query += " LIMIT ?"
            params += (limit,)
        rows = [
            {**dict(row), "data": normalize_event_data(row["kind"], json.loads(row["data_json"]))}
            for row in self.db.execute(query, params)
        ]
        return rows[::-1] if newest else rows

    def event_count(self, mission_id: str, *, after: int = 0, since_seconds: int = 0, exclude_kinds: Iterable[str] = ()) -> int:
        """How many events ``events`` could return for the same filters, ignoring the limit."""
        self._mission_row(mission_id)
        where, params = self._event_filter(mission_id, after, since_seconds, exclude_kinds)
        return int(self.db.execute(f"SELECT COUNT(*) FROM events e WHERE {where}", params).fetchone()[0])

    def last_event_id(self) -> int:
        """Highest event ID in this database: the worker's replication cursor."""
        return int(self.db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])

    def events_since(self, after: int, *, limit: int) -> list[dict[str, Any]]:
        """Events of every mission after ``after``, ascending; IDs may have pruning gaps."""
        if not 1 <= limit <= 1000:
            raise ValueError("event page limit must be between 1 and 1000")
        rows = self.db.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit))
        return [{**{key: row[key] for key in row.keys() if key != "data_json"}, "data": json.loads(row["data_json"])} for row in rows]

    def command_exists(self, command_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM commands WHERE id=?", (command_id,)).fetchone() is not None

    def prune_plumbing_events(
        self,
        mission_id: str,
        *,
        now: datetime | None = None,
        heartbeat_keep_seconds: int = HEARTBEAT_RETENTION_SECONDS,
        capacity_keep_seconds: int = CAPACITY_REFRESH_FULL_SECONDS,
        chunk: int = 2000,
        budget_seconds: float = 1.0,
    ) -> dict[str, Any]:
        """Bound the event kinds the controller writes on a timer, and old finished commands.

        A heartbeat every 5 s and a capacity refresh every minute made up about
        92% of a mission's events (roughly 70 MB a week). Heartbeats older than
        ``heartbeat_keep_seconds`` are deleted. Capacity refreshes older than
        ``capacity_keep_seconds`` are thinned to the last one in each 10-minute
        bucket. The newest row of each kind is never deleted, because
        status reads the latest heartbeat and latest capacity observation. Every
        other kind (task, operation, verification, operator and error events) is
        left alone.

        Rows are deleted in ``chunk``-sized transactions so a first pass over a
        large log does not hold the write lock for long, and the pass stops after
        ``budget_seconds``; ``complete`` is false when more remains and the call
        should be repeated. Returns ``{"deleted": {kind: count}, "complete": bool,
        "heartbeat_before": iso, "capacity_before": iso}``.
        """
        self._mission_row(mission_id)
        moment = now or datetime.now(timezone.utc)
        heartbeat_before = (moment - timedelta(seconds=int(heartbeat_keep_seconds))).isoformat(timespec="seconds")
        capacity_before = (moment - timedelta(seconds=int(capacity_keep_seconds))).isoformat(timespec="seconds")
        heartbeat_sql = (
            "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE mission_id=:mission AND kind='controller-heartbeat' AND created_at<:cutoff "
            "AND id<(SELECT MAX(id) FROM events WHERE mission_id=:mission AND kind='controller-heartbeat') ORDER BY id LIMIT :limit)"
        )
        deleted = {"controller-heartbeat": 0, **{kind: 0 for kind in THINNED_EVENT_KINDS}, "commands": 0}
        deadline = time.monotonic() + max(0.0, budget_seconds)
        complete = True
        while True:
            with self._transaction():
                count = max(0, self.db.execute(heartbeat_sql, {"mission": mission_id, "cutoff": heartbeat_before, "limit": int(chunk)}).rowcount)
            deleted["controller-heartbeat"] += count
            if count < chunk:
                break
            if time.monotonic() >= deadline:
                complete = False
                break
        for kind in THINNED_EVENT_KINDS if complete else ():
            # Rows are visited in id order in windows of ``chunk`` rows. A row goes when the next
            # older-than-cutoff row falls in the same 10-minute bucket (the first 15 characters of
            # the UTC timestamp), so the last row of each bucket stays, and so does the newest row.
            last = 0
            while True:
                rows = self.db.execute(
                    "SELECT id,substr(created_at,1,15) FROM events INDEXED BY events_mission_kind_id "
                    "WHERE mission_id=? AND kind=? AND id>? AND created_at<? ORDER BY id LIMIT ?",
                    (mission_id, kind, last, capacity_before, int(chunk) + 1),
                ).fetchall()
                doomed = [(int(rows[i][0]),) for i in range(len(rows) - 1) if rows[i][1] == rows[i + 1][1]]
                if doomed:
                    with self._transaction():
                        self.db.executemany("DELETE FROM events WHERE id=?", doomed)
                    deleted[kind] += len(doomed)
                if len(rows) <= chunk:
                    break
                last = int(rows[-1][0]) - 1
                if time.monotonic() >= deadline:
                    complete = False
                    break
            if not complete:
                break
        if complete:
            commands_before = (moment - timedelta(seconds=COMMAND_RETENTION_SECONDS)).isoformat(timespec="seconds")
            while True:
                with self._transaction():
                    count = max(0, self.db.execute(
                        "DELETE FROM commands WHERE id IN (SELECT id FROM commands WHERE mission_id=? AND status<>'QUEUED' AND updated_at<? ORDER BY updated_at LIMIT ?)",
                        (mission_id, commands_before, int(chunk)),
                    ).rowcount)
                deleted["commands"] += count
                if count < chunk:
                    break
                if time.monotonic() >= deadline:
                    complete = False
                    break
        return {"deleted": {kind: count for kind, count in deleted.items() if count}, "complete": complete,
                "heartbeat_before": heartbeat_before, "capacity_before": capacity_before}

    def record_events_pruned(self, mission_id: str, result: dict[str, Any]) -> int:
        """Audit record of a finished prune pass: which kinds lost how many rows, and the cutoffs used."""
        deleted = {str(kind): int(count) for kind, count in dict(result.get("deleted", {})).items()}
        return self.record_runtime_event(mission_id, "events-pruned", {
            "deleted": deleted,
            "total": sum(deleted.values()),
            "heartbeat_before": str(result.get("heartbeat_before", "")),
            "capacity_before": str(result.get("capacity_before", "")),
            "observed_at": utc_now(),
        })

    def retention_missions(self, *, finished_before: str | None = None) -> list[dict[str, Any]]:
        """Finished missions (COMPLETED or CANCELLED) with no unresolved operation, oldest first.

        ``finished_before`` keeps only those whose last update is older than that ISO time. A mission
        with an active operation is never returned, so retention cannot touch an operation's own rows.
        """
        finished = sorted(FINISHED_MISSION_STATUSES)
        active = sorted(ACTIVE_OPERATION_STATUSES)
        query = (
            f"SELECT id,status,updated_at FROM missions m WHERE status IN ({','.join('?' * len(finished))}) "
            f"AND NOT EXISTS (SELECT 1 FROM operations o WHERE o.mission_id=m.id AND o.status IN ({','.join('?' * len(active))}))"
        )
        params: list[Any] = [*finished, *active]
        if finished_before is not None:
            query += " AND updated_at<?"
            params.append(finished_before)
        return [dict(row) for row in self.db.execute(query + " ORDER BY updated_at,id", params)]

    def prune_retention(
        self,
        *,
        events_before: str | None = None,
        finished_before: str | None = None,
        operations_before: str | None = None,
        chunk: int = 2000,
        budget_seconds: float = 1.0,
    ) -> dict[str, Any]:
        """Apply the data-retention rules, in ``chunk``-sized transactions.

        Finished missions (COMPLETED or CANCELLED with no unresolved operation) get all three rules.
        A mission that is not finished (running, paused, stopped, failed or created) gets only the
        ``events_before`` rule below, limited to diagnostic events; its audit records, audit summaries,
        tasks, operations and commands are never touched.

        * ``events_before``: diagnostic events (``bridge_events.DIAGNOSTIC_KINDS``) created before this
          ISO time are deleted. Audit records and audit summaries stay. In a mission that is not finished
          the newest event of each kind is kept (status reads the latest ``controller-config``,
          ``controller-mode`` and similar), and ``capacity-refresh`` events are thinned to the last one in
          each hour instead of being deleted. Events of an operation that is still active are never deleted.
        * ``finished_before``: for a finished mission last updated before this time, every event except
          the audit summaries (``bridge_events.AUDIT_SUMMARY_KINDS``) is deleted. Mission and task rows stay.
        * ``operations_before``: operation and managed-process rows of a finished mission that ended
          before this time and no longer reference a log file are deleted. The size and SHA-256 of a
          pruned log stay in the ``operation-log-pruned`` event.

        A cutoff of ``None`` skips its rule. The pass stops after ``budget_seconds``; ``complete`` is false
        when more remains and the call should be repeated. Returns ``{"missions": {mission_id: {category:
        count}}, "complete": bool}`` with the categories ``events``, ``capacity_refreshes`` (thinned),
        ``finished_mission_events``, ``operations`` and ``managed_processes``.
        """
        from .bridge_events import AUDIT_SUMMARY_KINDS, DIAGNOSTIC_KINDS

        summary = sorted(AUDIT_SUMMARY_KINDS)
        diagnostic = sorted(DIAGNOSTIC_KINDS)
        active = sorted(ACTIVE_OPERATION_STATUSES)
        in_active = ",".join("?" * len(active))
        # Rows that belong to an unresolved operation are never deleted, even if the mission lookup raced.
        not_active_operation = f"(operation_id IS NULL OR operation_id NOT IN (SELECT id FROM operations WHERE status IN ({in_active})))"
        deadline = time.monotonic() + max(0.0, budget_seconds)
        missions: dict[str, dict[str, int]] = {}
        limit = max(1, int(chunk))

        def run(mission_id: str, category: str, sql: str, params: list[Any]) -> bool:
            """Delete in chunks; ``False`` when the time budget ran out with rows left."""
            while True:
                with self._transaction():
                    count = max(0, self.db.execute(sql, [*params, limit]).rowcount)
                if count:
                    bucket = missions.setdefault(mission_id, {})
                    bucket[category] = bucket.get(category, 0) + count
                if count < limit:
                    return True
                if time.monotonic() >= deadline:
                    return False

        def thin(mission_id: str, kind: str, before: str) -> bool:
            """Keep the last event of each hour among those older than ``before``; ``False`` when the budget ran out."""
            last = 0
            while True:
                rows = self.db.execute(
                    "SELECT id,substr(created_at,1,13) FROM events INDEXED BY events_mission_kind_id "
                    "WHERE mission_id=? AND kind=? AND id>? AND created_at<? ORDER BY id LIMIT ?",
                    (mission_id, kind, last, before, limit + 1),
                ).fetchall()
                doomed = [(int(rows[i][0]),) for i in range(len(rows) - 1) if rows[i][1] == rows[i + 1][1]]
                if doomed:
                    with self._transaction():
                        self.db.executemany("DELETE FROM events WHERE id=?", doomed)
                    bucket = missions.setdefault(mission_id, {})
                    bucket["capacity_refreshes"] = bucket.get("capacity_refreshes", 0) + len(doomed)
                if len(rows) <= limit:
                    return True
                last = int(rows[-1][0]) - 1
                if time.monotonic() >= deadline:
                    return False

        for mission in self.retention_missions():
            mission_id = str(mission["id"])
            steps: list[tuple[str, str, list[Any]]] = []
            if finished_before is not None and str(mission["updated_at"]) < finished_before:
                steps.append((
                    "finished_mission_events",
                    "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE mission_id=? "
                    f"AND kind NOT IN ({','.join('?' * len(summary))}) AND {not_active_operation} ORDER BY id LIMIT ?)",
                    [mission_id, *summary, *active],
                ))
            if events_before is not None:
                steps.append((
                    "events",
                    "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE mission_id=? "
                    f"AND kind IN ({','.join('?' * len(diagnostic))}) AND created_at<? AND {not_active_operation} ORDER BY id LIMIT ?)",
                    [mission_id, *diagnostic, events_before, *active],
                ))
            if operations_before is not None:
                steps.append((
                    "managed_processes",
                    "DELETE FROM managed_processes WHERE id IN (SELECT id FROM managed_processes WHERE mission_id=? "
                    "AND status NOT IN ('STARTING','PREPARED','RUNNING') AND updated_at<? ORDER BY updated_at LIMIT ?)",
                    [mission_id, operations_before],
                ))
                steps.append((
                    "operations",
                    "DELETE FROM operations WHERE id IN (SELECT id FROM operations WHERE mission_id=? AND logs_path IS NULL "
                    f"AND status NOT IN ({in_active}) AND updated_at<? ORDER BY updated_at LIMIT ?)",
                    [mission_id, *active, operations_before],
                ))
            for category, sql, params in steps:
                if not run(mission_id, category, sql, params):
                    return {"missions": missions, "complete": False}
        if events_before is not None:
            # Missions that are not finished: diagnostic events only, never the newest of a kind.
            others = [
                str(row[0]) for row in self.db.execute(
                    f"SELECT id FROM missions WHERE status NOT IN ({','.join('?' * len(FINISHED_MISSION_STATUSES))}) ORDER BY id",
                    sorted(FINISHED_MISSION_STATUSES),
                )
            ]
            timed = sorted(DIAGNOSTIC_KINDS - {"capacity-refresh"})
            for mission_id in others:
                if not run(
                    mission_id,
                    "events",
                    "DELETE FROM events WHERE id IN (SELECT e.id FROM events e WHERE e.mission_id=? "
                    f"AND e.kind IN ({','.join('?' * len(timed))}) AND e.created_at<? "
                    f"AND (e.operation_id IS NULL OR e.operation_id NOT IN (SELECT id FROM operations WHERE status IN ({in_active}))) "
                    "AND e.id<(SELECT MAX(l.id) FROM events l WHERE l.mission_id=e.mission_id AND l.kind=e.kind) ORDER BY e.id LIMIT ?)",
                    [mission_id, *timed, events_before, *active],
                ):
                    return {"missions": missions, "complete": False}
                if not thin(mission_id, "capacity-refresh", events_before):
                    return {"missions": missions, "complete": False}
        return {"missions": missions, "complete": True}

    # ---- mission deletion (PRD-038) ----
    # The tombstone table is created by the first deletion rather than by a schema migration, so a
    # database that never deletes a mission keeps its schema number and an older llm-bridge opens it.
    _TOMBSTONE_TABLE = (
        "CREATE TABLE IF NOT EXISTS mission_tombstones ("
        "mission_id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL, "
        "deleted_at TEXT NOT NULL, replicated_at TEXT) WITHOUT ROWID"
    )
    TOMBSTONE_KEEP_DAYS = 90
    TOMBSTONE_KEEP_COUNT = 1000

    def _has_tombstone_table(self) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mission_tombstones'").fetchone() is not None

    def delete_mission(self, mission_id: str) -> dict[str, Any]:
        """Remove a mission and everything the database holds about it, in one transaction.

        Only a mission that never started or has ended or been stopped may be deleted
        (``DELETABLE_MISSION_STATUSES``); any other state raises ``TransitionError``. The tasks,
        dependencies, amendments, operations, events, queued commands, managed processes and task
        counters of the mission go with it. A tombstone row (identifier, name, final status, time)
        replaces it: the worker replicates the tombstone to the coordinator, which then drops its copy.
        The result lists the counts and the log files the operations referenced, which the caller removes
        after the commit.
        """
        with self._transaction():
            mission = self._mission_row(mission_id)
            status = str(mission["status"])
            if status not in DELETABLE_MISSION_STATUSES:
                raise TransitionError(mission_delete_refusal(mission_id, status))
            count = lambda table: int(self.db.execute(f"SELECT COUNT(*) FROM {table} WHERE mission_id=?", (mission_id,)).fetchone()[0])  # noqa: E731 - table names are literals below
            counts = {"tasks": count("tasks"), "events": count("events"), "operations": count("operations")}
            log_paths = [str(row[0]) for row in self.db.execute(
                "SELECT logs_path FROM operations WHERE mission_id=? AND logs_path IS NOT NULL", (mission_id,))]
            self.db.execute(self._TOMBSTONE_TABLE)
            self._leave_group(mission_id)
            self.db.execute("DELETE FROM missions WHERE id=?", (mission_id,))  # the foreign keys cascade to every dependent table
            self.db.execute("DELETE FROM mission_task_counts WHERE mission_id=?", (mission_id,))  # has no foreign key
            now = utc_now()
            self.db.execute(
                "INSERT OR REPLACE INTO mission_tombstones(mission_id,name,status,deleted_at,replicated_at) VALUES(?,?,?,?,NULL)",
                (mission_id, str(mission["name"]), status, now),
            )
            cutoff = (datetime.now(timezone.utc) - timedelta(days=self.TOMBSTONE_KEEP_DAYS)).isoformat(timespec="seconds")
            self.db.execute("DELETE FROM mission_tombstones WHERE deleted_at<?", (cutoff,))
            self.db.execute(
                "DELETE FROM mission_tombstones WHERE mission_id NOT IN "
                "(SELECT mission_id FROM mission_tombstones ORDER BY deleted_at DESC,mission_id LIMIT ?)",
                (self.TOMBSTONE_KEEP_COUNT,),
            )
        return {"mission_id": mission_id, "name": str(mission["name"]), "status": status, "deleted_at": now,
                "log_paths": log_paths, **counts}

    def pending_tombstones(self, limit: int = 50) -> list[str]:
        """Identifiers of deleted missions the coordinator has not yet been told about, oldest first."""
        if not self._has_tombstone_table():
            return []
        return [str(row[0]) for row in self.db.execute(
            "SELECT mission_id FROM mission_tombstones WHERE replicated_at IS NULL ORDER BY deleted_at,mission_id LIMIT ?", (int(limit),))]

    def mark_tombstones_replicated(self, mission_ids: Iterable[str]) -> None:
        ids = [str(item) for item in mission_ids]
        if not ids or not self._has_tombstone_table():
            return
        with self._transaction():
            self.db.executemany("UPDATE mission_tombstones SET replicated_at=? WHERE mission_id=?", [(utc_now(), item) for item in ids])

    def tombstone(self, mission_id: str) -> dict[str, Any] | None:
        """The tombstone of a deleted mission, or ``None``."""
        if not self._has_tombstone_table():
            return None
        row = self.db.execute("SELECT * FROM mission_tombstones WHERE mission_id=?", (mission_id,)).fetchone()
        return None if row is None else dict(row)

    def operations_with_logs(self, mission_id: str, *, limit: int) -> list[dict[str, Any]]:
        """Operations of a mission that still reference a log file, oldest first."""
        self._mission_row(mission_id)
        rows = self.db.execute(
            "SELECT id,task_id,logs_path FROM operations WHERE mission_id=? AND logs_path IS NOT NULL ORDER BY created_at,id LIMIT ?",
            (mission_id, int(limit)),
        )
        return [dict(row) for row in rows]

    def logs_path_references(self, logs_path: str) -> int:
        """How many operations (of any mission) still reference exactly this log file."""
        return int(self.db.execute("SELECT COUNT(*) FROM operations WHERE logs_path=?", (logs_path,)).fetchone()[0])

    def prune_migration_backups(self, keep: int) -> list[Path]:
        """Delete schema-migration backups beyond the ``keep`` newest; returns the removed paths.

        Each removal is appended to ``migrations.log`` beside the database. A backup that cannot be
        deleted is skipped and stays listed on the next pass.
        """
        if keep < 1:
            raise ValueError("at least one migration backup must be kept")
        backups = self._backups()
        removed: list[Path] = []
        for _stamp, version, path in backups[: max(0, len(backups) - keep)]:
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                continue
            removed.append(path)
            line = f"{utc_now()} pruned schema {version} backup {path} ({size} bytes); keeping the newest {keep}\n"
            try:
                log = os.open(self.path.with_name("migrations.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(log, line.encode("utf-8"))
                finally:
                    os.close(log)
            except OSError:
                pass  # the audit event of the pass still records the count
        return removed

    def record_retention_pruned(self, mission_id: str, result: dict[str, Any]) -> int:
        """Audit record of a data-retention pass: rows, files and backups removed per category, with the cutoffs used."""
        deleted = {str(category): int(count) for category, count in dict(result.get("deleted", {})).items() if int(count)}
        missions = {str(key): {str(c): int(n) for c, n in dict(value).items()} for key, value in list(dict(result.get("missions", {})).items())[:20]}
        retention: dict[str, Any] = {
            "cutoffs": {str(key): str(value) for key, value in dict(result.get("cutoffs", {})).items()},
            "missions": missions,
            "mission_count": int(result.get("mission_count", len(missions))),
        }
        return self.record_runtime_event(mission_id, "events-pruned", {
            "deleted": deleted,
            "total": sum(deleted.values()),
            "retention": retention,
            "observed_at": utc_now(),
        })

    def refresh_runtime_event(self, event_id: int, data: dict[str, Any]) -> bool:
        """Replace an observation event's payload and time with a newer identical-state observation.

        For ``capacity-refresh`` rows only. When a refresh finds the same state as
        the previous one, the previous row is brought up to date instead of
        appending a duplicate, so the observation age stays true and the log does
        not grow.
        """
        bounded = json.loads(self._json(data))
        if len(self._json(bounded).encode("utf-8")) > 16_384:
            raise ValueError("runtime event payload exceeds 16 KiB")
        with self._transaction():
            cursor = self.db.execute(
                "UPDATE events SET data_json=?,created_at=? WHERE id=? AND kind='capacity-refresh'",
                (self._json(bounded), utc_now(), int(event_id)),
            )
            return cursor.rowcount == 1

    def latest_event_id(self, mission_id: str, kinds: tuple[str, ...]) -> int:
        """Id of the newest event of any of ``kinds`` (0 when there is none), read through the kind index."""
        newest = 0
        for kind in kinds:
            row = self.db.execute(
                "SELECT id FROM events INDEXED BY events_mission_kind_id WHERE mission_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                (mission_id, kind),
            ).fetchone()
            if row is not None:
                newest = max(newest, int(row[0]))
        return newest

    def latest_event(self, mission_id: str, kind: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM events INDEXED BY events_mission_kind_id WHERE mission_id=? AND kind=? ORDER BY id DESC LIMIT 1",
            (mission_id, kind),
        ).fetchone()
        return None if row is None else {**dict(row), "data": normalize_event_data(row["kind"], json.loads(row["data_json"]))}

    def recent_task_history(self, mission_id: str, task_id: int, limit: int = 20) -> list[sqlite3.Row]:
        """The newest ``limit`` events of a task or of its operations, newest first.

        Two indexed slices (``events_task_id`` and ``events_operation_id``) are
        merged. The second slice skips rows already tagged with the task, so no
        event appears twice. ``INDEXED BY`` and the unary ``+`` on ``mission_id`` keep
        the planner from choosing the mission-wide index to avoid a sort. The earlier single ``task_id=? OR operation_id IN (...)``
        predicate could use neither index and walked the mission's events from the
        newest end until it found enough matches, which is the whole log (about
        0.85 s per 1M events) when the task's events are old.
        """
        bound = max(1, int(limit))
        return self.db.execute(
            "SELECT id,kind,data_json,created_at FROM ("
            "SELECT * FROM (SELECT id,kind,data_json,created_at FROM events INDEXED BY events_task_id WHERE task_id=:task AND +mission_id=:mission ORDER BY id DESC LIMIT :limit) "
            "UNION ALL "
            "SELECT * FROM (SELECT id,kind,data_json,created_at FROM events INDEXED BY events_operation_id WHERE operation_id IN (SELECT id FROM operations WHERE task_id=:task) "
            "AND +mission_id=:mission AND task_id IS NOT :task ORDER BY id DESC LIMIT :limit)"
            ") ORDER BY id DESC LIMIT :limit",
            {"task": int(task_id), "mission": mission_id, "limit": bound},
        ).fetchall()

    def record_runtime_event(self, mission_id: str, kind: str, data: dict[str, Any]) -> int:
        if not kind or len(kind) > 100:
            raise ValueError("runtime event kind must be a non-empty value up to 100 characters")
        bounded = json.loads(self._json(data))
        if len(self._json(bounded).encode("utf-8")) > 16_384:
            raise ValueError("runtime event payload exceeds 16 KiB")
        with self._transaction():
            self._mission_row(mission_id)
            self._event(mission_id, kind, bounded)
            return int(self.db.execute("SELECT last_insert_rowid()").fetchone()[0])

    def task_notice_cursor(self, mission_id: str, operation_id: str) -> int:
        """Event ID after which task changes are news for a running provider.

        The newer of the operation's `operation-prepared` event and the `through_event_id` of its last
        `task-notice-delivered` event, so a restarted controller does not announce a task twice.
        """
        row = self.db.execute(
            "SELECT COALESCE(MAX(CASE WHEN kind='operation-prepared' THEN id END),0) AS prepared FROM events WHERE mission_id=? AND operation_id=?",
            (mission_id, operation_id),
        ).fetchone()
        cursor = int(row["prepared"])
        last = self.db.execute(
            "SELECT data_json FROM events WHERE mission_id=? AND operation_id=? AND kind='task-notice-delivered' ORDER BY id DESC LIMIT 1",
            (mission_id, operation_id),
        ).fetchone()
        if last is not None:
            try:
                cursor = max(cursor, int(json.loads(last["data_json"]).get("through_event_id", 0)))
            except (ValueError, TypeError):
                pass
        return cursor

    def task_notice_candidates(self, mission_id: str, after_id: int, *, limit: int = 200) -> list[dict[str, Any]]:
        """`task-added` and `task-amended` events above ``after_id`` with the task's number, title and current status."""
        rows = self.db.execute(
            "SELECT e.id,e.kind,e.task_id,t.ordinal,t.title,t.status FROM events e JOIN tasks t ON t.id=e.task_id "
            "WHERE e.mission_id=? AND e.id>? AND e.kind IN ('task-added','task-amended') AND t.origin='operator' ORDER BY e.id LIMIT ?",
            (mission_id, int(after_id), int(limit)),
        )
        return [dict(row) for row in rows]

    def record_task_notice(self, mission_id: str, operation_id: str, *, through_event_id: int, tasks: list[dict[str, Any]], text_bytes: int = 0) -> None:
        """Record that a running provider was told about ``tasks`` (the durable half of the no-duplicate rule)."""
        with self._transaction():
            self._mission_row(mission_id)
            self._event(mission_id, "task-notice-delivered", {
                "operation_id": operation_id,
                "through_event_id": int(through_event_id),
                "tasks": tasks[:50],
                "task_count": len(tasks),
                "text_bytes": int(text_bytes),
            }, operation_id=operation_id)

    def record_task_notice_deferred(self, mission_id: str, operation_id: str, *, reason: str, tasks: list[dict[str, Any]], waited_seconds: int) -> None:
        """Record once that a notice could not be typed (for example the composer holds an unsent draft)."""
        with self._transaction():
            self._mission_row(mission_id)
            self._event(mission_id, "task-notice-deferred", {
                "operation_id": operation_id,
                "reason": reason,
                "tasks": tasks[:50],
                "task_count": len(tasks),
                "waited_seconds": int(waited_seconds),
            }, operation_id=operation_id)

    def set_mission_config_value(self, mission_id: str, key: str, value: Any, *, event_kind: str) -> dict[str, Any]:
        if not key or key in {"id", "cwd", "objective"}:
            raise ValueError("invalid mutable mission config key")
        with self._transaction():
            mission = self._mission_row(mission_id)
            config = json.loads(mission["config_json"])
            config[key] = value
            self.db.execute(
                "UPDATE missions SET config_json=?,updated_at=? WHERE id=?",
                (self._json(config), utc_now(), mission_id),
            )
            self._event(mission_id, event_kind, {"key": key, "value": value})
        return self.get_mission(mission_id)

    def set_rotation(self, mission_id: str, *, providers: str, routes: str, source: str) -> dict[str, Any]:
        """Persist the mission's saved rotation and record the change.

        Returns ``{"changed", "from", "to", "mission"}``. No event is recorded
        when the rotation is already the saved one.
        """
        with self._transaction():
            mission = self._mission_row(mission_id)
            config = json.loads(mission["config_json"])
            before = rotation_label(config.get("providers"), config.get("routes"))
            after = rotation_label(providers, routes)
            if (str(config.get("providers", "")), str(config.get("routes", ""))) != (providers, routes):
                config["providers"], config["routes"] = providers, routes
                self.db.execute("UPDATE missions SET config_json=?,updated_at=? WHERE id=?", (self._json(config), utc_now(), mission_id))
            if before and before != after:
                self._event(mission_id, "rotation-changed", {"from": before, "to": after, "providers": providers, "routes": routes, "source": source})
        return {"changed": bool(before) and before != after, "from": before, "to": after, "mission": self.get_mission(mission_id)}

    def hold_mission(self, mission_id: str, values: dict[str, Any]) -> dict[str, Any]:
        """Save a hold reason (and any related values) and pause a running mission in one transaction.

        A reader never sees the status ``PAUSED`` without the reason, or the reason on a mission that kept running.
        """
        with self._transaction():
            self.set_mission_config_values(mission_id, values, event_kind="mission-held")
            if str(self._mission_row(mission_id)["status"]) == "RUNNING":
                self.set_mission_status(mission_id, "PAUSED")
        return self.get_mission(mission_id)

    def set_mission_config_values(self, mission_id: str, values: dict[str, Any], *, event_kind: str,
                                  event_data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Atomically persist a related set of controller configuration values."""
        if not values or any(not key or key in {"id", "cwd", "objective"} for key in values):
            raise ValueError("invalid mutable mission config values")
        with self._transaction():
            mission = self._mission_row(mission_id)
            config = json.loads(mission["config_json"])
            changed = {key: value for key, value in values.items() if config.get(key) != value}
            if changed:
                config.update(changed)
                self.db.execute(
                    "UPDATE missions SET config_json=?,updated_at=? WHERE id=?",
                    (self._json(config), utc_now(), mission_id),
                )
                if event_kind:
                    self._event(mission_id, event_kind, event_data or {"values": changed})
        return self.get_mission(mission_id)

    def record_pruned_operation_log(self, mission_id: str, path: str, *, size_bytes: int, sha256: str) -> int:
        """Detach an expired raw log reference while preserving its digest.

        ``updated_at`` stays the time the operation ended, because the retention rule for operation rows measures age from it.
        """
        with self._transaction():
            self._mission_row(mission_id)
            rows = self.db.execute(
                "SELECT id,task_id FROM operations WHERE mission_id=? AND logs_path=?",
                (mission_id, path),
            ).fetchall()
            for row in rows:
                self.db.execute("UPDATE operations SET logs_path=NULL WHERE id=?", (row["id"],))
                self._event(mission_id, "operation-log-pruned", {
                    "operation_id": str(row["id"]),
                    "path": path,
                    "size_bytes": int(size_bytes),
                    "sha256": sha256,
                }, task_id=int(row["task_id"]), operation_id=str(row["id"]))
            return len(rows)

    def operation_logs_in_directory(self, mission_id: str, directory: str | os.PathLike[str]) -> list[dict[str, Any]]:
        """Return only operation logs beneath a directory using the logs index."""
        self._mission_row(mission_id)
        prefix = os.path.join(os.fspath(directory), "")
        # '/' sorts below '0' under SQLite's default BINARY collation, so the
        # half-open range includes all descendants but excludes similarly
        # prefixed sibling paths.
        upper = prefix[:-1] + "0"
        rows = self.db.execute(
            "SELECT id,task_id,logs_path FROM operations WHERE mission_id=? AND logs_path>=? AND logs_path<?",
            (mission_id, prefix, upper),
        ).fetchall()
        return [dict(row) for row in rows]

    def prepare_managed_process(self, mission_id: str, task_id: int, *, kind: str) -> str:
        # The setup command of a new worktree runs before the task's first operation.
        allowed = {"verifier": ("VERIFYING",), "setup": ("QUEUED", "READY", "RUNNING")}.get(kind)
        if allowed is None:
            raise ValueError("unsupported managed process kind")
        process_id = uuid.uuid4().hex
        with self._transaction():
            mission = self._mission_row(mission_id)
            task = self._task_row(task_id)
            if task["mission_id"] != mission_id:
                raise TransitionError("managed process task belongs to another mission")
            if mission["status"] != "RUNNING" or task["status"] not in allowed:
                raise TransitionError(f"{kind} process requires a running mission and a task in {' or '.join(allowed)}")
            now = utc_now()
            self.db.execute(
                "INSERT INTO managed_processes(id,mission_id,task_id,kind,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (process_id, mission_id, task_id, kind, "STARTING", now, now),
            )
            self._event(mission_id, "managed-process-prepared", {"process_id": process_id, "kind": kind}, task_id=task_id)
        return process_id

    def mark_managed_process_running(self, process_id: str, *, process_pid: int, process_start: str) -> dict[str, Any]:
        if process_pid < 2 or not process_start:
            raise ValueError("managed process requires a valid pid and start token")
        with self._transaction():
            row = self._managed_process_row(process_id)
            if row["status"] != "STARTING":
                raise TransitionError(f"managed process is not starting: {row['status']}")
            self.db.execute(
                "UPDATE managed_processes SET process_pid=?,process_start=?,status='RUNNING',updated_at=? WHERE id=?",
                (int(process_pid), process_start, utc_now(), process_id),
            )
            self._event(str(row["mission_id"]), "managed-process-started", {
                "process_id": process_id, "kind": row["kind"], "process_pid": int(process_pid),
            }, task_id=int(row["task_id"]))
        return self.get_managed_process(process_id)

    def finish_managed_process(self, process_id: str, *, exit_code: int | None, status: str = "EXITED") -> dict[str, Any]:
        if status not in {"EXITED", "TERMINATED", "FAILED", "UNCERTAIN"}:
            raise ValueError("invalid managed process result status")
        with self._transaction():
            row = self._managed_process_row(process_id)
            if row["status"] not in {"STARTING", "RUNNING"}:
                if row["status"] == status and row["exit_code"] == exit_code:
                    return self.get_managed_process(process_id)
                raise TransitionError(f"managed process is already resolved: {row['status']}")
            self.db.execute(
                "UPDATE managed_processes SET status=?,exit_code=?,updated_at=? WHERE id=?",
                (status, exit_code, utc_now(), process_id),
            )
            self._event(str(row["mission_id"]), "managed-process-exited", {
                "process_id": process_id, "kind": row["kind"], "status": status, "exit_code": exit_code,
            }, task_id=int(row["task_id"]))
        return self.get_managed_process(process_id)

    def get_managed_process(self, process_id: str) -> dict[str, Any]:
        return dict(self._managed_process_row(process_id))

    def unresolved_managed_processes(self, mission_id: str) -> list[dict[str, Any]]:
        self._mission_row(mission_id)
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM managed_processes WHERE mission_id=? AND status IN ('STARTING','RUNNING') ORDER BY created_at,id",
            (mission_id,),
        )]

    def _managed_process_row(self, process_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM managed_processes WHERE id=?", (process_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown managed process {process_id}")
        return row

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> BridgeStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class MissionLock:
    """Non-blocking lifetime flock for one mission process owner."""

    def __init__(self, directory: str | Path, mission_id: str, *, kind: str = "") -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", mission_id):
            raise ValueError("invalid mission id for lock")
        self.directory = Path(directory).expanduser().absolute()
        self.mission_id = mission_id
        # ``kind`` names a second lock for the same mission (the launcher's
        # start lock); the default is the controller's lifetime lock.
        self.path = self.directory / (f"mission-{mission_id}.{kind}.lock" if kind else f"mission-{mission_id}.lock")
        self._file: Any | None = None

    def acquire(self, timeout: float = 0.0, poll: float = 0.02) -> None:
        """Take the lock without blocking indefinitely.

        With a positive ``timeout`` a busy lock is retried every ``poll``
        seconds, so a momentary liveness probe by another process is not
        mistaken for a controller that owns the mission. Raises
        ``BlockingIOError`` when the lock is still held after the timeout.
        """
        if self._file is not None:
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise PermissionError(f"mission lock directory must be owned by this user and private: {self.directory}")
        stream = self.path.open("a+")
        try:
            os.chmod(self.path, 0o600)
            deadline = time.monotonic() + max(0.0, timeout)
            while True:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(poll)
        except BaseException:
            # Only a lock that is really held is kept in ``_file``; a later
            # acquire() must not mistake a half-opened file for ownership.
            stream.close()
            raise
        self._file = stream

    def write_owner(self, record: Mapping[str, Any]) -> None:
        """Record who holds the lock, in the lock file itself, while holding it."""
        if self._file is None:
            raise RuntimeError("the lock is not held")
        self._file.seek(0)
        self._file.truncate(0)
        self._file.write(json.dumps(dict(record), sort_keys=True) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())

    @classmethod
    def read_owner(cls, directory: str | Path, mission_id: str) -> dict[str, Any]:
        """The identity record of the current holder; ``{}`` when the lock is free or has no record.

        A record left by a holder that has since exited is never returned: the
        lock must be held right now.
        """
        if not cls.is_held(directory, mission_id):
            return {}
        try:
            record = json.loads(cls(directory, mission_id).path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return record if isinstance(record, dict) else {}

    @classmethod
    def is_held(cls, directory: str | Path, mission_id: str) -> bool:
        """Whether some process currently owns this mission's controller lock.

        Uses a non-blocking shared probe on a read-only descriptor so it never
        creates the lock file and concurrent probes do not mask each other.
        """
        path = cls(directory, mission_id).path
        try:
            stream = path.open("r")
        except OSError:
            return False
        try:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError:
                return True  # e.g. ENOLCK: absence of a controller is not proven, so do not report one as gone
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return False
        finally:
            stream.close()

    def release(self) -> None:
        if self._file is not None:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            self._file.close()
            self._file = None

    def __enter__(self) -> MissionLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


_RAISE: Any = object()


def controller_running(mission_id: str, *, on_error: bool | None = _RAISE) -> bool | None:
    """Whether a live process holds this mission's controller lock.

    The probe is non-blocking and never creates the lock file. Callers differ
    in what an unreadable lock means, so that is explicit: by default an
    ``OSError`` or ``ValueError`` from the probe propagates (the command line,
    which reports it); ``on_error=None`` returns ``None`` for "unknown" (the
    launcher, which shows the mission without a controller claim); and
    ``on_error=False`` returns ``False`` (the switcher, which lists the
    mission as not running).
    """
    try:
        return MissionLock.is_held(default_state_dir() / "locks", mission_id)
    except (OSError, ValueError):
        if on_error is _RAISE:
            raise
        return on_error
