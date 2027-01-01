"""Operator notifications: configuration, the three channels, occurrence de-duplication and the secret checks."""

from __future__ import annotations

import json
import os
import sys
import tarfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from llm_tools import bridge_notify as notify
from llm_tools import config
from llm_tools.bridge import main
from llm_tools.bridge_runtime import run_controller
from llm_tools.bridge_store import BridgeStore, store_path
from tests.conftest import wait_for

SECRET = "hook-s3cret-path"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    config._cache.clear()
    monkeypatch.setattr(notify, "TIMEOUT_SECONDS", 2.0)
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)


def _write_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> Path:
    path = tmp_path / "operator.toml"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("LLM_TOOLS_CONFIG", str(path))
    config._cache.clear()
    return path


def _program(tmp_path: Path, name: str, body: str) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _recorder(tmp_path: Path, name: str = "recorder") -> tuple[Path, Path]:
    log = tmp_path / f"{name}.jsonl"
    program = _program(tmp_path, name, f"open({str(log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}) + '\\n')")
    return program, log


def _lines(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


class _Hooks(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        server: Any = self.server
        body = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8")
        server.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if self.path.startswith("/hang"):
            server.release.wait(30)
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/ok")
        else:
            self.send_response(500 if self.path.startswith("/broken") else 200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Any]:
    httpd: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Hooks)
    httpd.requests = []
    httpd.release = threading.Event()
    httpd.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    yield httpd
    httpd.release.set()
    httpd.shutdown()
    httpd.server_close()


def _payload() -> dict[str, Any]:
    return notify.build_payload(mission_id="abc", mission_name="demo <&>", condition="blocked", status="RUNNING", next_step="task 1 is blocked")


# ---- configuration --------------------------------------------------------------------------------------------


def test_everything_is_off_without_the_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert notify.load().channels == ()
    _write_config(monkeypatch, tmp_path, "[bridge]\nteams = true\n")
    assert notify.load().channels == ()


def test_a_channel_enables_the_default_conditions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_config(monkeypatch, tmp_path, "[bridge.notify]\ndesktop = true\n")
    loaded = notify.load()
    assert loaded.channels == ("desktop",)
    assert loaded.on == ("needs-you", "blocked", "finished", "failed")
    assert config.load_config()["bridge"]["notify"] == {"desktop": True}


@pytest.mark.parametrize("body,fragment", [
    ('on = ["done"]', "bridge.notify.on"),
    ("desktop = 1", "desktop must be true or false"),
    ('command = "notify me"', "list of strings"),
    (f'webhook_url = "http://example.com/{SECRET}"', "https URL"),
    (f'webhook_url = "ftp://localhost/{SECRET}"', "https URL"),
    ('webhook_format = "xml"', "webhook_format"),
    (f'webhook = "https://example.com/{SECRET}"', "did you mean 'webhook_url'"),
])
def test_invalid_values_are_refused_without_echoing_the_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], body: str, fragment: str,
) -> None:
    _write_config(monkeypatch, tmp_path, f"[bridge.notify]\n{body}\n")
    with pytest.raises(SystemExit):
        config.load_config()
    assert notify.load().channels == ()
    output = capsys.readouterr()
    assert fragment in output.err
    assert SECRET not in output.err + output.out


@pytest.mark.parametrize("url", ["https://example.com/x", "http://localhost:8/x", "http://127.0.0.1/x", "http://[::1]:9/x"])
def test_https_and_loopback_http_are_accepted(url: str) -> None:
    assert notify.validate_table({"webhook_url": url}).webhook_url == url


@pytest.mark.parametrize("text", [
    f'[bridge]\nteams = true\n[bridge.notify]\ncommand = [\n  "x",\n]\nwebhook_url = "https://h/{SECRET}"\n[usage]\nproviders = ["codex"]\n',
    f'[bridge]\nnotify = {{ webhook_url = "https://h/{SECRET}" }}\nteams = true\n[usage]\nproviders = ["codex"]\n',
    f'bridge.notify.webhook_url = "https://h/{SECRET}"\nbridge.teams = true\n[usage]\nproviders = ["codex"]\n',
])
def test_strip_removes_every_spelling_and_keeps_the_rest(text: str) -> None:
    import tomllib

    stripped = notify.strip_notify(text)
    assert SECRET not in stripped
    parsed = tomllib.loads(stripped)
    assert parsed["bridge"] == {"teams": True}
    assert parsed["usage"] == {"providers": ["codex"]}


# ---- channels -------------------------------------------------------------------------------------------------


def test_command_gets_one_json_object_on_stdin(tmp_path: Path) -> None:
    program, log = _recorder(tmp_path)
    payload = _payload()
    notify.deliver("command", notify.NotifyConfig(command=(str(program), "--flag", "a b")), payload)
    [call] = _lines(log)
    assert call["argv"] == ["--flag", "a b"]
    assert json.loads(call["stdin"]) == payload
    assert set(payload) == {"mission_id", "mission_name", "condition", "status", "next_step", "timestamp"}


def test_a_failing_and_a_hanging_command_are_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    failing = _program(tmp_path, "failing", "sys.exit(3)")
    with pytest.raises(notify.DeliveryError, match="exit status 3"):
        notify.deliver("command", notify.NotifyConfig(command=(str(failing),)), _payload())
    hanging = _program(tmp_path, "hanging", "time.sleep(30)")
    monkeypatch.setattr(notify, "TIMEOUT_SECONDS", 0.2)
    with pytest.raises(notify.DeliveryError, match="timed out"):
        notify.deliver("command", notify.NotifyConfig(command=(str(hanging),)), _payload())


@pytest.mark.parametrize("tool", ["notify-send", "osascript"])
def test_desktop_passes_title_and_text_as_arguments(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str) -> None:
    _, log = _recorder(tmp_path, tool)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    notify.deliver("desktop", notify.NotifyConfig(desktop=True), _payload())
    argv = _lines(log)[0]["argv"]
    if tool == "notify-send":
        assert argv == ["--app-name=llm-bridge", "--", "Bridge: demo <&> blocked", "task 1 is blocked"]
    else:
        assert argv == ["-e", notify._OSASCRIPT, "Bridge: demo <&> blocked", "task 1 is blocked"]
        assert "demo" not in argv[1]


@pytest.mark.parametrize("fmt", ["json", "slack", "ntfy"])
def test_webhook_formats(server: Any, fmt: str) -> None:
    payload = _payload()
    notify.deliver("webhook", notify.NotifyConfig(webhook_url=f"{server.url}/ok", webhook_format=fmt), payload)
    [request] = server.requests
    if fmt == "json":
        assert json.loads(request["body"]) == payload
    elif fmt == "slack":
        assert json.loads(request["body"]) == {"text": "Bridge: demo &lt;&amp;&gt; blocked\ntask 1 is blocked"}
    else:
        assert request["body"] == "task 1 is blocked"
        assert request["headers"]["Title"] == "Bridge: demo <&> blocked"


@pytest.mark.parametrize("path,reason", [("/redirect", "HTTP 302"), ("/broken", "HTTP 500"), ("/hang", "timed out")])
def test_webhook_failures_name_no_url_and_follow_no_redirect(
    monkeypatch: pytest.MonkeyPatch, server: Any, path: str, reason: str,
) -> None:
    monkeypatch.setattr(notify, "TIMEOUT_SECONDS", 0.3)
    with pytest.raises(notify.DeliveryError) as caught:
        notify.deliver("webhook", notify.NotifyConfig(webhook_url=f"{server.url}{path}/{SECRET}"), _payload())
    assert reason in str(caught.value)
    assert SECRET not in str(caught.value) and "127.0.0.1" not in str(caught.value)
    assert len(server.requests) == 1


# ---- occurrences ----------------------------------------------------------------------------------------------


class _Mission:
    def __init__(self, tmp_path: Path) -> None:
        self.store = BridgeStore(tmp_path / "bridge.sqlite3")
        self.id = self.store.create_mission("demo", "PROMPT-TEXT objective", cwd=tmp_path)["id"]
        self.task = self.store.add_task(self.id, "PROMPT-TEXT task")
        self.store.set_mission_status(self.id, "RUNNING")
        self.runtime = tmp_path / "runtime"
        self.runtime.mkdir()
        self.program, self.log = _recorder(tmp_path)
        self.iteration = 0

    def notifier(self, **changes: Any) -> notify.Notifier:
        return notify.Notifier(self.id, self.store.path, self.runtime, notify.NotifyConfig(command=(str(self.program),), **changes))

    def review(self) -> None:
        self.iteration += 1
        operation = self.store.begin_operation(self.task, iteration=self.iteration, station="codex")
        self.store.finish_operation(operation, exit_code=0)

    def sent(self, notifier: notify.Notifier) -> list[str]:
        """Conditions queued and not yet taken (the sender threads of an unstarted notifier do not run)."""
        messages = notifier._queues["command"]
        return [messages.get_nowait()["condition"] for _ in range(messages.qsize())]


def test_a_condition_is_sent_once_after_two_looks_and_not_again_after_a_restart(tmp_path: Path) -> None:
    mission = _Mission(tmp_path)
    notifier = mission.notifier()
    notifier.poll(baseline=True)
    mission.review()
    notifier.poll()
    assert mission.sent(notifier) == []  # one look is not enough
    notifier.poll()
    message = notifier._queues["command"].get_nowait()
    assert (message["condition"], message["status"], message["mission_name"]) == ("needs-you", "RUNNING", "demo")
    assert "task approve" in message["next_step"]
    assert "PROMPT-TEXT" not in json.dumps(message) and str(tmp_path) not in json.dumps(message)
    notifier.poll()
    notifier.poll(final=True)
    assert mission.sent(notifier) == []

    restarted = mission.notifier()
    restarted._baselined = True  # even without the baseline, the saved state holds the occurrence
    restarted.poll(final=True)
    assert mission.sent(restarted) == []


def test_history_is_not_sent_when_a_controller_starts(tmp_path: Path) -> None:
    mission = _Mission(tmp_path)
    mission.review()
    notifier = mission.notifier()
    notifier.poll(baseline=True)
    notifier.poll()
    notifier.poll(final=True)
    assert mission.sent(notifier) == []


def test_a_flapping_condition_waits_five_minutes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock = [1000.0]
    monkeypatch.setattr(notify.time, "time", lambda: clock[0])
    mission = _Mission(tmp_path)
    notifier = mission.notifier()
    notifier.poll(baseline=True)
    mission.review()
    notifier.poll(final=True)
    assert mission.sent(notifier) == ["needs-you"]
    for seconds, expected in ((60, []), (400, ["needs-you"])):
        mission.store.reject_task(mission.task, reason="again")
        notifier.poll()
        mission.review()
        clock[0] = 1000.0 + seconds
        restarted = mission.notifier()  # the times survive a restart
        restarted._baselined = True
        restarted.poll(final=True)
        assert mission.sent(restarted) == expected


@pytest.mark.parametrize("status,condition", [("COMPLETED", "finished"), ("FAILED", "failed"), ("STOPPING", None), ("CANCELLED", None)])
def test_final_states(tmp_path: Path, status: str, condition: str | None) -> None:
    mission = _Mission(tmp_path)
    notifier = mission.notifier()
    notifier.poll(baseline=True)
    if status == "COMPLETED":
        mission.review()
        mission.store.verify_task(mission.task, evidence="ok")
    mission.store.set_mission_status(mission.id, status)
    notifier.poll()
    assert mission.sent(notifier) == ([condition] if condition else [])


def test_only_the_conditions_in_on_are_sent(tmp_path: Path) -> None:
    mission = _Mission(tmp_path)
    notifier = mission.notifier(on=("limit",))
    notifier.poll(baseline=True)
    mission.review()
    notifier.poll(final=True)
    assert mission.sent(notifier) == []
    mission.store.record_runtime_event(mission.id, "provider-usage-limit", {"provider": "codex"})
    notifier.poll(final=True)
    assert mission.sent(notifier) == ["limit"]


def test_a_failing_channel_is_recorded_once_an_hour_without_the_url(tmp_path: Path, server: Any) -> None:
    mission = _Mission(tmp_path)
    notifier = notify.Notifier(mission.id, mission.store.path, mission.runtime, notify.NotifyConfig(webhook_url=f"{server.url}/broken/{SECRET}"))
    notifier._record_failure("webhook", "HTTP 500")
    notifier._record_failure("webhook", "HTTP 500")
    notify.Notifier(mission.id, mission.store.path, mission.runtime, notifier.config)._record_failure("webhook", "HTTP 500")
    events = [event for event in mission.store.events(mission.id) if event["kind"] == "notification-failed"]
    assert [event["data"] for event in events] == [{"channel": "webhook", "reason": "HTTP 500"}]
    assert SECRET not in (mission.runtime / notify.STATE_FILE).read_text(encoding="utf-8")


def test_a_hanging_channel_delays_neither_the_look_nor_another_channel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: Any) -> None:
    monkeypatch.setattr(notify, "POLL_SECONDS", 0.02)
    mission = _Mission(tmp_path)
    notifier = mission.notifier(webhook_url=f"{server.url}/hang/{SECRET}")
    notifier.start()
    mission.review()
    wait_for(lambda: bool(_lines(mission.log)) and bool(server.requests), message="both channels were reached")
    assert not server.release.is_set()
    notifier.stop()
    failures = [event["data"] for event in mission.store.events(mission.id) if event["kind"] == "notification-failed"]
    assert failures == [{"channel": "webhook", "reason": "timed out"}]


# ---- controller and command line ------------------------------------------------------------------------------


def test_the_controller_sends_finished_and_keeps_the_url_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    _write_config(monkeypatch, tmp_path, f'[bridge.notify]\nwebhook_url = "{server.url}/ok/{SECRET}"\n')
    monkeypatch.chdir(tmp_path)
    assert main(["mission", "create", "--prompt", "PROMPT-TEXT", "--name", "demo", "--mode", "headless", "--json"]) == 0
    with BridgeStore(store_path()) as store:
        mission_id = store.list_missions()[0]["id"]
        assert SECRET not in json.dumps(store.get_mission(mission_id))

    def finish(_argv: list[str], *, bridge_hooks: Any) -> int:
        with BridgeStore(store_path()) as writer:
            task = writer.list_tasks(mission_id)[0]["id"]
            operation = writer.begin_operation(task, iteration=1, station="codex")
            writer.finish_operation(operation, exit_code=0)
            writer.verify_task(task, evidence="ok")
            writer.set_mission_status(mission_id, "COMPLETED")
        return 0

    monkeypatch.setattr("llm_tools.bridge_runtime.ralph_robin.main", finish)
    monkeypatch.setenv("LLM_TOOLS_CONFIG", os.environ["LLM_TOOLS_CONFIG"])  # the controller replaces it; restore afterwards
    monkeypatch.setenv(notify.OPERATOR_CONFIG_ENV, "")
    assert run_controller(mission_id, headless=True) == 0

    assert [json.loads(request["body"])["condition"] for request in server.requests] == ["finished"]
    with BridgeStore(store_path()) as store:
        assert SECRET not in json.dumps(store.events(mission_id))
    capsys.readouterr()

    # doctor and the bundle, with the operator's config (which holds the URL) in place
    monkeypatch.setenv("LLM_TOOLS_CONFIG", str(tmp_path / "operator.toml"))
    bundle = tmp_path / "bundle.tar.gz"
    main(["doctor", "--mission", mission_id, "--json", "--include-config"])
    main(["doctor", "--mission", mission_id])
    main(["doctor", "--mission", mission_id, "--include-config", "--bundle", str(bundle)])
    output = capsys.readouterr()
    assert "webhook" in output.out and SECRET not in output.out + output.err
    with tarfile.open(bundle) as archive:
        texts = {member.name: archive.extractfile(member).read().decode("utf-8") for member in archive.getmembers()}  # type: ignore[union-attr]
    assert texts and not [name for name, text in texts.items() if SECRET in text]


def test_bundle_redaction_covers_a_webhook_url_on_any_line() -> None:
    from llm_tools.bridge_bundle import redact

    assert SECRET not in redact(f'webhook_url = "https://example.com/{SECRET}"')
    assert SECRET not in redact(f'"webhook_url": "https://example.com/{SECRET}"')


def test_notify_test_reports_each_channel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["notify", "--test"]) == 1
    assert "No notification channel" in capsys.readouterr().out
    program, log = _recorder(tmp_path)
    _write_config(monkeypatch, tmp_path, f'[bridge.notify]\ncommand = ["{program}"]\nwebhook_url = "{server.url}/broken/{SECRET}"\n')
    assert main(["notify", "--test", "--json"]) == 1
    output = capsys.readouterr().out
    assert json.loads(output)["channels"] == [
        {"channel": "command", "ok": True, "error": None},
        {"channel": "webhook", "ok": False, "error": "HTTP 500"},
    ]
    assert SECRET not in output
    assert json.loads(_lines(log)[0]["stdin"])["condition"] == "test"
    assert main(["notify"]) == 2


def test_doctor_reports_whether_each_channel_is_usable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    loaded = notify.NotifyConfig(desktop=True, command=("missing-program",), webhook_url=f"https://example.com/{SECRET}")
    reports = notify.channel_reports(loaded)
    assert [(item["channel"], item["usable"]) for item in reports] == [("desktop", False), ("command", False), ("webhook", True)]
    assert SECRET not in json.dumps(reports) and SECRET not in repr(loaded)


@pytest.mark.parametrize("text", [
    f"[bridge.'notify']\ncommand = ['{SECRET}']\n",
    f"['bridge'.notify]\ncommand = ['{SECRET}']\n",
    f'["bri\\u0064ge"."noti\\u0066y"]\ncommand = ["{SECRET}"]\n',
    f"[bridge]\n'notify'.command = ['{SECRET}']\nteams = true\n",
    f"[ bridge . 'notify' ] # c\ncommand = ['{SECRET}']\n[usage]\nproviders = ['codex']\n",
    f"[[bridge.'notify'.hooks]]\ncommand = ['{SECRET}']\n",
    f'[bridge]\nnotify = {{ command = [\n"{SECRET}"] }}\n',
])
def test_strip_handles_quoted_keys_and_never_keeps_the_table(text: str) -> None:
    import tomllib

    result = notify.strip_notify(text)
    assert SECRET not in result
    assert "notify" not in tomllib.loads(result).get("bridge", {})
