"""``--setup CMD``: one command that prepares a new worktree before the first provider run.

A new worktree has no git-ignored files (``node_modules``, ``.venv``), so a verifier often needs
this. The command is an argument list without a shell, set only by the local operator. It runs
once: a success is recorded in the mission, a failure holds the mission and the next start runs it
again.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 600.0
MAX_TIMEOUT_SECONDS = 3600.0
HOLD_REASON = "setup-failed"
_QUOTED = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.""")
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
    if re.search(r"[;&|<>]", _QUOTED.sub("", command)) or argv[0] == "cd" or re.match(r"\w+=", argv[0]):
        raise ValueError("--setup is not run through a shell, so && || | ; > < cd and NAME=value do not work; use --setup \"sh -c '...'\"")
    seconds = DEFAULT_TIMEOUT_SECONDS if timeout is None else float(timeout)
    if not 0 < seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"--setup-timeout must be between 0 and {int(MAX_TIMEOUT_SECONDS)} seconds")
    return {"setup": {"argv": argv, "timeout_seconds": seconds}}


def running_since(db: sqlite3.Connection, mission_id: str) -> str | None:
    row = db.execute("SELECT created_at FROM managed_processes WHERE mission_id=? AND kind='setup' AND status IN ('STARTING','RUNNING')",
                     (mission_id,)).fetchone()
    return str(row[0]) if row is not None else None


def change(args: argparse.Namespace) -> dict[str, Any]:
    """``mission set --setup``: replace the command; it runs before the next provider run."""
    from . import bridge
    from .bridge_store import TransitionError

    mission_id = str(args.mission)
    if any(getattr(args, name, None) is not None for name in ("auto_continue", "teams", "token_spend", "suspend_when_rate_limited")):
        raise ValueError("change --setup on its own, then the other settings")
    with bridge.open_store() as store:
        if running_since(store.db, mission_id) and bridge.controller_running(mission_id):
            short = mission_id[:8]
            raise TransitionError(f"the setup of mission {short} is running; stop it first, then set the command again: llm-bridge stop --mission {short}")
        isolation = store.get_mission(mission_id).get("isolation")
        setup = config_from(argparse.Namespace(setup=args.setup, setup_timeout=args.setup_timeout, isolate=isolation))
        store.set_mission_config_values(mission_id, {**setup, "setup_done": False}, event_kind="mission-setup-changed",
                                        event_data={"program": setup["setup"]["argv"][0]})
    return {"schema_version": 1, "mission_id": mission_id, "detail": "Setup command changed"}


def made_paths(made: dict[str, Any], before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """The ignored paths a run of Bridge's made, added to ``made``; only those may be removed with a worktree.

    A path that was there before stays the operator's, unless an earlier run made it and nobody changed it since.
    A file is recorded with its size and mtime, a folder with the end of the run that made it.
    """
    from .bridge_isolation import stored

    ended = time.time()
    made = dict(made)
    for path, signature in after.items():
        if path not in before or (signature is not None and made.get(stored(path)) == before[path]):
            made[stored(path)] = ended if signature is None else signature
    return made


def _record_paths(store: Any, mission_id: str, before: dict[str, Any], after: dict[str, Any]) -> None:
    made = made_paths(store.get_mission(mission_id)["config"].get("setup_paths") or {}, before, after)
    if made:
        store.set_mission_config_values(mission_id, {"setup_paths": made}, event_kind="")


def ensure(store: Any, mission: dict[str, Any], task_id: int, *, runtime: Path, progress: Any = None) -> bool:
    """Run the setup command if it has not succeeded yet. ``False``: do not launch a provider now."""
    config = mission.get("config") or {}
    setup = config.get("setup")
    if not setup or config.get("setup_done"):
        return True
    from . import bridge_isolation, bridge_publish, bridge_runtime

    mission_id = str(mission["id"])
    argv = [str(item) for item in setup["argv"]]
    log_path = runtime / "setup.log"
    process_id = store.prepare_managed_process(mission_id, task_id, kind="setup")
    finished: list[int] = []
    owned: list[tuple[int, str]] = []

    def started(pid: int, token: str) -> None:
        owned.append((pid, token))
        store.mark_managed_process_running(process_id, process_pid=pid, process_start=token)

    def ended(code: int) -> None:
        store.finish_managed_process(process_id, exit_code=code, status="EXITED")
        finished.append(code)

    def kill(proc: Any) -> None:
        for pid, token in owned:  # the whole tree: a child in its own session is not in the process group
            try:
                bridge_runtime._terminate_owned_process_group(pid, token)
            except OSError:
                pass
        bridge_runtime._kill_process_group(proc)

    worktree = str(mission["worktree_path"])
    before = bridge_isolation.ignored(worktree)
    interrupted = False
    try:
        result = bridge_runtime._run_bounded_verifier(
            argv, str(mission["cwd"]), float(setup["timeout_seconds"]), log_path, on_started=started, on_finished=ended, kill=kill,
            should_stop=lambda: str(store.get_mission(mission_id)["status"]) in _STOP_STATUSES,
            on_tick=progress.tick if progress is not None else None)
    except OSError as exc:
        log_path.write_text(f"could not start: {exc}\n", encoding="utf-8")
        os.chmod(log_path, 0o600)
        result, outcome = {"exit_code": None}, f"could not start ({exc.strerror or exc})"
    else:
        interrupted = bool(result.get("interrupted"))
        outcome = f"timed out after {setup['timeout_seconds']:g} s" if result["timed_out"] else f"exit status {result['exit_code']}"
    finally:
        if not finished:
            store.finish_managed_process(process_id, exit_code=None, status="FAILED")
    _record_paths(store, mission_id, before, bridge_isolation.ignored(worktree))
    if interrupted:
        return False
    if result["exit_code"] == 0 and not result.get("timed_out"):
        done = store.get_mission(mission_id)["config"]["setup"] == setup  # not if the command was replaced meanwhile
        store.set_mission_config_values(mission_id, {"setup_done": done}, event_kind="setup-finished", event_data={})
        return done
    program = argv[0][:150]  # not the arguments: events are replicated and an argument may be a secret
    store.record_runtime_event(mission_id, "setup-failed", {"command": program, "outcome": outcome, "log_path": str(log_path)})
    bridge_publish.hold_mission(store, mission_id, HOLD_REASON, f"{program}: {outcome} · log: {log_path}")
    return False
