"""``--setup CMD``: one command that prepares a new worktree before the first provider run.

A new worktree has no git-ignored files (``node_modules``, ``.venv``), so a verifier often needs
this. The command is an argument list without a shell, set only by the local operator. It runs
once: a success is recorded in the mission, a failure holds the mission and the next start runs it
again.
"""

from __future__ import annotations

import os
import shlex
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 600.0
MAX_TIMEOUT_SECONDS = 3600.0
HOLD_REASON = "setup-failed"
_SHELL_WORDS = frozenset({"&&", "||", "|", ";", "&", ">", ">>", "<", "2>", "2>&1", "&>"})
_STOP_STATUSES = frozenset({"STOPPING", "STOPPED", "CANCELLED"})


def config_from(args: Any) -> dict[str, Any]:
    """``{"setup": ...}`` from ``--setup`` and ``--setup-timeout``, or ``{}``; raises ``ValueError``."""
    command, timeout = getattr(args, "setup", None), getattr(args, "setup_timeout", None)
    if command is None:
        if timeout is not None:
            raise ValueError("--setup-timeout needs --setup COMMAND")
        return {}
    if getattr(args, "isolate", "none") != "worktree":
        raise ValueError("--setup prepares a new worktree: add --isolate worktree")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"--setup cannot be split into words: {exc}") from None
    if not argv:
        raise ValueError("--setup needs a command, for example --setup \"npm ci\"")
    if any(word in _SHELL_WORDS or word.endswith(";") for word in argv):
        raise ValueError("--setup is not run through a shell, so && || | ; > and < do not work; use --setup \"sh -c '...'\"")
    seconds = DEFAULT_TIMEOUT_SECONDS if timeout is None else float(timeout)
    if not 0 < seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"--setup-timeout must be between 0 and {int(MAX_TIMEOUT_SECONDS)} seconds")
    return {"setup": {"argv": argv, "timeout_seconds": seconds}}


def running_since(db: sqlite3.Connection, mission_id: str) -> str | None:
    row = db.execute("SELECT created_at FROM managed_processes WHERE mission_id=? AND kind='setup' AND status IN ('STARTING','RUNNING')",
                     (mission_id,)).fetchone()
    return str(row[0]) if row is not None else None


def ensure(store: Any, mission: dict[str, Any], task_id: int, *, runtime: Path, progress: Any = None) -> bool:
    """Run the setup command if it has not succeeded yet. ``False``: do not launch a provider now."""
    config = mission.get("config") or {}
    setup = config.get("setup")
    if not setup or config.get("setup_done"):
        return True
    from . import bridge_publish, bridge_runtime

    mission_id = str(mission["id"])
    argv = [str(item) for item in setup["argv"]]
    log_path = runtime / "setup.log"
    process_id = store.prepare_managed_process(mission_id, task_id, kind="setup")
    finished: list[int] = []
    owned: list[tuple[int, str]] = []
    late: list[bool] = []
    deadline = time.monotonic() + float(setup["timeout_seconds"])

    def started(pid: int, token: str) -> None:
        owned.append((pid, token))
        store.mark_managed_process_running(process_id, process_pid=pid, process_start=token)

    def should_stop() -> bool:
        stopping = str(store.get_mission(mission_id)["status"]) in _STOP_STATUSES
        if not stopping and time.monotonic() < deadline:
            return False
        if not stopping:
            late.append(True)
        for pid, token in owned:  # the whole tree: a child in its own session is not in the process group
            try:
                bridge_runtime._terminate_owned_process_group(pid, token)
            except OSError:
                pass  # the caller still kills the process group
        return True

    def ended(code: int) -> None:
        store.finish_managed_process(process_id, exit_code=code, status="EXITED")
        finished.append(code)

    try:
        result = bridge_runtime._run_bounded_verifier(
            argv, str(mission["cwd"]), float(setup["timeout_seconds"]) + 30, log_path, on_started=started, on_finished=ended,
            should_stop=should_stop, stop_check_seconds=0.1,
            on_tick=progress.tick if progress is not None else None)
    except OSError as exc:
        log_path.write_text(f"could not start: {exc}\n", encoding="utf-8")
        os.chmod(log_path, 0o600)
        result, outcome = {"exit_code": None}, f"could not start ({exc.strerror or exc})"
    else:
        if result.get("interrupted") and not late:
            return False
        result["timed_out"] = result["timed_out"] or bool(late)
        outcome = f"timed out after {setup['timeout_seconds']:g} s" if result["timed_out"] else f"exit status {result['exit_code']}"
    finally:
        if not finished:
            store.finish_managed_process(process_id, exit_code=None, status="FAILED")
    if result["exit_code"] == 0 and not result.get("timed_out"):
        store.set_mission_config_value(mission_id, "setup_done", True, event_kind="setup-finished")
        return True
    program = argv[0][:150]  # not the arguments: events are replicated and an argument may be a secret
    store.record_runtime_event(mission_id, "setup-failed", {"command": program, "outcome": outcome, "log_path": str(log_path)})
    bridge_publish.hold_mission(store, mission_id, HOLD_REASON, f"{program}: {outcome} · log: {log_path}")
    return False
