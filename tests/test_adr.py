"""The decision records in docs/adr: numbering, format, overview, agent files and the interface check.

Every check also runs on a damaged copy, which shows that it can fail. The interface check fails only
once record 0018 is accepted; until then new elements are reported as a skip. To write the baseline
from the current code while 0018 is Proposed:
``UPDATE_INTERFACE_BASELINE=1 python -m pytest tests/test_adr.py -k new_interface_elements``.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from tests import adr_records as adr

AGENT_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "CONTRIBUTING.md", "README.md",
               ".github/copilot-instructions.md", ".github/pull_request_template.md")


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """A repository root with the records, the agent files and empty stand-ins for linked files."""
    root = tmp_path / "repo"
    shutil.copytree(adr.ADR, root / "docs" / "adr")
    for name in AGENT_FILES:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(adr.ROOT / name, root / name)
    for path in adr.record_files(adr.ADR):
        for link in adr.LINK.findall(path.read_text(encoding="utf-8")):
            target = root / "docs" / "adr" / link.split("#")[0]
            if not link.startswith("http") and not target.exists():
                target.resolve().parent.mkdir(parents=True, exist_ok=True)
                target.resolve().touch()
    return root


def replace(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{path.name} does not contain {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def set_header(path: Path, field: str, value: str) -> None:
    """Replace a header line whatever its value is, so these tests still work after a status changed."""
    text, count = re.subn(rf"^{field}: .*$", f"{field}: {value}", path.read_text(encoding="utf-8"), count=1, flags=re.MULTILINE)
    assert count == 1, f"{path.name} has no {field} line"
    path.write_text(text, encoding="utf-8")


def first(folder: Path) -> Path:
    return adr.record_files(folder)[0]


def last(folder: Path) -> Path:
    return adr.record_files(folder)[-1]


def test_records_are_numbered_without_gap_or_repeat() -> None:
    assert adr.numbering_problems(adr.ADR) == []


def test_every_record_follows_the_format() -> None:
    assert adr.format_problems(adr.ADR) == []


def test_the_overview_lists_every_record_with_topic_and_status() -> None:
    assert adr.overview_problems(adr.ADR) == []


def test_agent_files_lead_to_the_records() -> None:
    assert adr.agent_file_problems(adr.ROOT) == []


def test_the_undamaged_copy_has_no_problems(copy: Path) -> None:
    folder = copy / "docs" / "adr"
    assert adr.numbering_problems(folder) + adr.format_problems(folder) + adr.overview_problems(folder) + adr.agent_file_problems(copy) == []


@pytest.mark.parametrize(("damage", "expected"), [
    (lambda folder: first(folder).unlink(), "number 0001 is missing"),
    (lambda folder: shutil.copyfile(first(folder), folder / "0001-again.md"), "number 0001 is used 2 times"),
    (lambda folder: shutil.copyfile(first(folder), folder / "0000-zero.md"), "numbers start at 0001"),
    (lambda folder: first(folder).rename(folder / "D1-other.md"), "D1-other.md: the name is not NNNN-short-name.md"),
    (lambda folder: [path.unlink() for path in adr.record_files(folder)], "there are no records"),
], ids=["gap", "repeat", "zero", "prefix", "empty"])
def test_the_numbering_check_can_fail(copy: Path, damage: Callable[[Path], object], expected: str) -> None:
    folder = copy / "docs" / "adr"
    damage(folder)
    assert expected in adr.numbering_problems(folder)


@pytest.mark.parametrize(("damage", "expected"), [
    (lambda path: replace(path, "# 0001. ", "# 0002. "), "heading has number 0002"),
    (lambda path: replace(path, "\n\nTopic:", "\nTopic:"), "header does not follow"),
    (lambda path: set_header(path, "Date", "31.12.2026"), "is not YYYY-MM-DD"),
    (lambda path: set_header(path, "Topic", "Misc"), "unknown topic 'Misc'"),
    (lambda path: set_header(path, "Status", "Agreed"), "unknown status 'Agreed'"),
    (lambda path: set_header(path, "Status", "Superseded by 9999"), "superseded by 9999"),
    (lambda path: set_header(path, "Status", "Superseded by 0001"), "superseded by 0001"),
    (lambda path: replace(path, "## Consequences", "## Results"), "sections are"),
    (lambda path: replace(path, "Not met yet:", "Gaps:"), "no 'Not met yet:' list"),
    (lambda path: replace(path, "](../../README.md)", "](../../MISSING.md)"), "MISSING.md does not exist"),
], ids=["number", "blank-line", "date", "topic", "status", "unknown-successor", "own-successor", "section", "gaps", "link"])
def test_the_format_check_can_fail(copy: Path, damage: Callable[[Path], None], expected: str) -> None:
    folder = copy / "docs" / "adr"
    damage(first(folder))
    assert any(expected in problem for problem in adr.format_problems(folder))


def test_the_format_check_wants_filled_sections_and_two_places(copy: Path) -> None:
    folder = copy / "docs" / "adr"
    path = first(folder)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.split("## Links\n")[0] + "## Links\n\n- [README](../../README.md)\n", encoding="utf-8")
    assert f"{path.name}: Links names fewer than two places in the project" in adr.format_problems(folder)
    path.write_text(text.split("## Links\n")[0] + "## Links\n", encoding="utf-8")
    assert f"{path.name}: section Links is empty" in adr.format_problems(folder)


@pytest.mark.parametrize("damage", [
    lambda folder: set_header(first(folder), "Status", "Superseded by 0002"),
    lambda folder: set_header(first(folder), "Topic", "Safety"),
    lambda folder: replace(first(folder), "# 0001. ", "# 0001. Not "),
    lambda folder: replace(folder / "README.md", "| [0001]", "| 0001"),
    lambda folder: replace(folder / "README.md", "| [0002]", "| [0001](0001-gone.md) | x | y | z |\n| [0002]"),
    lambda folder: replace(folder / "README.md", "## Check a change", "## Checks"),
], ids=["status", "topic", "title", "missing-row", "extra-row", "questions"])
def test_the_overview_check_can_fail(copy: Path, damage: Callable[[Path], None]) -> None:
    folder = copy / "docs" / "adr"
    damage(folder)
    assert adr.overview_problems(folder)


@pytest.mark.parametrize(("name", "old", "new"), [
    ("AGENTS.md", "## Decisions that bind every change", "## Notes"),
    ("AGENTS.md", "# AGENTS.md\n", "# AGENTS.md\n" + "filler\n" * 5000),
    ("AGENTS.md", "subagents included", "if convenient"),
    ("CLAUDE.md", "@AGENTS.md", "`@AGENTS.md`"),
    ("CLAUDE.md", "@docs/adr/0001-", "@docs/adr/0001x-"),
    ("GEMINI.md", "@./docs/adr/README.md", "docs/adr/README.md"),
    (".github/copilot-instructions.md", "docs/adr/README.md", "docs/README.md"),
    ("CONTRIBUTING.md", "docs/adr/README.md#check-a-change", "docs/adr/README.md"),
    (".github/pull_request_template.md", "docs/adr/README.md#check-a-change", "docs"),
    ("README.md", "docs/adr/README.md", "docs/README.md"),
], ids=["agents-section", "agents-too-late", "agents-subagents", "claude-code-span", "claude-dead-import", "gemini", "copilot", "contributing", "template", "readme"])
def test_the_agent_file_check_can_fail(copy: Path, name: str, old: str, new: str) -> None:
    path = copy / name
    if name == ".github/copilot-instructions.md":  # the file links the records twice
        path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    else:
        replace(path, old, new)
    problems = adr.agent_file_problems(copy)
    assert problems and all(problem.startswith(name) for problem in problems)


# The interface check (record 0018) -------------------------------------------------------------

def test_new_interface_elements_have_an_accepted_record(tmp_path: Path) -> None:
    elements = adr.interface_elements(tmp_path / "state")
    if os.environ.get("UPDATE_INTERFACE_BASELINE") == "1":
        adr.write_baseline(elements, adr.ADR)
    missing = adr.uncovered(elements, adr.ADR)
    message = f"{len(missing)} interface element(s) without an accepted record (docs/adr/README.md): " + ", ".join(missing)
    if missing and not adr.gate_is_active(adr.ADR):
        pytest.skip(f"record 0018 is not accepted yet; {message}")
    assert not missing, message


def test_the_baseline_matches_the_checksum_in_its_record() -> None:
    assert adr.baseline_problems(adr.ADR) == []


def test_the_inventory_finds_every_kind_of_element(tmp_path: Path) -> None:
    elements = adr.interface_elements(tmp_path / "state")
    assert {
        "command llm-bridge mission create", "option llm-bridge mission create --verifier", "option llm-usage --json",
        "setting bridge.theme", "setting ralph.providers", "setting bridge.retention.events_days", "template task.depends_on",
        "table missions", "column tasks.evidence_json", "event task-verified", "operation mission.pause",
        "message hello", "message hello worker_id", "route GET /api/v1/missions",
    } <= elements


def _set_gate(folder: Path, status: str) -> None:
    set_header(adr.gate_record(folder).path, "Status", status)


def test_a_new_element_is_reported_until_an_accepted_record_covers_it(copy: Path, tmp_path: Path) -> None:
    folder = copy / "docs" / "adr"
    new = "command llm-bridge invented"
    current = adr.interface_elements(tmp_path / "state")
    _set_gate(folder, "Proposed")
    adr.write_baseline(current, folder)
    assert not adr.gate_is_active(folder)
    _set_gate(folder, "Accepted")
    assert adr.gate_is_active(folder)
    assert adr.uncovered(current, folder) == []
    assert adr.uncovered(current | {new}, folder) == [new]

    number = int(last(folder).name[:4]) + 1
    record = folder / f"{number:04d}-invented.md"
    text = (folder / "_TEMPLATE.md").read_text(encoding="utf-8")
    text = text.replace("# NNNN.", f"# {number:04d}.").replace("Topic: Direction | Architecture | Safety | Project", "Topic: Project")
    text = text.replace("    - Covers: `command llm-bridge example`", f"- Covers: `{new}`")
    header = "Status: Proposed | Accepted | Rejected | Superseded by NNNN"
    for status, missing in (("Proposed", [new]), ("Rejected", [new]), ("Accepted", [])):
        record.write_text(text.replace(header, f"Status: {status}"), encoding="utf-8")
        assert adr.uncovered(current | {new}, folder) == missing, status


def test_the_baseline_is_fixed_after_acceptance(copy: Path) -> None:
    folder = copy / "docs" / "adr"
    _set_gate(folder, "Proposed")
    adr.write_baseline({"command a"}, folder)
    assert adr.baseline_problems(folder) == []
    _set_gate(folder, "Accepted")
    with pytest.raises(PermissionError, match="the baseline is fixed"):
        adr.write_baseline({"command a", "command b"}, folder)
    with (folder / adr.BASELINE).open("a", encoding="utf-8") as stream:
        stream.write("command b\n")
    assert adr.baseline_problems(folder)
