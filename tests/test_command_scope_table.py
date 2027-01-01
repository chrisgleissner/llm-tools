"""Keep the coordinator's fail-closed command scopes aligned with Python."""

from pathlib import Path
import re

import pytest

from llm_tools.bridge_commands import OPERATIONS, OperationSpec


def scope_table() -> dict[str, str]:
    source = (
        Path(__file__).resolve().parents[1] / "coordinator/src/command_scopes.rs"
    ).read_text()
    table = re.search(r"pub const TABLE:.*?=\s*&\[(.*?)\];", source, re.S)
    assert table is not None, "Rust command scope table is missing"
    entries = re.findall(r'\(\s*"([^"]+)"\s*,\s*(READ|OPERATE|ADMIN)\s*\)', table[1])
    assert entries, "Rust command scope table is empty or could not be parsed"
    assert len(entries) == len(dict(entries)), "Duplicate operation in scope table"
    return dict(entries)


def test_scope_table_matches_registered_operations() -> None:
    assert set(scope_table()) == set(OPERATIONS)


@pytest.mark.parametrize("operation,spec", OPERATIONS.items())
def test_scope_matches_operation_mutability(operation: str, spec: OperationSpec) -> None:
    allowed = {"OPERATE", "ADMIN"} if spec.mutating else {"READ", "ADMIN"}
    assert scope_table()[operation] in allowed


def test_admin_scopes_match_resource_routes() -> None:
    assert {name for name, scope in scope_table().items() if scope == "ADMIN"} == {
        "worker.audit",
        "worker.restore",
        "mission.suspend_until_credits",
    }
