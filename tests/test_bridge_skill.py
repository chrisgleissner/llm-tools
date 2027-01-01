"""The packaged agent skill: its commands match the real grammar, and installing it is explicit."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from llm_tools import bridge, bridge_skill
from llm_tools.bridge import main
from tests.conftest import scaled

ROOT = Path(__file__).resolve().parent.parent


def _commands() -> list[list[str]]:
    """Every llm-bridge command line in the skill, in fenced blocks and inline code."""
    found: list[list[str]] = []
    fenced = False
    for line in bridge_skill.skill_text().splitlines():
        if line.startswith("```"):
            fenced = not fenced
            continue
        for piece in [line] if fenced else re.findall(r"`([^`]+)`", line):
            words = shlex.split(piece, comments=True)
            if words[1:3] == ["mcp", "add"]:
                words = words[words.index("--") + 1:]  # claude/codex mcp add ... -- llm-bridge mcp
            if words[:1] == ["llm-bridge"] and len(words) > 1:
                found.append(words[1:])
    return found


def test_the_skill_is_short_and_has_its_frontmatter() -> None:
    lines = bridge_skill.skill_text().splitlines()
    assert len(lines) < 120
    assert lines[0] == "---" and lines[1] == "name: llm-bridge" and lines[2].startswith("description: ")


def test_every_command_in_the_skill_parses() -> None:
    commands = _commands()
    used = {" ".join(words[:2]) if words[0] in {"task", "mission", "proposal"} else words[0] for words in commands}
    assert {"mission create", "start", "wait", "status", "events", "task output", "task diff", "task approve", "task reject", "mcp"} <= used
    assert ["mcp"] in commands and ["mcp", "--allow-control"] in commands
    for words in commands:
        try:
            bridge._build_parser().parse_args(words)
        except SystemExit:
            pytest.fail(f"llm-bridge {' '.join(words)} does not parse")


def test_print_writes_nothing(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    assert main(["skill"]) == 0
    assert capsys.readouterr().out == bridge_skill.skill_text()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(("target", "folder"), [("claude", ".claude/skills"), ("codex", ".agents/skills")])
def test_install_for_an_agent(tmp_path, monkeypatch, capsys, target: str, folder: str) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    path = tmp_path / folder / "llm-bridge" / "SKILL.md"
    assert main(["skill", "--install", target]) == 0
    assert path.read_text(encoding="utf-8") == bridge_skill.skill_text()
    assert str(path) in capsys.readouterr().out
    assert main(["skill", "--install", target]) == 0  # unchanged: nothing to do


def test_claude_config_dir_is_honoured(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert main(["skill", "--install", "claude"]) == 0
    assert (tmp_path / "cfg" / "skills" / "llm-bridge" / "SKILL.md").is_file()


def test_a_file_that_differs_is_kept_without_force(tmp_path, capsys) -> None:
    path = tmp_path / "llm-bridge" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("mine\n", encoding="utf-8")
    assert main(["skill", "--install", str(tmp_path)]) == 2
    assert path.read_text(encoding="utf-8") == "mine\n" and "--force" in capsys.readouterr().err
    assert main(["skill", "--install", str(tmp_path), "--force"]) == 0
    assert path.read_text(encoding="utf-8") == bridge_skill.skill_text()


def test_a_folder_that_cannot_be_written_is_reported(tmp_path, capsys) -> None:
    (tmp_path / "file").write_text("x", encoding="utf-8")
    assert main(["skill", "--install", str(tmp_path / "file")]) == 1
    assert "cannot write" in capsys.readouterr().err


def test_the_built_wheel_contains_the_skill(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(ROOT / name, source / name)
    shutil.copytree(ROOT / "llm_tools", source / "llm_tools", ignore=shutil.ignore_patterns("__pycache__"))
    out = tmp_path / "dist"
    try:
        import setuptools  # noqa: F401

        argv = [sys.executable, "-c", f"from setuptools import build_meta; build_meta.build_wheel({str(out)!r})"]
    except ImportError:
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("neither setuptools nor uv is available to build a wheel")
        argv = [uv, "build", "--wheel", "--offline", "--out-dir", str(out)]
    built = subprocess.run(argv, cwd=source, capture_output=True, text=True, timeout=scaled(120))
    if built.returncode and "setuptools" in built.stderr and "--offline" in argv:
        pytest.skip("uv has no cached setuptools to build a wheel offline")
    assert built.returncode == 0, built.stderr[-2000:]
    [wheel] = out.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert archive.read("llm_tools/skill/SKILL.md").decode("utf-8") == bridge_skill.skill_text()
