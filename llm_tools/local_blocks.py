"""Read the blocks that keep a provider or route out of the rotation until a time.

``routes`` writes them. This module is separate, and uses the standard library only, so that ``llm-bridge status``
can show the blocks without loading the provider readers.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def _now() -> int:
    try:
        return int(float(os.environ["LLM_USAGE_NOW_EPOCH"]))
    except (KeyError, ValueError):
        return int(time.time())


def local_block_dir(env: dict[str, str] | None = None) -> Path:
    """Directory that stores per-route local block files.

    Override via ``LLM_TOOLS_LOCAL_BLOCK_DIR`` (mainly for tests). The
    default is :func:`llm_tools.common.cache_root` / "routes" / "blocks".
    """
    env = env or os.environ
    override = env.get("LLM_TOOLS_LOCAL_BLOCK_DIR")
    if override:
        return Path(override)
    return Path(env.get("XDG_CACHE_HOME") or Path(env.get("HOME") or Path.home()) / ".cache") / "llm-tools" / "routes" / "blocks"


def block_path(route_id: str, env: dict[str, str] | None = None) -> Path:
    safe = "".join(c for c in route_id if c.isalnum() or c in ("-", "_", ".")) or "route"
    return local_block_dir(env) / f"{safe}.json"


def read_local_block(route_id: str, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Return the current block for ``route_id`` or ``None``.

    A block is ``{"route_id", "reason", "blocked_until", "last_message",
    "last_seen", "backoff_seconds"}``. A corrupt / missing / non-dict
    file is treated as "no block" and silently dropped, so a one-off
    bad write does not break the orchestrator.
    """
    path = block_path(route_id, env)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    blocked_until = raw.get("blocked_until")
    if isinstance(blocked_until, (int, float)) and int(blocked_until) <= _now():
        return None
    return raw


def provider_blocks(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of a mission's rotation that Bridge does not launch now, with the reason and the end of the block."""
    found = []
    for name in [item.strip() for item in str(config.get("routes") or config.get("providers") or "").split(",") if item.strip()]:
        block = read_local_block(name)
        if block is not None:
            found.append({"name": name, "reason": str(block.get("reason") or "blocked"), "until_epoch": block.get("blocked_until"),
                          "notice": str(block.get("last_message") or "")[:160] if block.get("reason") == "rate-limited" else ""})
    return found
