"""The failed verifier result of a task that awaits review: where it is read and how it is worded.

A task dictionary of the store carries ``verifier_failure`` only while the task is in review and its
newest run was followed by a failed verifier. The CLI, the console and the worker link word it here.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3

OUTPUT_TAIL_BYTES = 256 * 1024
_WORDS = {"timeout": "timed out", "interrupted": "interrupted", "output-too-large": "too much output", "verifier-modified": "its files changed, so it was not run"}


def latest_failure(db: sqlite3.Connection, task_id: int) -> dict[str, Any] | None:
    """The result of the failed verifier of the task's newest run, or ``None``. A later run or rejection ends it."""
    row = db.execute(
        "SELECT kind,data_json FROM events WHERE task_id=? "
        "AND kind IN ('verification-failed','operation-prepared','task-rejected') ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if row is None or row[0] != "verification-failed":
        return None
    try:
        data = json.loads(row[1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def attach(db: sqlite3.Connection, tasks: list[dict[str, Any]]) -> None:
    """Add ``verifier_failure`` (reason and exit code, no path) to each task in review whose verifier failed."""
    for task in tasks:
        if task.get("status") == "VERIFYING":
            data = latest_failure(db, int(task["id"]))
            if data is not None:
                task["verifier_failure"] = {"reason": str(data.get("reason") or "")[:300], "exit_code": data.get("exit_code")}


def _detail(failure: dict[str, Any]) -> str:
    reason, code = str(failure.get("reason") or ""), failure.get("exit_code")
    if reason in _WORDS:
        return _WORDS[reason]
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        return f"exit {code}"
    return " ".join(reason.split())[:80] or "no result"


def words(task: dict[str, Any], *, past: bool = False) -> str:
    """``verifier failed (exit 1)``, or an empty string when the task has no failed verifier."""
    failure = task.get("verifier_failure")
    return f"{'the verifier had failed' if past else 'verifier failed'} ({_detail(failure)})" if isinstance(failure, dict) else ""


def output_command(task: dict[str, Any], mission_id: str = "", *, console: bool = False) -> str:
    """The command that prints the verifier's output; empty when the verifier was not run."""
    failure = task.get("verifier_failure")
    if not isinstance(failure, dict) or failure.get("reason") == "verifier-modified":
        return ""
    number = task.get("ordinal", task.get("id"))
    return f"/task output --task {number} --verifier" if console else f"llm-bridge task output --mission {mission_id[:8]} --task {number} --verifier"


def sentence(task: dict[str, Any], mission_id: str = "", *, console: bool = False, past: bool = False) -> str:
    """The failure with the command that reads the output, or an empty string."""
    text, command = words(task, past=past), output_command(task, mission_id, console=console)
    return f"{text} · its output: {command}" if text and command else text


def output(db: sqlite3.Connection, task: dict[str, Any]) -> dict[str, Any]:
    """The retained output of the task's newest verifier run, in the shape of ``bridge_review.task_output``."""
    number = task["ordinal"]
    facts: dict[str, Any] = {"schema_version": 1, "task": number, "provider": "verifier"}

    def missing(reason: str, message: str) -> dict[str, Any]:
        return {**facts, "available": False, "reason": reason, "message": message}

    data = latest_failure(db, int(task["id"]))
    if data is None:  # the newest verifier run passed (recorded as evidence), or its failed run was sent back
        passed = [item for item in task.get("evidence") or [] if isinstance(item, dict) and item.get("source") == "verifier" and item.get("logs_path")]
        row = None if passed else db.execute("SELECT data_json FROM events WHERE task_id=? AND kind='verification-failed' ORDER BY id DESC LIMIT 1", (int(task["id"]),)).fetchone()
        data = {"logs_path": passed[-1]["logs_path"], "exit_code": 0} if passed else json.loads(row[0]) if row is not None else {}
    path = str(data.get("logs_path") or "")
    if not path:
        return missing("not-run", f"no verifier has run for task {number}, so there is no verifier output")
    try:
        with Path(path).open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - OUTPUT_TAIL_BYTES))
            text = stream.read(OUTPUT_TAIL_BYTES).decode("utf-8", "replace")
    except OSError:
        return missing("missing", f"the verifier output of task {number} is no longer on disk: {path}")
    return {**facts, "available": True, "reason": None, "message": "", "path": path, "exit_code": data.get("exit_code"),
            "size_bytes": size, "truncated": size > OUTPUT_TAIL_BYTES, "text": text}
