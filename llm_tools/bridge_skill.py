"""``llm-bridge skill``: print the packaged agent skill, or install it where the operator asks."""

from __future__ import annotations

import argparse
import os
import sys
from importlib import resources
from pathlib import Path

SKILL_NAME = "llm-bridge"
AGENTS = ("claude", "codex")


class SkillExists(ValueError):
    """The destination holds different text and ``--force`` was not given."""


def skill_text() -> str:
    return resources.files("llm_tools").joinpath("skill", "SKILL.md").read_text(encoding="utf-8")


def skills_folder(target: str) -> Path:
    """The skills folder of ``claude`` or ``codex`` for this user, or ``target`` itself as a folder."""
    if target == "claude":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser() / "skills"
    if target == "codex":
        return Path.home() / ".agents" / "skills"
    if not target.strip():
        raise ValueError("--install needs claude, codex or a folder")
    return Path(target).expanduser()


def install(target: str, *, force: bool = False) -> tuple[Path, bool]:
    """Write ``<skills folder>/llm-bridge/SKILL.md``; returns the path and whether it was written."""
    path = skills_folder(target) / SKILL_NAME / "SKILL.md"
    data = skill_text().encode("utf-8")
    try:
        if path.is_file():
            if path.read_bytes() == data:
                return path, False
            if not force:
                raise SkillExists(f"{path} differs from the packaged skill and was kept; pass --force to replace it")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError as exc:
        raise OSError(f"cannot write {path}: {exc.strerror or type(exc).__name__}") from exc
    return path, True


def run_skill(args: argparse.Namespace) -> int:
    if args.install is None:
        sys.stdout.write(skill_text())
        return 0
    try:
        path, written = install(args.install, force=args.force)
    except OSError as exc:
        print(f"llm-bridge: {exc}", file=sys.stderr)
        return 1
    print(f"{'Installed' if written else 'Already installed'}: {path}")
    return 0
