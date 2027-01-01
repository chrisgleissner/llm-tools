"""``llm-bridge mcp``: an MCP server on stdio whose tools come from the operation registry."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from llm_tools import bridge, bridge_commands, bridge_mcp, bridge_missions
from llm_tools.bridge_store import BridgeStore
from tests.conftest import scaled

EXCLUDED = {"mission.delete", "mission.suspend_until_credits", "worker.restore"}


@pytest.fixture()
def state(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "state"
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(directory))
    monkeypatch.setenv("LLM_TOOLS_CONFIG", str(tmp_path / "no-config.toml"))
    monkeypatch.setattr(bridge_missions, "station_live", lambda _mission_id: False)
    return directory


def _mission(state: Path, name: str = "m", prompt: str = "do it") -> str:
    with BridgeStore(state / "bridge.sqlite3") as store:
        return str(store.create_mission(name, "objective", cwd=state.parent, initial_prompt=prompt, config={"providers": "codex"})["id"])


def _request(method: str, params: Any = None, ident: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    return message


APPROVAL = {"task.verify", "task.reject", "proposal.accept", "proposal.reject", "proposal.decide"}


def _serve(*messages: Any, control: bool = False, approval: bool = False) -> list[dict[str, Any]]:
    raw = b"".join(message if isinstance(message, bytes) else json.dumps(message).encode() + b"\n" for message in messages)
    out = io.BytesIO()
    assert bridge_mcp.serve(io.BytesIO(raw), out, allow_control=control, **({"allow_approval": True} if approval else {})) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _call(name: str, arguments: dict[str, Any] | None = None, *, control: bool = False, approval: bool = False) -> dict[str, Any]:
    [reply] = _serve(_request("tools/call", {"name": name, "arguments": arguments or {}}), control=control, approval=approval)
    return reply


def _value(reply: dict[str, Any]) -> Any:
    result = reply["result"]
    assert result["isError"] is False, result
    note, payload = result["content"]
    assert "untrusted" in note["text"]
    return json.loads(payload["text"])


@pytest.mark.parametrize(("asked", "answered"), [
    ("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"),
    ("2026-07-28", "2025-11-25"), ("1.0", "2025-11-25"),
])
def test_initialize_negotiates_the_protocol_version(asked: str, answered: str) -> None:
    [reply] = _serve(_request("initialize", {"protocolVersion": asked, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}))
    assert reply["result"]["protocolVersion"] == answered
    assert reply["result"]["capabilities"] == {"tools": {}}
    assert reply["result"]["serverInfo"]["name"] == "llm-bridge"


def test_ping_is_answered_and_notifications_are_not() -> None:
    replies = _serve({"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "method": "notifications/unknown"},
                     _request("ping", ident="p"), {"jsonrpc": "2.0", "id": 9, "result": {}})
    assert replies == [{"jsonrpc": "2.0", "id": "p", "result": {}}]


@pytest.mark.parametrize(("line", "code"), [
    (b"not json\n", -32700), (b"\xff\xfe\n", -32700), (b"[" * 100_000 + b"\n", -32700),
    (b"[]\n", -32600), (b"3\n", -32600), (b'{"jsonrpc":"1.0","id":1,"method":"ping"}\n', -32600),
    (b'{"jsonrpc":"2.0","id":{},"method":"ping"}\n', -32600), (b'{"jsonrpc":"2.0","id":1,"method":7}\n', -32600),
    (b'{"jsonrpc":"2.0","id":1,"method":"server/discover"}\n', -32601),
    (b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[]}\n', -32602),
    (b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"nope"}}\n', -32602),
    (b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"mission_list","arguments":1}}\n', -32602),
    (b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n', -32602),
])
def test_bad_input_is_answered_and_the_server_keeps_going(state, line: bytes, code: int) -> None:
    first, second = _serve(line, _request("ping", ident=2))
    assert first["error"]["code"] == code
    assert second == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_an_over_long_line_is_dropped(monkeypatch) -> None:
    monkeypatch.setattr(bridge_mcp, "MAX_LINE_BYTES", 100)
    first, second = _serve(b"x" * 1000 + b"\n", _request("ping", ident=2))
    assert first["error"]["code"] == -32700 and second["id"] == 2


def test_an_internal_failure_does_not_end_the_server(monkeypatch) -> None:
    monkeypatch.setattr(bridge_commands, "execute", lambda request: 1 / 0)
    first, second = _serve(_request("tools/call", {"name": "mission_list"}), _request("ping", ident=2))
    assert first["error"]["code"] == -32603 and second["id"] == 2


def _listed(control: bool) -> dict[str, dict[str, Any]]:
    [reply] = _serve(_request("tools/list"), control=control)
    return {tool["name"]: tool for tool in reply["result"]["tools"]}


@pytest.mark.parametrize("control", [False, True])
def test_tools_are_generated_from_the_operation_registry(control: bool) -> None:
    tools = _listed(control)
    expected = {name.replace(".", "_"): spec for name, spec in bridge_commands.OPERATIONS.items()
                if name not in EXCLUDED | APPROVAL and (control or not spec.mutating)}
    assert set(tools) == set(expected) | {"wait"}
    for name, spec in expected.items():
        tool = tools[name]
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name)
        assert tool["description"].startswith(spec.summary)
        assert tool["annotations"]["readOnlyHint"] is (not spec.mutating)
        properties = tool["inputSchema"]["properties"]
        assert set(properties) <= set(spec.params) | {"mission_id"}
        assert ("mission_id" in properties) is spec.needs_mission
        assert tool["inputSchema"]["additionalProperties"] is False


def test_withheld_parameters_are_neither_listed_nor_accepted(state) -> None:
    tools = _listed(True)
    assert not {"trust_folder", "isolate", "include_config", "unsupported_options"} & set(tools["mission_create"]["inputSchema"]["properties"])
    assert "full" not in tools["mission_status"]["inputSchema"]["properties"]
    mission = _mission(state)
    reply = _call("mission_status", {"mission_id": mission, "full": True})
    assert reply["result"]["isError"] is True


@pytest.mark.parametrize("operation", sorted(name for name, spec in bridge_commands.OPERATIONS.items() if spec.mutating and name not in EXCLUDED | APPROVAL))
def test_a_mutating_tool_is_refused_without_allow_control(state, monkeypatch, operation: str) -> None:
    monkeypatch.setattr(bridge_commands, "dispatch", lambda request: pytest.fail("a refused tool ran"))
    result = _call(operation.replace(".", "_"), {})["result"]
    assert result["isError"] is True and "--allow-control" in result["content"][0]["text"]


@pytest.mark.parametrize("operation", sorted(EXCLUDED))
def test_excluded_operations_are_unknown_even_with_control(operation: str) -> None:
    assert _call(operation.replace(".", "_"), control=True)["error"]["code"] == -32602


def test_read_tools_return_data_and_task_numbers(state) -> None:
    mission = _mission(state)
    assert _value(_call("mission_list"))["missions"][0]["id"] == mission
    [task] = _value(_call("task_list", {"mission_id": mission[:8]}))["tasks"]
    assert task["number"] == 1
    assert "needs_you" in _value(_call("mission_status", {"mission_id": mission}))
    assert "frozen_tool_config" not in json.dumps(_call("mission_list"))


def test_domain_errors_are_tool_errors_with_a_code(state) -> None:
    _mission(state)
    result = _call("task_list", {"mission_id": "ffffffff"})["result"]
    assert result["isError"] is True and "not-found" in result["content"][0]["text"]
    assert _call("task_list", {"mission_id": 3})["result"]["isError"] is True


def test_control_tools_change_state(state) -> None:
    mission = _mission(state)
    _value(_call("task_add", {"mission_id": mission, "prompt": "another"}, control=True))
    assert len(_value(_call("task_list", {"mission_id": mission}))["tasks"]) == 2


def test_results_are_size_bounded(state) -> None:
    mission = _mission(state, prompt="x" * 900_000)
    reply = _call("task_show", {"mission_id": mission, "task_number": 1})
    assert len(json.dumps(reply)) < 2 * bridge_mcp.MAX_RESULT_BYTES
    assert "truncated" in reply["result"]["content"][1]["text"]


def test_wait_tool_reports_the_condition_and_bounds_the_timeout(state, monkeypatch) -> None:
    mission = _mission(state)
    value = _value(_call("wait", {"mission_ids": [mission], "for": ["created"]}))
    assert value["met"] is True and value["missions"][0]["matched"] == "created"
    value = _value(_call("wait", {"mission_ids": [mission], "timeout_seconds": 0}))
    assert value["timed_out"] is True
    seen: dict[str, Any] = {}
    real = bridge_mcp.wait_for_missions
    monkeypatch.setattr(bridge_mcp, "wait_for_missions", lambda ids, conditions, **kwargs: seen.update(kwargs) or real(ids, conditions, **{**kwargs, "timeout": 0}))
    _call("wait", {"mission_ids": [mission], "timeout_seconds": 10**9})
    assert seen["timeout"] == bridge_mcp.WAIT_MAX_SECONDS
    _call("wait", {"mission_ids": [mission]})
    assert seen["timeout"] == bridge_mcp.WAIT_DEFAULT_SECONDS
    for bad in ({}, {"mission_ids": []}, {"mission_ids": [mission], "timeout_seconds": "1"}, {"mission_ids": [mission], "for": ["idle"]},
                {"mission_ids": [mission], "nope": 1}):
        assert _call("wait", bad)["result"]["isError"] is True, bad


def test_a_managed_provider_session_cannot_start_the_server(state, monkeypatch) -> None:
    monkeypatch.setenv(bridge.MANAGED_ENV, "1")
    assert bridge.main(["mcp", "--allow-control"]) == 2


def test_console_refuses_mcp(state) -> None:
    assert str(bridge.dispatch_console_command(_mission(state), "/mcp")).startswith("error:")


class _Client:
    def __init__(self, *argv: str) -> None:
        self.process = subprocess.Popen([sys.executable, "-m", "llm_tools.bridge", "mcp", *argv],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def send(self, message: Any) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def receive(self) -> dict[str, Any]:
        import select

        assert self.process.stdout is not None
        ready, _, _ = select.select([self.process.stdout], [], [], scaled(30))
        assert ready, "no reply"
        return json.loads(self.process.stdout.readline())


@pytest.fixture()
def client(state):
    started = _Client("--allow-control")
    try:
        yield started
    finally:
        if started.process.poll() is None:
            started.process.kill()
            started.process.wait()


def test_end_to_end_over_pipes(state, client) -> None:
    client.send(_request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}))
    assert client.receive()["result"]["protocolVersion"] == "2025-11-25"
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    client.send(_request("tools/list", ident=2))
    assert any(tool["name"] == "mission_create" for tool in client.receive()["result"]["tools"])
    client.send(_request("tools/call", {"name": "mission_create", "arguments": {"prompt": "p", "cwd": str(state.parent), "providers": "codex"}}, ident=3))
    created = client.receive()["result"]
    assert created["isError"] is False, created
    mission = json.loads(created["content"][1]["text"])["mission"]["id"]

    # A wait does not block the server; cancelling it suppresses its reply.
    client.send(_request("tools/call", {"name": "wait", "arguments": {"mission_ids": [mission], "timeout_seconds": 600}}, ident=4))
    client.send(_request("tools/call", {"name": "wait", "arguments": {"mission_ids": [mission], "for": ["cancelled"], "timeout_seconds": 600}}, ident=5))
    client.send(_request("ping", ident=6))
    assert client.receive()["id"] == 6
    client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}})
    client.send(_request("tools/call", {"name": "mission_cancel", "arguments": {"mission_id": mission}}, ident=7))
    replies = {reply["id"]: reply for reply in (client.receive(), client.receive())}
    assert set(replies) == {5, 7}
    assert json.loads(replies[5]["result"]["content"][1]["text"])["met"] is True

    # EOF ends the server, also while a wait is running.
    client.send(_request("tools/call", {"name": "wait", "arguments": {"mission_ids": [mission], "for": ["running"], "timeout_seconds": 600}}, ident=8))
    assert client.process.stdin is not None
    client.process.stdin.close()
    assert client.process.wait(timeout=scaled(30)) == 0
    assert client.process.stdout is not None
    for line in client.process.stdout.read().splitlines():
        assert json.loads(line)["jsonrpc"] == "2.0"


def test_stray_prints_go_to_stderr(state) -> None:
    code = (
        "import sys, os, subprocess\n"
        "from llm_tools import bridge_commands, bridge_mcp\n"
        "def noisy(request):\n"
        "    print('python noise'); os.write(1, b'fd noise\\n'); subprocess.run(['echo', 'child noise'])\n"
        "    return bridge_commands.CommandResult('r', request.operation, 'ok', result={})\n"
        "bridge_commands.execute = noisy\n"
        "sys.exit(bridge_mcp.run_stdio(allow_control=False))\n"
    )
    done = subprocess.run([sys.executable, "-c", code], input=json.dumps(_request("tools/call", {"name": "mission_list"})).encode() + b"\n",
                          capture_output=True, timeout=scaled(60))
    assert done.returncode == 0, done.stderr
    [line] = done.stdout.splitlines()
    assert json.loads(line)["id"] == 1
    for noise in (b"python noise", b"fd noise", b"child noise"):
        assert noise in done.stderr


@pytest.mark.parametrize("operation", sorted(APPROVAL))
def test_approval_needs_its_own_switch(state, monkeypatch, operation: str) -> None:
    name = operation.replace(".", "_")
    monkeypatch.setattr(bridge_commands, "dispatch", lambda request: pytest.fail("a refused tool ran"))
    result = _call(name, {}, control=True)["result"]
    assert result["isError"] is True and "--allow-approval" in result["content"][0]["text"]
    [reply] = _serve(_request("tools/list"), control=True)
    assert name not in {tool["name"] for tool in reply["result"]["tools"]}
    [reply] = _serve(_request("tools/list"), approval=True)
    assert name in {tool["name"] for tool in reply["result"]["tools"]}


@pytest.mark.parametrize(("name", "arguments"), [
    ("task_amend", {"task_number": 1, "prompt": "p", "requeue": True}),
    ("mission_steer", {"kind": "verify", "task": 1}),
    ("mission_steer", {"kind": "VERIFY", "task": 1}),
    ("mission_steer", {"kind": " verify\n", "task": 1}),
    ("mission_steer", {"kind": "replace", "task": 1, "prompt": "p"}),
    ("mission_steer", {"kind": "Replace ", "task": 1, "prompt": "p"}),
])
def test_approval_shaped_arguments_need_it_too(state, monkeypatch, name: str, arguments: dict[str, Any]) -> None:
    monkeypatch.setattr(bridge_commands, "dispatch", lambda request: pytest.fail("a refused call ran"))
    result = _call(name, {"mission_id": "abc", **arguments}, control=True)["result"]
    assert result["isError"] is True and "--allow-approval" in result["content"][0]["text"]


@pytest.mark.parametrize("setting", ["suspend_when_rate_limited", "commit", "push", "push_default_branch"])
def test_power_and_publish_settings_are_withheld(state, setting: str) -> None:
    assert setting not in _listed(True)["mission_settings_patch"]["inputSchema"]["properties"]
    mission = _mission(state)
    result = _call("mission_settings_patch", {"mission_id": mission, setting: True}, control=True)["result"]
    assert result["isError"] is True and "not available over MCP" in result["content"][0]["text"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ancestor environments are read from /proc")
@pytest.mark.parametrize("argv", [["mcp", "--allow-approval"], ["task", "approve", "--task", "1"], ["wait", "abc"]])
def test_a_managed_marker_on_an_ancestor_is_enough(state, argv: list[str]) -> None:
    """Codex does not pass its environment to MCP servers."""
    code = (
        "import os, subprocess, sys\n"
        "env = {k: v for k, v in os.environ.items() if k != 'LLM_BRIDGE_MANAGED'}\n"
        "sys.exit(subprocess.run([sys.executable, '-m', 'llm_tools.bridge', *sys.argv[1:]], env=env, stdin=subprocess.DEVNULL).returncode)\n"
    )
    done = subprocess.run([sys.executable, "-c", code, *argv], env={**os.environ, bridge.MANAGED_ENV: "1"}, capture_output=True, timeout=scaled(60))
    assert done.returncode == 2 and bridge.MANAGED_REFUSAL.encode() in done.stderr, done.stderr


def test_the_ancestor_walk_stops_at_a_bridge_console(tmp_path) -> None:
    from llm_tools import bridge_managed

    def process(pid: int, parent: int, argv: list[str], environment: str = "") -> None:
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "stat").write_text(f"{pid} (a ) b) S {parent} 0")
        (folder / "cmdline").write_bytes("\0".join(argv).encode())
        (folder / "environ").write_bytes(environment.encode())

    process(30, 20, ["codex"])
    process(20, 1, ["sh"], "LLM_BRIDGE_MANAGED=1\0LLM_BRIDGE_MISSION_ID=abc\0")
    assert bridge_managed.ancestor_marker(30, tmp_path) == {"LLM_BRIDGE_MANAGED": "1", "LLM_BRIDGE_MISSION_ID": "abc"}
    process(40, 20, ["python", "-m", "llm_tools.bridge", "console", "--mission", "abc"])
    assert bridge_managed.ancestor_marker(40, tmp_path) is None
    assert bridge_managed.ancestor_marker(99, tmp_path) is None
