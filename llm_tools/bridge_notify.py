"""Operator notifications: desktop, command and webhook, sent by the mission controller.

The ``[bridge.notify]`` table of the operator's llm-tools config turns channels on; without one nothing
runs. A watcher thread reads the mission the same way ``status`` does (``bridge_monitor.project_snapshot``
and the ``needs_you`` rule of ``bridge_format``) and queues one message per new occurrence of a condition.
One sender thread per channel delivers from a bounded queue, so a slow channel delays neither the
controller nor another channel.

The webhook URL is a secret. It is never written to a log, an event, a mission's saved config, doctor
output or the diagnostic bundle. Failure reasons are built from fixed words, exit codes and HTTP status
numbers, never from exception messages, which can quote the URL.

Standard library only; the Bridge modules are imported inside functions so ``config`` can validate the table.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.header import Header
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .bridge_store import BridgeStore

CONDITIONS: tuple[str, ...] = ("needs-you", "blocked", "limit", "finished", "failed")
DEFAULT_ON: tuple[str, ...] = ("needs-you", "blocked", "finished", "failed")
WEBHOOK_FORMATS: tuple[str, ...] = ("json", "slack", "ntfy")
_KEYS = frozenset({"on", "desktop", "command", "webhook_url", "webhook_format"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# The config the operator wrote; a controller replaces LLM_TOOLS_CONFIG with the mission's saved copy.
OPERATOR_CONFIG_ENV = "LLM_BRIDGE_OPERATOR_CONFIG"

POLL_SECONDS = 3.0
TIMEOUT_SECONDS = 5.0
FLAP_SECONDS = 300.0
FAILURE_EVENT_SECONDS = 3600.0
QUEUE_SIZE = 16
SEEN_LIMIT = 200
STATE_FILE = "notify.json"
_NAME_LIMIT = 80
_SENTENCE_LIMIT = 240

_TITLES = {
    "needs-you": "needs you", "blocked": "blocked", "limit": "waiting for capacity",
    "finished": "finished", "failed": "failed", "test": "test message",
}


@dataclass(frozen=True)
class NotifyConfig:
    on: tuple[str, ...] = DEFAULT_ON
    desktop: bool = False
    command: tuple[str, ...] = ()
    webhook_url: str = field(default="", repr=False)
    webhook_format: str = "json"

    @property
    def channels(self) -> tuple[str, ...]:
        enabled = (("desktop", self.desktop), ("command", bool(self.command)), ("webhook", bool(self.webhook_url)))
        return tuple(name for name, is_on in enabled if is_on)


class DeliveryError(Exception):
    """A channel did not take the message; the text is safe to store and show."""


# ---- configuration --------------------------------------------------------------------------------------------


def _webhook_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises for a port that is not a number
    except ValueError:
        return False
    if not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS)


def validate_table(table: Any) -> NotifyConfig:
    """The ``[bridge.notify]`` table as a ``NotifyConfig``; ``ValueError`` (without any URL) when it is invalid."""
    if not isinstance(table, dict):
        raise ValueError("bridge.notify must be a table")
    for key in table:
        if key not in _KEYS:
            close = difflib.get_close_matches(str(key), sorted(_KEYS), n=1)
            hint = f" (did you mean {close[0]!r}?)" if close else f" (allowed: {', '.join(sorted(_KEYS))})"
            raise ValueError(f"bridge.notify: unknown key {key!r}{hint}")
    on = table.get("on", list(DEFAULT_ON))
    if not isinstance(on, list) or not all(isinstance(item, str) and item in CONDITIONS for item in on):
        raise ValueError(f"bridge.notify.on must be a list from: {', '.join(CONDITIONS)}")
    desktop = table.get("desktop", False)
    if not isinstance(desktop, bool):
        raise ValueError("bridge.notify.desktop must be true or false")
    command = table.get("command", [])
    if not isinstance(command, list) or not all(isinstance(item, str) and "\0" not in item for item in command) or (command and not command[0]):
        raise ValueError('bridge.notify.command must be a list of strings, for example ["my-notifier", "--stdin"]')
    url = table.get("webhook_url", "")
    if not isinstance(url, str) or (url and (not _webhook_allowed(url) or any(ord(c) <= 32 or ord(c) == 127 for c in url))):
        raise ValueError("bridge.notify.webhook_url must be an https URL (http only for localhost, 127.0.0.1 or ::1)")
    fmt = table.get("webhook_format", "json")
    if fmt not in WEBHOOK_FORMATS:
        raise ValueError(f"bridge.notify.webhook_format must be one of: {', '.join(WEBHOOK_FORMATS)}")
    return NotifyConfig(on=tuple(on), desktop=desktop, command=tuple(command), webhook_url=url, webhook_format=fmt)


def operator_config_path() -> Path:
    explicit = os.environ.get(OPERATOR_CONFIG_ENV)
    if explicit:
        return Path(explicit)
    from .config import config_path

    return config_path()


def load(path: Path | None = None) -> NotifyConfig:
    """The operator's notification settings; all channels off when there are none or they cannot be read."""
    import tomllib

    try:
        raw = tomllib.loads((path or operator_config_path()).read_text(encoding="utf-8"))
        bridge = raw.get("bridge")
        table = bridge.get("notify") if isinstance(bridge, dict) else None
        return NotifyConfig() if table is None else validate_table(table)
    except FileNotFoundError:
        return NotifyConfig()
    except (OSError, ValueError) as exc:  # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        reason = str(exc) if str(exc).startswith("bridge.notify") else type(exc).__name__
        print(f"notifications are off: {reason}", file=sys.stderr, flush=True)
        return NotifyConfig()


def strip_notify(text: str) -> str:
    """``text`` (TOML) without the ``[bridge.notify]`` settings, for copies that are stored or shared."""
    if "notify" not in text and "webhook" not in text and "\\" not in text:  # an escaped key can spell notify
        return text
    import tomllib

    def key_path(source: str) -> str:
        """The dotted path of a key line or table header, with quotes and escapes resolved by TOML itself."""
        try:
            node: Any = tomllib.loads(source)
        except ValueError:
            return ""
        parts: list[str] = []
        while isinstance(node, (dict, list)) and node:
            if isinstance(node, list):
                node = node[0]
                continue
            key, node = next(iter(node.items()))
            parts.append(key)
        return ".".join(parts)

    def holds_notify(source: str) -> bool:
        bridge = tomllib.loads(source).get("bridge")
        return isinstance(bridge, dict) and "notify" in bridge

    kept: list[str] = []
    table = ""
    dropping = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.split("#", 1)[0].rstrip().endswith("]") and "=" not in stripped.split("]", 1)[0]:
            table = key_path(stripped)
            dropping = table == "bridge.notify" or table.startswith("bridge.notify.")
        elif not dropping and "=" in stripped and not stripped.startswith("#"):
            key = key_path(stripped.split("=", 1)[0] + "= 0")
            path = f"{table}.{key}" if table else key
            if path == "bridge.notify" or path.startswith("bridge.notify."):
                continue
        if not dropping:
            kept.append(line)
    result = "".join(kept)
    secrets: list[str] = []
    had_table = False
    try:
        had_table = holds_notify(text)
        bridge = tomllib.loads(text).get("bridge")
        notify = bridge.get("notify") if isinstance(bridge, dict) else None
        if isinstance(notify, dict):
            secrets = [value for value in [notify.get("webhook_url")] if isinstance(value, str) and value]
        if holds_notify(result):
            return ""  # a spelling the line filter missed: keep nothing rather than a command or a URL
    except ValueError:
        if had_table:
            return ""
        # The text is not TOML, or removing lines broke it (a value spanning lines outside the table):
        # drop every line that could carry the setting instead.
        result = "".join(line for line in result.splitlines(keepends=True) if "webhook" not in line)
    for secret in secrets:
        result = result.replace(secret, "[REDACTED]")
    return result


# ---- channels -------------------------------------------------------------------------------------------------


def _desktop_tool() -> str:
    from .common import have_cmd

    return next((name for name in ("notify-send", "osascript") if have_cmd(name)), "")


_OSASCRIPT = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"


def _run(argv: list[str], stdin: bytes = b"") -> None:
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   cwd=Path.home(), start_new_session=True)
    except (OSError, ValueError):
        raise DeliveryError("could not start the program") from None
    try:
        process.communicate(stdin, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        process.wait()
        raise DeliveryError("timed out") from None
    if process.returncode:
        raise DeliveryError(f"exit status {process.returncode}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None  # urllib then raises HTTPError with the 3xx status


def _text(payload: dict[str, Any]) -> str:
    return str(payload["next_step"])


def _title(payload: dict[str, Any]) -> str:
    condition = str(payload["condition"])
    return f"Bridge: {payload['mission_name']} {_TITLES.get(condition, condition)}"


def _post(config: NotifyConfig, payload: dict[str, Any]) -> None:
    headers = {"Content-Type": "application/json", "User-Agent": "llm-bridge"}
    if config.webhook_format == "slack":
        text = f"{_title(payload)}\n{_text(payload)}".replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        body = json.dumps({"text": text}).encode("utf-8")
    elif config.webhook_format == "ntfy":
        title = _title(payload)
        headers = {"Content-Type": "text/plain; charset=utf-8", "User-Agent": "llm-bridge",
                   "Title": title if title.isascii() else Header(title, "utf-8").encode(maxlinelen=0)}
        body = _text(payload).encode("utf-8")
    else:
        body = json.dumps(payload).encode("utf-8")
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
    if urlsplit(config.webhook_url).scheme == "http":
        handlers.append(urllib.request.ProxyHandler({}))  # loopback only: never hand the URL to a proxy
    try:
        request = urllib.request.Request(config.webhook_url, data=body, headers=headers, method="POST")
        with urllib.request.build_opener(*handlers).open(request, timeout=TIMEOUT_SECONDS):
            pass
    except urllib.error.HTTPError as exc:
        exc.close()
        raise DeliveryError(f"HTTP {exc.code}" + (" (redirects are not followed)" if 300 <= exc.code < 400 else "")) from None
    except urllib.error.URLError as exc:
        raise DeliveryError("timed out" if isinstance(exc.reason, TimeoutError) else "could not connect") from None
    except TimeoutError:
        raise DeliveryError("timed out") from None
    except Exception:  # http.client errors quote the URL or the server's reply; keep neither
        raise DeliveryError("request failed") from None


def deliver(channel: str, config: NotifyConfig, payload: dict[str, Any]) -> None:
    """Send ``payload`` through one channel; ``DeliveryError`` with a safe reason when it fails."""
    if channel == "desktop":
        tool = _desktop_tool()
        if not tool:
            raise DeliveryError("neither notify-send nor osascript is on PATH")
        if tool == "notify-send":
            body = _text(payload).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            _run([tool, "--app-name=llm-bridge", "--", _title(payload), body])
        else:
            _run([tool, "-e", _OSASCRIPT, _title(payload), _text(payload)])
    elif channel == "command":
        _run(list(config.command), (json.dumps(payload) + "\n").encode("utf-8"))
    else:
        _post(config, payload)


def build_payload(*, mission_id: str, mission_name: str, condition: str, status: str, next_step: str) -> dict[str, Any]:
    name = " ".join("".join(c if c.isprintable() else " " for c in mission_name).split())
    return {
        "mission_id": mission_id,
        "mission_name": name[:_NAME_LIMIT],
        "condition": condition,
        "status": status,
        "next_step": next_step[:_SENTENCE_LIMIT],
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def channel_reports(config: NotifyConfig) -> list[dict[str, Any]]:
    """What ``doctor`` says about each configured channel: whether it can be used, never the URL."""
    reports: list[dict[str, Any]] = []
    for channel in config.channels:
        if channel == "desktop":
            tool = _desktop_tool()
            usable, detail = bool(tool), tool or "neither notify-send nor osascript is on PATH"
        elif channel == "command":
            usable = shutil.which(config.command[0]) is not None
            detail = "program found" if usable else "program not found"
        else:
            usable, detail = True, f"{config.webhook_format} format; not contacted (run: llm-bridge notify --test)"
        reports.append({"channel": channel, "usable": usable, "detail": detail})
    return reports


def send_test(config: NotifyConfig) -> list[dict[str, Any]]:
    """Send one test message through each configured channel and return the result per channel."""
    payload = build_payload(mission_id="", mission_name="test", condition="test", status="TEST",
                            next_step="This is a test message from llm-bridge notify --test.")
    results: list[dict[str, Any]] = []
    for channel in config.channels:
        try:
            deliver(channel, config, payload)
        except DeliveryError as exc:
            results.append({"channel": channel, "ok": False, "error": str(exc)})
        else:
            results.append({"channel": channel, "ok": True, "error": None})
    return results


# ---- conditions -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Occurrence:
    """One thing to tell the operator. ``key`` identifies it, so it is sent once."""

    condition: str
    key: str
    kind: str = ""
    tasks: tuple[int, ...] = ()
    settled: bool = False  # true for a final mission state, which needs no second look


def _last_event_id(store: BridgeStore, mission_id: str, kind: str, condition: str = "") -> int:
    row = store.db.execute(f"SELECT MAX(id) FROM events WHERE mission_id=? AND kind=? {condition}", (mission_id, kind)).fetchone()
    return int(row[0] or 0)


def _task_marker(store: BridgeStore, mission_id: str, ordinal: int) -> str:
    """The task's latest provider run: a task that reaches the same state after another run is a new occurrence."""
    row = store.db.execute(
        "SELECT o.id FROM tasks t JOIN operations o ON o.task_id=t.id WHERE t.mission_id=? AND t.ordinal=? ORDER BY o.rowid DESC LIMIT 1",
        (mission_id, ordinal),
    ).fetchone()
    return f"{ordinal}:{row[0] if row else ''}"


def occurrences(store: BridgeStore, mission_id: str, snapshot: dict[str, Any]) -> list[Occurrence]:
    """The conditions that hold for a status snapshot now."""
    from .bridge_states import HALTED_MISSION_STATUSES

    mission = snapshot.get("mission") or {}
    status = str(mission.get("status"))
    if status in {"COMPLETED", "FAILED"}:
        condition = "finished" if status == "COMPLETED" else "failed"
        return [Occurrence(condition, f"{condition}:{_last_event_id(store, mission_id, 'mission-status')}", settled=True)]
    hold = str((mission.get("config") or {}).get("hold_reason") or "")
    if status == "PAUSED" and hold:  # Bridge paused the mission: budget, commit or push
        return [Occurrence("blocked", f"hold:{_last_event_id(store, mission_id, 'mission-status')}", "hold")]
    if status == "CANCELLED" or status in HALTED_MISSION_STATUSES:  # the operator asked for this
        return []
    found: list[Occurrence] = []
    limit = _last_event_id(store, mission_id, "provider-usage-limit", "AND COALESCE(json_extract(data_json,'$.usage'),'') NOT IN ('contradicted','gone') AND COALESCE(json_extract(data_json,'$.model'),'')=''")
    if limit:
        found.append(Occurrence("limit", f"usage-limit:{limit}", "capacity"))
    attention = snapshot.get("needs_you")
    if not isinstance(attention, dict):
        return found
    kind = str(attention.get("kind"))
    tasks = tuple(int(number) for number in attention.get("tasks") or [])
    if kind == "approval":
        found.extend(Occurrence("needs-you", f"approval:{_task_marker(store, mission_id, n)}", kind, (n,)) for n in tasks)
    elif kind in {"question", "blocked", "failed", "operator"}:
        condition = {"question": "needs-you", "blocked": "blocked", "failed": "failed"}.get(kind, "")
        if not condition:
            states = {task.get("status") for task in snapshot.get("tasks") or [] if task.get("ordinal") in tasks}
            condition = "failed" if "FAILED" in states else "blocked" if "BLOCKED" in states else "needs-you"
        # One occurrence per task, whichever of these kinds the rule reports for it.
        found.extend(Occurrence(condition, f"{condition}:{_task_marker(store, mission_id, n)}", kind, (n,)) for n in tasks[:1])
    elif kind == "proposal":
        found.append(Occurrence("needs-you", f"proposal:{_last_event_id(store, mission_id, 'task-proposed')}", kind))
    elif kind == "provider":
        # The question itself is provider output: only its hash is kept, to tell two prompts apart.
        digest = hashlib.sha256(str(attention.get("message")).encode("utf-8")).hexdigest()[:16]
        executing = (snapshot.get("station_context") or {}).get("executing_operation")
        found.append(Occurrence("needs-you", f"provider:{executing}:{digest}", kind))
    elif kind == "capacity":
        # A wait episode begins after the last provider selection; repeated wait events belong to it.
        found.append(Occurrence("limit", f"capacity:{_last_event_id(store, mission_id, 'provider-selection')}", kind))
    return found


# ---- the controller's notifier --------------------------------------------------------------------------------


class Notifier:
    """Watches one mission and delivers its occurrences. Start and stop it from the controller."""

    def __init__(self, mission_id: str, store_path: Path, runtime: Path, config: NotifyConfig) -> None:
        self.mission_id = mission_id
        self.store_path = store_path
        self.config = config
        self.state_path = runtime / STATE_FILE
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None
        self._queues: dict[str, queue.Queue[dict[str, Any] | None]] = {name: queue.Queue(QUEUE_SIZE) for name in config.channels}
        self._senders: list[threading.Thread] = []
        self._candidates: set[str] = set()
        self._seen: list[str] = []
        self._sent: dict[str, float] = {}
        self._errors: dict[str, float] = {}
        self._baselined = False
        self._load_state()

    def _load_state(self) -> None:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self._seen = [str(key) for key in state["seen"]][-SEEN_LIMIT:]
            self._sent = {str(key): float(value) for key, value in state["sent"].items()}
            self._errors = {str(key): float(value) for key, value in state["errors"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def _save_state(self) -> None:
        with self._lock:
            temporary = self.state_path.with_suffix(".tmp")
            try:
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump({"seen": self._seen[-SEEN_LIMIT:], "sent": self._sent, "errors": self._errors}, stream)
                os.replace(temporary, self.state_path)
            except OSError:
                pass

    def start(self) -> None:
        self.poll(baseline=True)  # what already holds is history, not news
        for channel, messages in self._queues.items():
            sender = threading.Thread(target=self._send_loop, args=(channel, messages), name=f"bridge-notify-{channel}", daemon=True)
            sender.start()
            self._senders.append(sender)
        self._watcher = threading.Thread(target=self._watch_loop, name="bridge-notify", daemon=True)
        self._watcher.start()

    def stop(self) -> None:
        """Look at the mission a last time, then give the channels one timeout to take what is queued."""
        self._stop.set()
        if self._watcher is not None:
            self._watcher.join(TIMEOUT_SECONDS)
        self.poll(final=True)
        deadline = time.monotonic() + TIMEOUT_SECONDS + 1.0
        for messages in self._queues.values():
            try:
                messages.put(None, timeout=max(0.0, deadline - time.monotonic()))
            except queue.Full:
                pass  # the daemon thread ends with the process
        for sender in self._senders:
            sender.join(max(0.0, deadline - time.monotonic()))

    def _watch_loop(self) -> None:
        while not self._stop.wait(POLL_SECONDS):
            self.poll()

    def poll(self, *, baseline: bool = False, final: bool = False) -> None:
        """One look at the mission: queue each occurrence that is new, has held for two looks and is not a flap."""
        try:
            self._poll(baseline=baseline, final=final)
        except Exception as exc:  # a notification problem never reaches the mission
            print(f"notification check failed: {type(exc).__name__}", file=sys.stderr, flush=True)

    def _poll(self, *, baseline: bool, final: bool) -> None:
        from .bridge_monitor import project_snapshot
        from .bridge_store import BridgeStore
        from .bridge_wording import notification_next

        with BridgeStore(self.store_path, readonly=True) as store:
            snapshot: dict[str, Any] = dict(project_snapshot(store, self.mission_id, task_limit=500, prompt_chars=1))
            current = occurrences(store, self.mission_id, snapshot)
        if baseline or not self._baselined:
            self._baselined = True
            self._seen.extend(item.key for item in current if item.key not in self._seen)
            self._save_state()
            return
        candidates, self._candidates = self._candidates, {item.key for item in current}
        mission = snapshot["mission"]
        changed = False
        for item in current:
            if item.key in self._seen or not (item.settled or final or item.key in candidates):
                continue
            self._seen.append(item.key)
            changed = True
            now = time.time()
            if item.condition not in self.config.on or now - self._sent.get(item.condition, 0.0) < FLAP_SECONDS:
                continue
            self._sent[item.condition] = now
            payload = build_payload(
                mission_id=self.mission_id, mission_name=str(mission.get("name", "")), condition=item.condition,
                status=str(mission.get("status")), next_step=notification_next(item.condition, item.kind, self.mission_id[:8], item.tasks),
            )
            self._save_state()  # recorded before delivery: a restart never sends it again
            for messages in self._queues.values():
                try:
                    messages.put_nowait(payload)
                except queue.Full:
                    pass  # a channel that is this far behind drops the newest message
        if changed:
            self._save_state()

    def _send_loop(self, channel: str, messages: queue.Queue[dict[str, Any] | None]) -> None:
        while (payload := messages.get()) is not None:
            try:
                deliver(channel, self.config, payload)
            except DeliveryError as exc:
                self._record_failure(channel, str(exc))
            except Exception as exc:
                self._record_failure(channel, type(exc).__name__)

    def _record_failure(self, channel: str, reason: str) -> None:
        now = time.time()
        with self._lock:
            if now - self._errors.get(channel, 0.0) < FAILURE_EVENT_SECONDS:
                return
            self._errors[channel] = now
        self._save_state()
        from .bridge_store import BridgeStore

        try:
            with BridgeStore(self.store_path) as store:
                store.record_runtime_event(self.mission_id, "notification-failed", {"channel": channel, "reason": reason})
        except Exception as exc:
            print(f"could not record a notification failure: {type(exc).__name__}", file=sys.stderr, flush=True)


def start_for_controller(mission_id: str, store_path: Path, runtime: Path, config: NotifyConfig) -> Notifier | None:
    """A running notifier, or ``None`` when no channel or condition is configured or it cannot start."""
    if not config.channels or not config.on:
        return None
    try:
        notifier = Notifier(mission_id, store_path, runtime, config)
        notifier.start()
    except Exception as exc:
        print(f"notifications are off: {type(exc).__name__}", file=sys.stderr, flush=True)
        return None
    return notifier


def format_test_results(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No notification channel is configured; see [bridge.notify] in docs/configuration.md."
    return "\n".join(f"{item['channel']:<9}{'sent' if item['ok'] else 'failed: ' + item['error']}" for item in results)
