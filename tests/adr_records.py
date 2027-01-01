"""Checks of the architecture decision records in docs/adr, as functions that return problems.

Each function takes the folder or repository root it checks, so tests can run it on the real files and
on a damaged copy. ``interface_elements`` lists the interface elements the code defines (record 0018).
"""

from __future__ import annotations

import argparse
import ast
import datetime
import hashlib
import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ADR = ROOT / "docs" / "adr"
BASELINE = "interface-baseline.txt"
GATE = "interfaces-grow-by-record"
# The allowed-key sets that the inventory reads. A renamed set must fail, not shrink the inventory.
KEY_SETS = {
    "config": ("_TOP_LEVEL_KEYS", "_BRIDGE_KEYS", "_USAGE_KEYS", "_BUDGET_KEYS", "_COPILOT_KEYS", "_DEFAULTS_KEYS", "_PROVIDER_KEYS",
               "_RALPH_KEYS", "_SCHEDULER_KEYS", "_ROUTE_KEYS", "_CAPACITY_POLICY_KEYS", "_COST_POLICY_KEYS", "_VERIFIER_KEYS"),
    "bridge_templates": ("_TOP_KEYS", "_TASK_KEYS", "_VERIFIER_KEYS", "_ROTATION_KEYS", "_POLICY_KEYS"),
}

TOPICS = ("Direction", "Architecture", "Safety", "Project")
STATUS = re.compile(r"Proposed|Accepted|Rejected|Superseded by (\d{4})")
SECTIONS = ["Context", "Decision", "Consequences", "How it is checked", "Links"]
OTHER_FILES = {"README.md", "_TEMPLATE.md", "_SPEC_TEMPLATE.md", BASELINE}
FILE_NAME = re.compile(r"(\d{4})-[a-z0-9]+(?:-[a-z0-9]+)*\.md")
HEADER = re.compile(
    r"# (?P<number>\d{4})\. (?P<title>\S[^\n]*)\n\nDate: (?P<date>[^\n]*)\n\nTopic: (?P<topic>[^\n]*)\n\nStatus: (?P<status>[^\n]*)\n\n## Context\n"
)
LINK = re.compile(r"\]\(([^)\s]+)\)")
COVERS = re.compile(r"^- (Covers|Removes): `([^`]+)`$", re.MULTILINE)
CHECKSUM = re.compile(r"^Baseline SHA-256: ([0-9a-f]{64})$", re.MULTILINE)
HELP_OPTIONS = {"-h", "--help"}  # every command has them
# Codex reads 32 KiB of instruction files by default and drops the rest.
AGENTS_LIMIT = 32 * 1024


@dataclass(frozen=True)
class Record:
    path: Path
    number: str
    title: str
    date: str
    topic: str
    status: str
    text: str

    def section(self, name: str) -> str:
        return self.text.split(f"\n## {name}\n", 1)[1].split("\n## ", 1)[0]


def _parse(path: Path) -> Record | None:
    text = path.read_text(encoding="utf-8")
    found = HEADER.match(text)
    return Record(path=path, text=text, **found.groupdict()) if found else None


def record_files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.iterdir() if path.name not in OTHER_FILES)


def records(folder: Path) -> list[Record]:
    return [record for path in record_files(folder) if (record := _parse(path))]


def numbering_problems(folder: Path) -> list[str]:
    problems = []
    numbers = []
    for path in record_files(folder):
        found = FILE_NAME.fullmatch(path.name)
        if found:
            numbers.append(int(found.group(1)))
        else:
            problems.append(f"{path.name}: the name is not NNNN-short-name.md")
    problems += [f"number {number:04d} is used {numbers.count(number)} times" for number in sorted(set(numbers)) if numbers.count(number) > 1]
    problems += [f"number {number:04d} is missing" for number in sorted(set(range(1, max(numbers, default=0) + 1)) - set(numbers))]
    if not numbers:
        problems.append("there are no records")
    elif 0 in numbers:
        problems.append("numbers start at 0001")
    return problems


def format_problems(folder: Path) -> list[str]:
    problems = []
    known = {path.name[:4] for path in record_files(folder)}
    for path in record_files(folder):
        record = _parse(path)
        if record is None:
            problems.append(f"{path.name}: the header does not follow _TEMPLATE.md")
            continue
        if record.number != path.name[:4]:
            problems.append(f"{path.name}: the heading has number {record.number}")
        try:
            valid = datetime.date.fromisoformat(record.date).isoformat() == record.date
        except ValueError:
            valid = False
        if not valid:
            problems.append(f"{path.name}: date {record.date!r} is not YYYY-MM-DD")
        if record.topic not in TOPICS:
            problems.append(f"{path.name}: unknown topic {record.topic!r}")
        status = STATUS.fullmatch(record.status)
        if status is None:
            problems.append(f"{path.name}: unknown status {record.status!r}")
        elif status.group(1) and (status.group(1) not in known or status.group(1) == record.number):
            problems.append(f"{path.name}: superseded by {status.group(1)}, which is not another record")
        sections = re.findall(r"^## (.+)$", record.text, re.MULTILINE)
        if sections != SECTIONS:
            problems.append(f"{path.name}: sections are {sections}")
            continue
        problems += [f"{path.name}: section {name} is empty" for name in SECTIONS if not record.section(name).strip()]
        if not re.search(r"^Not met yet:\n\n- \S", record.section("Consequences"), re.MULTILINE):
            problems.append(f"{path.name}: Consequences has no 'Not met yet:' list")
        targets = {link.split("#")[0] for link in LINK.findall(record.section("Links")) if not link.startswith("http")}
        problems += [f"{path.name}: link {target} does not exist" for target in sorted(targets) if not (folder / target).exists()]
        if COVERS.search(record.text) and record.number <= gate_record(folder).number:
            problems.append(f"{path.name}: only a record after {gate_record(folder).number} may cover or remove interface elements")
        if len(targets) < 2:
            problems.append(f"{path.name}: Links names fewer than two places in the project")
    return problems


def overview_problems(folder: Path) -> list[str]:
    """The overview has one row per record, under its topic, with its title, date and status."""
    text = (folder / "README.md").read_text(encoding="utf-8")
    overview = text.split("\n## Overview\n", 1)[-1].split("\n## ", 1)[0]
    rows = []
    topic = ""
    for line in overview.splitlines():
        if line.startswith("### "):
            topic = line[4:]
        elif line.startswith("| ["):
            rows.append((topic, line))
    expected = [
        (record.topic, f"| [{record.number}]({record.path.name}) | {record.title} | {record.date} | {record.status} |")
        for record in records(folder)
    ]
    problems = [f"overview lacks under {topic}: {row}" for topic, row in expected if (topic, row) not in rows]
    problems += [f"overview has a wrong or repeated row under {topic}: {row}" for index, (topic, row) in enumerate(rows)
                 if (topic, row) not in expected or (topic, row) in rows[:index]]
    problems += [f"README.md has no section {name!r}" for name in ("Check a change", "Write a record") if f"\n## {name}\n" not in text]
    return problems


def _imports(path: Path) -> set[str]:
    """The files that ``@path`` lines import; code spans do not count."""
    text = re.sub(r"```.*?```|`[^`\n]*`", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
    return {name.removeprefix("./") for name in re.findall(r"^@(\S+)$", text, re.MULTILINE)}


def agent_file_problems(root: Path) -> list[str]:
    """Every instruction file leads to the records."""
    def read(name: str) -> str:
        path = root / name
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    problems = []
    top = read("AGENTS.md").encode()[:AGENTS_LIMIT].decode("utf-8", errors="ignore")
    section = top.split("\n## Decisions that bind every change\n", 1)[-1].split("\n## ", 1)
    if "\n## Decisions that bind every change\n" not in top or len(section) < 2:
        problems.append("AGENTS.md has no complete section about the records in its first 32 KiB")
    else:
        for phrase in ("docs/adr/README.md", "Read all records", "subagents included", "stop, name the record and ask",
                       "Proposed records are treated the same way until the maintainer decides", "Only the maintainer accepts, rejects or supersedes",
                       "needs an independent review with PASS or BLOCK before it is merged"):
            if phrase not in section[0]:
                problems.append(f"AGENTS.md: the section about the records lacks {phrase!r}")
    for name in ("CLAUDE.md", "GEMINI.md"):
        imported = _imports(root / name) if (root / name).is_file() else set()
        problems += [f"{name} does not import {target}" for target in ("AGENTS.md", "docs/adr/README.md") if target not in imported]
        if not any(FILE_NAME.fullmatch(Path(target).name) for target in imported):
            problems.append(f"{name} imports no record")
        problems += [f"{name} imports {target}, which does not exist" for target in sorted(imported) if not (root / target).is_file()]
    for name, target in (
        (".github/copilot-instructions.md", "docs/adr/README.md"),
        (".github/copilot-instructions.md", "AGENTS.md"),
        ("CONTRIBUTING.md", "docs/adr/README.md#check-a-change"),
        (".github/pull_request_template.md", "docs/adr/README.md#check-a-change"),
        ("README.md", "docs/adr/README.md"),
    ):
        if target not in read(name):
            problems.append(f"{name} does not link {target}")
    return problems


# Interface elements (record 0018) ----------------------------------------------------------------

def _parser_elements(parser: argparse.ArgumentParser, name: str) -> set[str]:
    found = {f"command {name}"}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child_name, child in action.choices.items():
                found |= _parser_elements(child, f"{name} {child_name}")
        else:
            found |= {f"option {name} {option}" for option in action.option_strings if option not in HELP_OPTIONS}
            if not action.option_strings:
                found.add(f"argument {name} {action.dest}")
    return found


def _tool_flags(tool: str, module: str) -> set[str]:
    """The options that a tool's hand-written ``parse_args`` accepts."""
    tree = ast.parse((ROOT / "llm_tools" / f"{module}.py").read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "parse_args")
    return {
        f"option {tool} {node.value}"
        for node in ast.walk(function)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"--?[A-Za-z][A-Za-z0-9-]*", node.value) and node.value not in HELP_OPTIONS
    }


def key_set_problems(modules: dict[str, Any]) -> list[str]:
    """Key sets of ``KEY_SETS`` that ``modules`` (name to module or namespace) does not define."""
    return [
        f"{module}.{name} is missing or not a set: the interface inventory reads it"
        for module, names in KEY_SETS.items() for name in names
        if not isinstance(getattr(modules[module], name, None), (set, frozenset))
    ]


def interface_elements(work: Path) -> set[str]:
    """Every interface element the code defines now. ``work`` is a private directory for a new database."""
    from llm_tools import bridge, bridge_commands, bridge_protocol, bridge_retention, bridge_templates, config
    from llm_tools.bridge_store import BridgeStore
    from llm_tools.bridge_vocab import EventKind

    found = _parser_elements(bridge._build_parser(), "llm-bridge")
    for tool, module in (("llm-usage", "usage"), ("llm-scheduler", "scheduler"), ("ralph-robin", "ralph_robin"), ("llm-sleep-soak", "sleep_soak")):
        found |= {f"command {tool}"} | _tool_flags(tool, module)
    modules = {"config": config, "bridge_templates": bridge_templates}
    problems = key_set_problems(modules)
    assert not problems, "\n".join(problems)
    for prefix, module in (("setting", config), ("template", bridge_templates)):
        for name, value in vars(module).items():  # every such set, so a new one adds uncovered elements
            if re.fullmatch(r"_[A-Z_]+_KEYS", name) and isinstance(value, (set, frozenset)):
                found |= {f"{prefix} {name[1:-5].lower()}.{key}" for key in value}
    found |= {f"setting bridge.retention.{key}" for key in bridge_retention.RETENTION_KEYS}
    found |= {f"event {kind.value}" for kind in EventKind}
    for operation, spec in bridge_commands.OPERATIONS.items():
        found |= {f"operation {operation}"} | {f"operation {operation} {name}" for name in spec.params}
    for message, (required, optional) in bridge_protocol.MESSAGE_FIELDS.items():
        found |= {f"message {message}"} | {f"message {message} {name}" for name in required | optional}
    paths = json.loads((ROOT / "docs" / "distributed" / "openapi.json").read_text(encoding="utf-8"))["paths"]
    found |= {f"route {method.upper()} {path}" for path, methods in paths.items() for method in methods}
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = BridgeStore(work / "bridge.sqlite3")
    try:
        store.db.execute(BridgeStore._TOMBSTONE_TABLE)  # made by the first deletion, not by the schema
        for (table,) in store.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            found.add(f"table {table}")
            found |= {f"column {table}.{row[1]}" for row in store.db.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        store.db.close()
    return found


def baseline_elements(folder: Path) -> set[str]:
    return set((folder / BASELINE).read_text(encoding="utf-8").splitlines())


def _named(folder: Path, word: str) -> set[str]:
    """What accepted records after the gate record name on ``- Covers:`` or ``- Removes:`` lines."""
    first = gate_record(folder).number
    return {
        element
        for record in records(folder) if record.status == "Accepted" and record.number > first
        for kind, element in COVERS.findall(record.section("Decision")) if kind == word
    }


def uncovered(elements: Iterable[str], folder: Path) -> list[str]:
    """Elements that neither the baseline nor an accepted record names."""
    return sorted(set(elements) - baseline_elements(folder) - _named(folder, "Covers"))


def disappeared(elements: Iterable[str], folder: Path) -> list[str]:
    """Elements of the baseline or of an accepted record that the code lacks and no accepted record removes."""
    return sorted((baseline_elements(folder) | _named(folder, "Covers")) - set(elements) - _named(folder, "Removes"))


def gate_record(folder: Path) -> Record:
    return next(record for record in records(folder) if GATE in record.path.name)


def baseline_checksum(folder: Path) -> str:
    return hashlib.sha256((folder / BASELINE).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def baseline_problems(folder: Path) -> list[str]:
    recorded = CHECKSUM.search(gate_record(folder).text)
    if recorded is None or recorded.group(1) != baseline_checksum(folder):
        return [f"{BASELINE} does not match the checksum in {gate_record(folder).path.name}"]
    return []


def baseline_is_published(root: Path) -> bool:
    """Whether ``origin/main`` has the baseline. An unknown ``origin/main`` counts as published."""
    def git(*args: str) -> bool:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False).returncode == 0

    return not git("rev-parse", "--verify", "--quiet", "origin/main") or git("cat-file", "-e", f"origin/main:docs/adr/{BASELINE}")


def write_baseline(elements: Iterable[str], folder: Path, *, published: bool) -> None:
    """Write the baseline and its checksum. Only possible until the baseline is on ``main``."""
    if published:
        raise PermissionError("the baseline is on main and fixed; a new element needs an accepted record")
    (folder / BASELINE).write_text("".join(f"{element}\n" for element in sorted(set(elements))), encoding="utf-8", newline="\n")
    record = gate_record(folder)
    text = CHECKSUM.sub(f"Baseline SHA-256: {baseline_checksum(folder)}", record.text)
    record.path.write_text(text, encoding="utf-8", newline="\n")
