"""Find the managed-provider marker on this process's ancestors.

Some providers do not pass their environment on (Codex starts MCP servers with a filtered one), so
the marker Bridge set on the provider is also looked for in the environment of parent processes.
This reads ``/proc`` and works on Linux only. It does not see a process that was reparented (its
parent exited) or an ancestor whose environment cannot be read. Like the rest of the managed guard it
is advisory: the provider runs as the same user. Standard library only.
"""

from __future__ import annotations

import os
from pathlib import Path

MARKER = "LLM_BRIDGE_MANAGED"
MISSION = "LLM_BRIDGE_MISSION_ID"
_DEPTH = 64


def _words(path: Path) -> list[str]:
    try:
        return path.read_bytes().decode("utf-8", "replace").split("\0")
    except OSError:
        return []


def _is_bridge_console(argv: list[str]) -> bool:
    """The console is the operator, whatever process started it."""
    return any(
        word == "console" and any(before.endswith(("llm-bridge", "llm_tools.bridge")) for before in argv[:index])
        for index, word in enumerate(argv)
    )


def ancestor_marker(pid: int | None = None, proc: Path = Path("/proc")) -> dict[str, str] | None:
    """The marker variables of the nearest ancestor (``pid`` included) that has them, else ``None``."""
    current = os.getppid() if pid is None else pid
    for _ in range(_DEPTH):
        if current <= 1:
            break
        folder = proc / str(current)
        if _is_bridge_console(_words(folder / "cmdline")):
            break
        environment = dict(word.split("=", 1) for word in _words(folder / "environ") if "=" in word)
        if environment.get(MARKER) == "1":
            return {name: environment[name] for name in (MARKER, MISSION) if name in environment}
        try:
            current = int((folder / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return None
