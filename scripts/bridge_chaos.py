#!/usr/bin/env python3
"""Fault injection suite for the distributed Bridge (PRD-008).

Each fault starts its own real ``bridge-coordinator`` and real ``llm-bridge worker run`` processes on
127.0.0.1, injects one failure, and checks the outcome that the fault declares. Every fault states
three expectations, taken from PRD-008:

* no silent loss: a command or event that the system acknowledged is never missing afterwards, and
  nothing is applied twice;
* uncertain outcomes are reported as uncertain: a command whose result was lost stays unfinished
  (``pending``/``sent``/``acked``) or ``uncertain``; it is never reported as ``applied`` without effect;
* recovery without a person: once the fault ends, the system converges by itself (no restart of the
  worker, no manual step), except where the fault declares a documented operator procedure.

    python scripts/bridge_chaos.py --list
    python scripts/bridge_chaos.py                      # every fault
    python scripts/bridge_chaos.py --fault disk-full --fault ws-dropped-frames

The expected outcome of each fault is in ``FAULTS`` below and in docs/distributed/soak-and-chaos.md.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dist_harness as h  # noqa: E402
import dist_ws_proxy  # noqa: E402
from tests.fault_proxy import UP, FaultProxy  # noqa: E402

EXIT_FAILED = 1
EXIT_NO_BINARY = 3
SHIM_SOURCE = Path(__file__).with_name("chaos_clock_shim.c")


class FaultSkipped(Exception):
    """The fault cannot run here; the message is the reason and is printed in the report (never silent)."""


class Expectation(AssertionError):
    """The observed behaviour differs from the fault's declared outcome."""

    observed: dict[str, Any] | None = None  # what the fault measured before it failed, kept in the report


def expect(condition: object, message: str) -> None:
    if not condition:
        raise Expectation(message)


# --------------------------------------------------------------------------------------------
# Fabric: coordinator + workers (+ one proxy per worker)
# --------------------------------------------------------------------------------------------

@dataclass
class Fabric:
    base: Path
    binary: Path
    workers: int = 2
    link: str = "direct"  # "direct", "tcp" (byte-level fault proxy), "frames" (TLS-terminating frame proxy) or "slow" (frame proxy shaped by ``profile``)
    profile: dist_ws_proxy.LinkProfile = field(default_factory=dist_ws_proxy.LinkProfile)
    mix: h.ProviderMix | None = None  # fake provider behaviour of the workers; the default mix includes questions, rate limits and crashes
    speed: float = 1.0
    node_env: dict[str, str] = field(default_factory=dict)
    coordinator_env: dict[str, str] = field(default_factory=dict)
    ignore_sigxfsz: bool = False
    seed: int = 20261107

    def __post_init__(self) -> None:
        self.coordinator = h.Coordinator(self.binary, self.base / "coordinator", extra_env=self.coordinator_env, ignore_sigxfsz=self.ignore_sigxfsz)
        self.nodes: dict[str, h.WorkerNode] = {}
        self.proxies: dict[str, Any] = {}
        self.ledger = h.Ledger("chaos")
        self.missions: dict[str, str] = {}

    def build(self) -> "Fabric":
        self.coordinator.setup()
        for index in range(self.workers):
            name = f"chaos-w{index + 1}"
            node = h.WorkerNode(name, self.base / name, seed=self.seed + index, mix=self.mix, speed=self.speed, extra_env=self.node_env)
            self.nodes[name] = node
            port, ca = self.coordinator.port, self.coordinator.ca_file
            if self.link == "tcp":
                self.proxies[name] = FaultProxy(self.coordinator.port, seed=self.seed + index)
                port = self.proxies[name].port
            elif self.link in ("frames", "slow"):
                directory = dist_ws_proxy.temp_directory()
                self.proxies[name] = dist_ws_proxy.WsFrameProxy(self.coordinator.port, self.coordinator.ca_file, directory, seed=self.seed + index,
                                                                link=self.profile if self.link == "slow" else None)
                port, ca = self.proxies[name].port, self.proxies[name].certificate
            node.enroll(self.coordinator, port=port, ca_file=ca)
            self.missions[name] = node.create_mission("idle", run_provider=False)
            node.start()
        self.wait_online()
        return self

    def wait_online(self, names: list[str] | None = None, timeout: float = 120.0) -> None:
        wanted = set(names or self.nodes)
        h.wait_until(lambda: wanted <= {w["name"] for w in self.coordinator.api.workers() if w.get("state") == "online"}, timeout,
                     message=f"workers {sorted(wanted)} online")

    def offline(self, name: str) -> bool:
        return any(w["name"] == name and w["state"] == "offline" for w in self.coordinator.api.workers())

    def submit_tasks(self, count: int, *, concurrency: int = 4, deadline_seconds: float = 90.0, workers: list[str] | None = None,
                     on_progress: Callable[[int], None] | None = None, pause: float = 0.02) -> list[h.Issued]:
        """Issue ``count`` task.add commands; each retries under its own request ID until the coordinator accepts it."""
        names = workers or list(self.nodes)
        rng = random.Random(self.seed)
        issued_list: list[h.Issued] = []
        done = 0
        lock = threading.Lock()
        deadline = time.monotonic() + deadline_seconds
        picks = [rng.choice(names) for _ in range(count)]

        def one(index: int) -> None:
            nonlocal done
            name = picks[index]
            issued, request = self.ledger.add_task_request(name, self.missions[name])
            h.submit_until_accepted(self.coordinator.api, issued, request, deadline=deadline)
            time.sleep(pause)
            with lock:
                issued_list.append(issued)
                done += 1
                if on_progress is not None:
                    on_progress(done)

        with ThreadPoolExecutor(concurrency) as pool:
            list(pool.map(one, range(count)))
        return issued_list

    def command_state(self, request_id: str) -> str | None:
        status, body = self.coordinator.api.get_command(request_id)
        return body.get("state") if status == 200 else None

    def add_events(self, name: str, count: int, tag: str) -> None:
        from llm_tools.bridge_store import BridgeStore

        with BridgeStore(self.nodes[name].db_path) as store:
            for index in range(count):
                store.record_runtime_event(self.missions[name], "link-probe", {"tag": tag, "n": index})

    def events_replicated(self, name: str) -> bool:
        return self._replicated_through(name) is not None

    def _replicated_through(self, name: str) -> int | None:
        """The worker's last event id when the coordinator's cursor for it has reached that id, else ``None``."""
        last = self.nodes[name].last_event_id()
        return last if any(w["name"] == name and w.get("event_cursor") == last for w in self.coordinator.api.workers()) else None

    def assert_events_replicated_exactly(self, timeout: float = 90.0, *, unreplicated_kinds: tuple[str, ...] = ()) -> dict[str, int]:
        """After recovery the coordinator holds exactly the events each worker holds: none lost, none invented, none repeated.

        A worker may still be writing events (a command applied after the coordinator accepted it, a mission controller), so the
        sets are read in an order that stays valid while it writes: events up to the id the coordinator had acknowledged when the
        wait ended must all be there (none lost), and everything the coordinator holds must be in the worker's database read
        afterwards (none invented). A single earlier read of the worker would report an event written and replicated between the
        two reads as invented. A running mission controller writes heartbeats, which the worker never replicates, and capacity
        refreshes, of which it replicates only the newest: pass those kinds as ``unreplicated_kinds`` and they are not expected on
        the coordinator (the coordinator may still hold the newest refresh, which is not "invented").
        """
        counts = {}
        for name, node in self.nodes.items():
            through: list[int] = []

            def replicated() -> bool:
                last = self._replicated_through(name)
                if last is None:
                    return False
                through[:] = [last]
                return True

            h.wait_until(replicated, timeout, message=f"{name} events replicated")
            before = [event for event in node.event_ids(unreplicated_kinds) if event <= through[0]]
            theirs = self.coordinator.api.all_event_ids(name)
            after = set(node.event_ids())
            lost, extra = sorted(set(before) - set(theirs)), sorted(set(theirs) - after)
            expect(not lost and not extra and len(theirs) == len(set(theirs)),
                   f"{name}: events lost {lost[:5]}, invented or duplicated {extra[:5]} ({len(after)} on the worker, {len(theirs)} on the coordinator)")
            counts[name] = len(theirs)
        return counts

    def verify(self, *, settle: float = 120.0) -> h.Verification:
        report = h.verify_exactly_once(self.ledger, self.coordinator.api, self.nodes, settle_seconds=settle)
        expect(not report.violations, f"command violations: {report.violations[:5]}")
        expect(not report.unfinished, f"commands never finished: {report.unfinished[:5]}")
        return report

    def close(self) -> None:
        for proxy in self.proxies.values():
            with_suppress(proxy.close)
        for node in self.nodes.values():
            with_suppress(node.cleanup)
        with_suppress(self.coordinator.stop)
        for node in self.nodes.values():
            shutil.rmtree(node.runtime, ignore_errors=True)


def with_suppress(function: Callable[[], Any]) -> None:
    try:
        function()
    except Exception:  # noqa: BLE001 - teardown must not hide the test result
        pass


# --------------------------------------------------------------------------------------------
# Faults
# --------------------------------------------------------------------------------------------

def fault_coordinator_restart(fabric: Fabric, *, graceful: bool) -> dict[str, Any]:
    """Restart the coordinator while commands are unfinished: a delayed link keeps several of them in flight."""
    for proxy in fabric.proxies.values():
        proxy.set_delay(0.12, 0.05)  # commands spend a few hundred milliseconds between the journal and the worker's result
    state: dict[str, Any] = {"restarted": False, "in_flight": 0}
    outage: list[float] = []

    def in_flight() -> int:
        depths = fabric.coordinator.api.diagnostics().get("command_queue_depths") or {}
        return sum(sum(per_worker.values()) for per_worker in depths.values())

    def restart_when_in_flight() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not in_flight():
            time.sleep(0.01)
        state["in_flight"] = in_flight()
        started = time.monotonic()
        fabric.coordinator.restart(graceful=graceful)
        outage.append(time.monotonic() - started)

    def maybe_restart(done: int) -> None:
        if done == 20 and not state["restarted"]:
            state["restarted"] = True
            threading.Thread(target=restart_when_in_flight, daemon=True).start()

    issued = fabric.submit_tasks(120, concurrency=8, on_progress=maybe_restart, pause=0.03)
    expect(state["restarted"], "the coordinator was never restarted during the run")
    h.wait_until(lambda: outage, 60, message="coordinator restart to finish")
    expect(state["in_flight"] > 0, "no command was unfinished when the coordinator was restarted; the fault was not injected")
    fabric.wait_online()
    report = fabric.verify()
    retried = sum(1 for item in issued if item.attempts > 1)
    expect(report.accepted == 120, f"only {report.accepted} of 120 commands were accepted by the coordinator")
    events = fabric.assert_events_replicated_exactly()
    return {"commands": report.issued, "outcomes": dict(report.outcomes), "uncertain": len(report.uncertain), "unfinished_at_restart": state["in_flight"],
            "submit_retries_during_outage": retried, "outage_seconds": round(outage[0], 2), "events": events,
            "signal": "SIGTERM" if graceful else "SIGKILL"}


def fault_worker_partition(fabric: Fabric) -> dict[str, Any]:
    name = "chaos-w1"
    proxy: FaultProxy = fabric.proxies[name]
    fabric.submit_tasks(10)
    fabric.add_events(name, 50, "before")
    fabric.assert_events_replicated_exactly()
    proxy.cut()
    h.wait_until(lambda: fabric.offline(name), 30, message="the coordinator to notice the partition")
    expect(fabric.coordinator.api.healthy(), "the coordinator stopped answering while a worker was partitioned")
    _, missions = fabric.coordinator.api.request("GET", "/api/v1/missions")
    mine = [item for item in missions["missions"] if item["worker"] == name]
    expect(mine and all(item["stale"] for item in mine), "missions of a partitioned worker are not marked stale")
    queued = fabric.submit_tasks(20, workers=[name])
    fabric.add_events(name, 600, "during")  # three replication batches produced with no connection
    states = {item.request_id: fabric.command_state(item.lookup_id) for item in queued}
    expect(all(state in ("pending", "sent") for state in states.values()), f"commands for the partitioned worker were not left unfinished: {set(states.values())}")
    other = fabric.submit_tasks(5, workers=["chaos-w2"])  # the healthy worker is unaffected
    accepted_before = proxy.accepted
    started = time.monotonic()
    proxy.restore()
    h.wait_until(lambda: proxy.accepted > accepted_before and not fabric.offline(name), 150, message="the worker to reconnect after the partition")
    reconnect = time.monotonic() - started
    report = fabric.verify()
    events = fabric.assert_events_replicated_exactly()
    return {"commands": report.issued, "outcomes": dict(report.outcomes), "unfinished_while_partitioned": len(queued), "other_worker_commands": len(other),
            "reconnect_seconds": round(reconnect, 1), "events": events}


def fault_disk_full(fabric: Fabric) -> dict[str, Any]:
    coordinator = fabric.coordinator
    fabric.submit_tasks(10)
    fabric.assert_events_replicated_exactly()
    coordinator.limit_file_size(64 * 1024)  # every write past 64 KiB of any file fails, like a full volume
    statuses: dict[int, int] = {}
    during: list[h.Issued] = []
    for _ in range(12):
        name = "chaos-w1"
        issued, request = fabric.ledger.add_task_request(name, fabric.missions[name])
        issued.attempts += 1
        status, body = coordinator.api.timed_submit(name, request)
        issued.last_status = status
        issued.accepted = status in (200, 202)
        if issued.accepted:
            h.record_command_id(issued, body)
        statuses[status] = statuses.get(status, 0) + 1
        during.append(issued)
    expect(coordinator.pid is not None and not coordinator.log_has_panic(), "the coordinator crashed when its volume was full")
    # FIND-004: failed audit writes make /healthz answer 503 with a fault; it must still answer.
    expect(coordinator.api.request("GET", "/healthz", timeout=3.0)[0] in (200, 503), "the coordinator stopped answering health checks while its volume was full")
    # A request answered with 2xx must be durable: it will finish after recovery. Any other answer is a refusal or an unknown outcome.
    refused = [item for item in during if not item.accepted]
    expect(refused, f"no write was refused while every write failed (statuses {statuses}); the fault was not injected")
    expect(all(item.last_status in (0, 500, 503) for item in refused), f"unexpected refusal statuses {statuses}")
    coordinator.limit_file_size(None)  # space is back; nothing is restarted
    h.wait_until(coordinator.api.healthy, 30, message="health to recover after the volume has space again")
    fabric.wait_online(timeout=150)
    # A refused command may be retried under its ID: it applies once. Retrying must not duplicate an earlier unknown attempt.
    for item in refused:
        request = {"schema_version": 1, "operation": "task.add", "params": {"prompt": item.marker}, "mission_id": item.mission_id, "target": item.worker,
                   "request_id": item.request_id}
        h.submit_until_accepted(coordinator.api, item, request, deadline=time.monotonic() + 60)
    after = fabric.submit_tasks(20)
    report = fabric.verify()
    events = fabric.assert_events_replicated_exactly()
    return {"statuses_while_full": statuses, "commands": report.issued, "outcomes": dict(report.outcomes), "uncertain": len(report.uncertain),
            "commands_after_recovery": len(after), "events": events}


def build_shim(directory: Path) -> Path:
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        raise FaultSkipped("no C compiler (cc or gcc) to build scripts/chaos_clock_shim.c")
    target = directory / "chaos_clock_shim.so"
    done = subprocess.run([compiler, "-shared", "-fPIC", "-O2", "-o", str(target), str(SHIM_SOURCE), "-ldl"], capture_output=True, text=True)
    if done.returncode != 0:
        raise FaultSkipped(f"building the clock shim failed: {done.stderr.strip()[:200]}")
    return target


def _worker_last_seen(fabric: Fabric, name: str) -> float:
    for item in fabric.coordinator.api.workers():
        if item["name"] != name:
            continue
        value = item.get("last_seen")
        if value is None:
            return 0.0
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"worker {name} returned an invalid last_seen timestamp") from exc
            if parsed.tzinfo is None:
                raise ValueError(f"worker {name} returned a last_seen timestamp without a timezone")
            return parsed.timestamp()
        raise ValueError(f"worker {name} returned an unsupported last_seen timestamp")
    return 0.0


def fault_clock_jump(fabric: Fabric, offset_file: Path) -> dict[str, Any]:
    coordinator = fabric.coordinator
    fabric.submit_tasks(10)

    def write_offset(seconds: int) -> None:
        offset_file.write_text(str(seconds))
        time.sleep(0.1)

    def bounce() -> None:  # a reconnect makes the coordinator stamp the worker's last_seen with its (shifted) clock
        for proxy in fabric.proxies.values():
            proxy.reset_all()
        fabric.wait_online()

    results: dict[str, Any] = {}
    real_before = time.time()
    for label, offset in (("forward", 3600), ("backward", -7200), ("restored", 0)):
        write_offset(offset)
        bounce()
        # The worker can be reported online before its reconnect is stamped with the shifted clock, so wait for the stamp.
        deadline = time.monotonic() + 30
        while True:
            shift = _worker_last_seen(fabric, "chaos-w1") - time.time()
            if label == "restored" or abs(shift - offset) < 120 or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        results[label] = {"offset_seconds": offset, "last_seen_shift_seconds": round(shift)}
        if label != "restored":
            expect(abs(shift - offset) < 120, f"the clock shim had no effect on the coordinator (last_seen shifted {shift:.0f}s, expected {offset}s)")
        fabric.submit_tasks(15)
        expect(coordinator.api.healthy() and coordinator.pid is not None, f"the coordinator failed after a clock jump {label}")
    report = fabric.verify()
    events = fabric.assert_events_replicated_exactly()
    results.update({"commands": report.issued, "outcomes": dict(report.outcomes), "events": events, "elapsed_real_seconds": round(time.time() - real_before, 1)})
    return results


def fault_ws_slow_frames(fabric: Fabric) -> dict[str, Any]:
    delay = 0.25
    for proxy in fabric.proxies.values():
        proxy.set_delay(dist_ws_proxy.UP, delay)
        proxy.set_delay(dist_ws_proxy.DOWN, delay)
    accepted_before = sum(proxy.accepted for proxy in fabric.proxies.values())
    fabric.add_events("chaos-w1", 300, "slow")
    started = time.monotonic()
    request_id = fabric.ledger.next_id()
    probe = {"schema_version": 1, "operation": "mission.list", "params": {}, "mission_id": None, "target": "chaos-w1", "request_id": request_id}
    status, body = fabric.coordinator.api.submit("chaos-w1", probe, wait_ms=20000)
    roundtrip = time.monotonic() - started
    expect(status == 200 and body.get("state") == "done", f"a command did not finish over a slow link: {status} {body}")
    expect(roundtrip >= 2 * delay * 0.9, f"round trip {roundtrip:.2f}s is shorter than the injected delay; the delay was not applied")
    fabric.submit_tasks(30, concurrency=6)
    report = fabric.verify()
    events = fabric.assert_events_replicated_exactly()
    reconnects = sum(proxy.accepted for proxy in fabric.proxies.values()) - accepted_before
    return {"delay_seconds_each_way": delay, "roundtrip_seconds": round(roundtrip, 2), "commands": report.issued, "outcomes": dict(report.outcomes),
            "reconnects": reconnects, "events": events}


# FIND-003: the coordinator re-sends an unanswered command after 10 s idle, checked every 5 s; allow for a slow host.
REDELIVERY_SECONDS = 45


def fault_ws_dropped_frames(fabric: Fabric) -> dict[str, Any]:
    name = "chaos-w1"
    proxy: dist_ws_proxy.WsFrameProxy = fabric.proxies[name]
    observed: dict[str, Any] = {}
    node = fabric.nodes[name]

    def stuck_for(request_id: str, seconds: float) -> str | None:
        end = time.monotonic() + seconds
        state = fabric.command_state(request_id)
        while time.monotonic() < end:
            state = fabric.command_state(request_id)
            expect(state != "done", f"{request_id} was reported done although a frame was lost")
            time.sleep(0.5)
        return state

    # 1. A command frame is lost on its way to the worker.
    rule = proxy.drop_next(dist_ws_proxy.DOWN, "command")
    first, request = fabric.ledger.add_task_request(name, fabric.missions[name])
    h.submit_until_accepted(fabric.coordinator.api, first, request, deadline=time.monotonic() + 30)
    h.wait_until(lambda: rule.dropped, 10, message="the command frame to be dropped")
    observed["lost_command_state"] = stuck_for(first.lookup_id, 3.0)
    expect(observed["lost_command_state"] in ("pending", "sent"), f"a lost command is {observed['lost_command_state']}, expected pending or sent")
    expect(node.marker_count(first.marker or "") == 0, "the worker applied a command whose frame was dropped")
    # FIND-003: the coordinator sends the command again on the same connection; no reconnect is needed.
    accepted = proxy.accepted
    h.wait_until(lambda: fabric.command_state(first.lookup_id) == "done", REDELIVERY_SECONDS, message="the lost command to be re-sent and finish without a reconnect")
    expect(proxy.accepted == accepted, "the lost command only finished after a reconnect")
    expect(node.marker_count(first.marker or "") == 1, "the re-sent command was not applied exactly once")
    observed["lost_command_resent_without_reconnect"] = True

    # 2. The worker's result frame is lost on its way to the coordinator: the effect exists, the coordinator does not know yet.
    rule = proxy.drop_next(dist_ws_proxy.UP, "command.result")
    second, request = fabric.ledger.add_task_request(name, fabric.missions[name])
    h.submit_until_accepted(fabric.coordinator.api, second, request, deadline=time.monotonic() + 30)
    h.wait_until(lambda: rule.dropped, 10, message="the result frame to be dropped")
    h.wait_until(lambda: node.marker_count(second.marker or "") == 1, 10, message="the worker to apply the command")
    observed["lost_result_state"] = stuck_for(second.lookup_id, 3.0)
    expect(observed["lost_result_state"] in ("pending", "sent", "acked"), f"a command with a lost result is {observed['lost_result_state']}")
    accepted = proxy.accepted
    h.wait_until(lambda: fabric.command_state(second.lookup_id) == "done", REDELIVERY_SECONDS, message="the command with the lost result to finish without a reconnect")
    expect(proxy.accepted == accepted, "the command with the lost result only finished after a reconnect")
    expect(node.marker_count(second.marker or "") == 1, "redelivery applied the command a second time")
    observed["lost_result_resolved_without_reconnect"] = True

    # 3. An event batch is lost: the next batch fails the cursor check, the coordinator answers events.nack, the worker resends.
    rule = proxy.drop_next(dist_ws_proxy.UP, "events")
    fabric.add_events(name, 30, "dropped-batch")
    h.wait_until(lambda: rule.dropped, 20, message="the event batch to be dropped")
    time.sleep(1.0)
    fabric.add_events(name, 30, "after-gap")
    fabric.assert_events_replicated_exactly()
    observed["nack_recovery_without_reconnect"] = True
    report = fabric.verify()
    observed.update({"dropped": {f"{d}:{t}": n for (d, t), n in proxy.dropped.items()}, "commands": report.issued, "outcomes": dict(report.outcomes)})
    return observed


@dataclass
class SlowLinkSettings:
    """Size of the ``slow-link`` case. The defaults are the pull request variant; ``--slow-link-seconds 1800`` is the full case."""

    seconds: float = 180.0  # how long the worker connection is held under load
    terminal_every: float = 30.0  # seconds between remote terminal opens
    terminal_limit: float = 3.0  # a terminal must show its first screen within this many seconds
    big_read_every: float = 12.0  # seconds between large command results (mission.events, about 450 KB)
    task_every: float = 10.0  # seconds between task.add commands (checked for exactly-once at the end)
    reconnects_allowed: int = 0
    rtt_tolerance: float = 0.25  # the measured ping round trip must be within this share of the profile's


SLOW_LINK = SlowLinkSettings()
CONTROL_PATH = "/api/v1/worker/connect"


def _worker_reconnect_evidence(node: h.WorkerNode) -> dict[str, int]:
    """Connection endings the worker itself recorded: its log lines and its audit entries."""
    try:
        log_lines = sum("worker connection ended" in line for line in node.log_path.read_text(errors="replace").splitlines())
    except OSError:
        log_lines = 0
    audit = node.state / "worker" / "audit.jsonl"
    ended = 0
    for path in (audit.with_name(audit.name + ".1"), audit):
        try:
            ended += sum("connection.ended" in line for line in path.read_text(errors="replace").splitlines())
        except OSError:
            continue
    return {"worker_log_connection_ended": log_lines, "worker_audit_connection_ended": ended}


def _bulk_events(fabric: Fabric, name: str, count: int, size: int) -> None:
    """Fill the worker's event log with ``count`` events of about ``size`` bytes, so a ``mission.events`` read returns a large result."""
    from llm_tools.bridge_store import BridgeStore

    padding = "x" * size
    with BridgeStore(fabric.nodes[name].db_path) as store:
        for index in range(count):
            store.record_runtime_event(fabric.missions[name], "link-probe", {"tag": "bulk", "n": index, "pad": padding})


def slow_link_problems(settings: SlowLinkSettings, profile: dist_ws_proxy.LinkProfile, observed: dict[str, Any]) -> list[str]:
    """The pass criteria of ``slow-link``, applied to what the case measured; each returned line is a failure."""
    problems: list[str] = []
    reconnects = observed["reconnects"]
    for source, value in reconnects.items():
        if value > settings.reconnects_allowed:
            problems.append(f"{source} = {value}: the worker connection did not hold (allowed {settings.reconnects_allowed})")
    terminals = observed["terminals"]
    if terminals["failed"]:
        problems.append(f"{len(terminals['failed'])} terminal(s) did not open: {terminals['failed'][:2]}")
    opened = terminals["first_output_seconds"]
    if not opened:
        problems.append("no terminal was opened")
    elif max(opened) >= settings.terminal_limit:
        problems.append(f"a terminal took {max(opened):.2f}s to show its first screen; the limit is {settings.terminal_limit:g}s")
    if observed["big_reads"]["failed"]:
        problems.append(f"a large command result did not arrive over the slow link: {observed['big_reads']['failed']}")
    if not observed["big_reads"]["count"]:
        problems.append("no large command result was read, so a blocked send could not have been caught")
    # The link must really have been slow and busy; otherwise a pass would prove nothing.
    link = observed["link"]
    rtt = link["ping_round_trip"]
    if rtt.get("count", 0) < 3:
        problems.append("the proxy saw too few ping round trips to confirm the link delay")
    else:
        expected_ms = 1000 * profile.rtt_seconds
        if abs(rtt["p50_ms"] - expected_ms) > settings.rtt_tolerance * expected_ms:
            problems.append(f"measured round trip {rtt['p50_ms']:.0f} ms is not within {settings.rtt_tolerance:.0%} of {expected_ms:.0f} ms")
    for direction, figures in link["bandwidth"].items():
        if figures["busy_mean_bps"] > 1.15 * profile.bandwidth_bits:
            problems.append(f"{direction} carried {figures['busy_mean_bps']:.0f} bit/s on average over busy seconds, above the {profile.bandwidth_bits:.0f} bit/s limit")
    if link["bandwidth"][dist_ws_proxy.UP]["busy_seconds"] < 3:
        problems.append("the worker never kept the link busy for 3 seconds, so a blocked send could not have been caught")
    return problems


def fault_slow_link(fabric: Fabric) -> dict[str, Any]:
    """Hold a worker on a 300 ms RTT, 1 Mbit/s link under load and open terminals on it (DOG-019)."""
    settings = SLOW_LINK
    name = "chaos-w1"
    node = fabric.nodes[name]
    proxy: dist_ws_proxy.WsFrameProxy = fabric.proxies[name]
    shaper = proxy.shaper
    assert shaper is not None
    api = fabric.coordinator.api

    def generation() -> int:
        return next((int(w.get("generation", 0)) for w in api.workers() if w["name"] == name), 0)

    # A background mission has a tmux station, which a remote terminal shows; the fake provider keeps printing.
    station = node.create_mission("slow-bg", mode="background")
    from llm_tools.bridge_store import BridgeStore

    with BridgeStore(node.db_path) as store:
        with store._transaction():
            for index in range(400):
                store.add_task(station, f"slow link backlog task {index + 1}")
    _bulk_events(fabric, name, 600, 300)
    node.start_mission(station)
    h.wait_until(lambda: fabric.events_replicated(name), 300, message="the first event backlog to cross the slow link")
    generation_start = generation()
    accepted_start = proxy.accepted_paths.get(CONTROL_PATH, 0)
    observed: dict[str, Any] = {"seconds": settings.seconds}
    stop = threading.Event()
    lock = threading.Lock()
    # One 450 KB result needs 3.6 s of the 1 Mbit/s uplink on its own, so a terminal opened during one would be slow by the link's
    # arithmetic, not by a defect. Terminal opens and large reads therefore take turns; everything else shares the link with them.
    link_turn = threading.Lock()
    terminals: list[dict[str, Any]] = []
    big_reads: list[dict[str, Any]] = []
    small_rtts: list[float] = []
    problems: list[str] = []

    def reconnects() -> int:
        return max(proxy.accepted_paths.get(CONTROL_PATH, 0) - accepted_start, generation() - generation_start)

    def terminal_loop() -> None:
        while not stop.is_set():
            with link_turn:
                result = h.open_terminal(fabric.coordinator, name, station, limit=30.0)
            with lock:
                terminals.append({"at": round(time.monotonic() - begin, 1), "first_output_s": result.seconds_to_first_output and round(result.seconds_to_first_output, 2),
                                  "status_s": result.seconds_to_status and round(result.seconds_to_status, 2), "error": result.error})
            if stop.wait(settings.terminal_every):
                return

    def big_read_loop() -> None:
        while not stop.wait(settings.big_read_every):
            request = fabric.ledger.read_request(name, fabric.missions[name], "mission.events", {"limit": 500})
            with link_turn:
                started = time.monotonic()
                status, body = api.submit(name, request, wait_ms=30_000)  # the coordinator's longest wait; poll the journal after that
                command_id = body.get("request_id", request["request_id"]) if isinstance(body, dict) else request["request_id"]  # generated id
                while status == 200 and body.get("state") != "done" and time.monotonic() - started < 120 and not stop.is_set():
                    time.sleep(0.5)
                    status, body = api.get_command(command_id)
            with lock:
                big_reads.append({"seconds": round(time.monotonic() - started, 2), "status": status, "state": body.get("state"),
                                  "bytes": len(json.dumps(body.get("result", "")))})

    def small_read_loop() -> None:
        while not stop.wait(5.0):
            started = time.monotonic()
            status, body = api.submit(name, fabric.ledger.read_request(name, None, "mission.list"), wait_ms=30_000)
            if status == 200 and body.get("state") == "done":
                with lock:
                    small_rtts.append(time.monotonic() - started)

    def task_loop() -> None:
        while not stop.wait(settings.task_every):
            item, request = fabric.ledger.add_task_request(name, station)
            h.submit_until_accepted(api, item, request, deadline=time.monotonic() + 120, stop=stop)

    begin = time.monotonic()
    threads = [threading.Thread(target=target, daemon=True, name=target.__name__) for target in (terminal_loop, big_read_loop, small_read_loop, task_loop)]
    for thread in threads:
        thread.start()
    try:
        while time.monotonic() - begin < settings.seconds:
            time.sleep(1.0)
            if reconnects() > settings.reconnects_allowed:
                problems.append(f"the worker reconnected {reconnects()} time(s) after {time.monotonic() - begin:.0f}s; the run was stopped early")
                break
    finally:
        stop.set()
        for thread in threads:
            thread.join(120)
    observed["held_seconds"] = round(time.monotonic() - begin, 1)
    # Evidence from three places: the proxy's accepted upgrades, the coordinator's generation counter, and the worker's own record.
    evidence = {"proxy_control_connections": proxy.accepted_paths.get(CONTROL_PATH, 0) - accepted_start, "coordinator_generation_increase": generation() - generation_start,
                **_worker_reconnect_evidence(node)}
    observed["reconnects"] = evidence
    observed["proxy_connections_by_path"] = dict(proxy.accepted_paths)
    opened = [item["first_output_s"] for item in terminals if item["first_output_s"] is not None]
    observed["terminals"] = {"opens": len(terminals), "first_output_seconds": opened, "slowest": max(opened, default=None), "failed": [item for item in terminals if item["first_output_s"] is None]}
    observed["big_reads"] = {"count": len(big_reads), "slowest_seconds": max((item["seconds"] for item in big_reads), default=None),
                             "result_bytes": max((item["bytes"] for item in big_reads), default=0), "failed": [item for item in big_reads if item["state"] != "done"][:3]}
    observed["small_read_round_trip_ms"] = {"count": len(small_rtts), "median": round(1000 * sorted(small_rtts)[len(small_rtts) // 2]) if small_rtts else None,
                                            "max": round(1000 * max(small_rtts)) if small_rtts else None}
    link = shaper.stats()
    observed["link"] = link
    problems += slow_link_problems(settings, shaper.profile, observed)
    if problems:
        failure = Expectation("; ".join(problems))
        failure.observed = observed
        raise failure
    fabric.submit_tasks(5, concurrency=2)
    report = fabric.verify(settle=240.0)
    observed["events"] = fabric.assert_events_replicated_exactly(timeout=300.0, unreplicated_kinds=("controller-heartbeat", "capacity-refresh"))
    observed["commands"] = report.issued
    observed["outcomes"] = dict(report.outcomes)
    return observed


def _occurrences(data: bytes | bytearray, needle: bytes) -> list[int]:
    found, start = [], 0
    while (position := data.find(needle, start)) >= 0:
        found.append(position)
        start = position + 1
    return found


def fault_db_corrupt_page(fabric: Fabric) -> dict[str, Any]:
    coordinator = fabric.coordinator
    fabric.submit_tasks(40)
    fabric.assert_events_replicated_exactly()
    for node in fabric.nodes.values():
        node.stop()  # no worker writes while the database is replaced
    backup = fabric.base / "backup.sqlite3"
    coordinator.run("backup", "--output", str(backup))
    coordinator.stop()
    # Destroy the b-tree header of the page that stores one command row (the file is closed, so the WAL was checkpointed into it).
    page_size = 4096
    data = bytearray(coordinator.db_path.read_bytes())
    victim = fabric.ledger.mutating()[0]
    needle = b"marker:" + victim.request_id.encode()
    pages = sorted({position // page_size for position in _occurrences(data, needle)})
    expect(pages, "the marker of a stored command was not found in the database file")
    for page in pages:  # the command may also appear in audit or event rows: damage every page that holds it
        data[page * page_size: page * page_size + 8] = b"\xff" * 8
    page = pages[0]
    coordinator.db_path.write_bytes(bytes(data))
    for suffix in ("-wal", "-shm"):
        Path(f"{coordinator.db_path}{suffix}").unlink(missing_ok=True)
    check = subprocess.run([sys.executable, "-c", "import sqlite3,sys\nc=sqlite3.connect(sys.argv[1])\nprint(c.execute('PRAGMA integrity_check').fetchone()[0])", str(coordinator.db_path)],
                           capture_output=True, text=True, env=h.base_environment())
    expect(check.stdout.strip() != "ok", f"the damaged file still passes integrity_check ({check.stdout.strip()!r} {check.stderr.strip()[:100]})")
    observed: dict[str, Any] = {"corrupted_pages": [number + 1 for number in pages]}
    process = subprocess.Popen([str(coordinator.binary), "serve", "--data-dir", str(coordinator.data)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, text=True, start_new_session=True, env=h.base_environment())
    try:
        code = process.wait(timeout=20)
        output = (process.stdout.read() if process.stdout else "")[-4000:]
        observed.update({"start_result": "refused", "exit_code": code, "message": output.strip().splitlines()[-1] if output.strip() else ""})
        expect(code != 0, "the coordinator started on a corrupt database and exited with status 0")
        expect("integrity" in output and "restore" in output, f"the refusal does not name the integrity failure and the restore step: {output.strip()[-300:]!r}")
    except subprocess.TimeoutExpired:
        # FIND-002: serving from a corrupt database, even with errors on some requests, is a failure.
        coordinator.process = process
        try:
            coordinator.wait_healthy(10)
        except RuntimeError:
            pass
        observed.update({"start_result": "serving", "healthz_while_corrupt": coordinator.api.healthy()})
        coordinator.stop()
        raise Expectation("the coordinator kept running on a database that fails quick_check; it must refuse to start and name the restore step")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout:
            process.stdout.close()
    # The documented recovery: restore the backup. Workers then replay anything the backup lacks.
    coordinator.run("restore", "--input", str(backup))
    coordinator.start()
    for node in fabric.nodes.values():
        node.start()
    fabric.wait_online()
    report = fabric.verify()
    events = fabric.assert_events_replicated_exactly()
    observed.update({"restored_commands": report.issued, "outcomes": dict(report.outcomes), "events": events})
    return observed


@dataclass(frozen=True)
class Fault:
    id: str
    title: str
    expected: str
    link: str
    run: Callable[..., dict[str, Any]]
    workers: int = 2
    needs: str = ""
    fabric: dict[str, Any] = field(default_factory=dict)  # extra Fabric settings (provider mix, link profile)


FAULTS: list[Fault] = [
    Fault("coordinator-restart", "Coordinator restarted (SIGTERM) while commands are being delivered",
          "No command is lost or applied twice. Submissions refused during the outage are retried under the same request ID and are accepted afterwards. "
          "Both workers reconnect without a restart and the journal redelivers unfinished commands. Worker events replicate exactly.",
          "tcp", lambda fabric: fault_coordinator_restart(fabric, graceful=True)),
    Fault("coordinator-kill9", "Coordinator killed (SIGKILL) while commands are being delivered",
          "As coordinator-restart. A command whose result was never recorded is redelivered; the worker answers from its stored outcome, so the effect "
          "exists once. An outcome that cannot be confirmed is reported as uncertain, never as applied without an effect.",
          "tcp", lambda fabric: fault_coordinator_restart(fabric, graceful=False)),
    Fault("worker-partition", "Worker network partition and reconnect with replay",
          "The coordinator marks the worker offline and its missions stale within 30 s and keeps answering. Commands for it stay pending or sent (never done). "
          "After the link returns the worker reconnects by itself, queued commands run once, and the events it produced offline replicate exactly.",
          "tcp", fault_worker_partition),
    Fault("disk-full", "Coordinator data volume full",
          "The coordinator process survives and keeps answering health checks. A write that cannot be stored is refused (HTTP 500/503) or fails at the transport; "
          "a command answered with 2xx is durable. When space returns, with no restart, refused commands can be retried under their ID and run once, "
          "workers are online, and events replicate exactly.",
          "tcp", fault_disk_full),
    Fault("clock-jump", "Coordinator wall clock jumps forward one hour, back two hours, then to real time",
          "The coordinator stays up and keeps its worker connections (liveness uses monotonic time). No command is lost or applied twice, event ordering by id "
          "is intact, and the stamps the coordinator writes follow its shifted clock.",
          "tcp", fault_clock_jump, needs="clock-shim"),
    Fault("ws-slow-frames", "Slow WebSocket frames (250 ms in each direction)",
          "Commands finish with a round trip of at least the injected delay, nothing is lost or duplicated, events replicate exactly, and the worker does not reconnect.",
          "frames", fault_ws_slow_frames),
    Fault("ws-dropped-frames", "Dropped WebSocket frames (command, command.result, events)",
          "A lost command or result frame leaves the command unfinished (pending, sent or acked), never done, until the connection is renewed; then it finishes and "
          "applies once. A lost events batch is detected by the next batch (events.nack) and resent without a reconnect.",
          "frames", fault_ws_dropped_frames),
    Fault("slow-link", "Slow link: 300 ms round trip with jitter and 1 Mbit/s (DOG-019)",
          "A worker behind the shaped link keeps its single connection for the whole run with zero reconnects (coordinator generation, proxy and worker records agree), "
          "remote terminals show their first screen within 3 s, large command results of about 450 KB arrive although they take seconds to cross the link, "
          "the measured round trip matches the profile, and nothing is lost or applied twice.",
          "slow", fault_slow_link, workers=1, fabric={"mix": h.ProviderMix(100, 0, 0, 0), "node_env": {"SOAK_PROVIDER_LINES": "30"}}),
    Fault("db-corrupt-page", "Corrupt page in the coordinator database",
          "The coordinator never serves a command row from the corrupt page as intact: it refuses to start (non-zero exit) or answers the affected request with an "
          "error. Restoring the backup (the documented procedure) brings it back, the workers reconnect, and no command or event is lost.",
          "direct", fault_db_corrupt_page),
]


@dataclass
class FaultResult:
    id: str
    title: str
    expected: str
    status: str  # "pass", "fail" or "skip"
    seconds: float
    observed: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


def run_fault(fault: Fault, binary: Path, base: Path) -> FaultResult:
    started = time.monotonic()
    fabric: Fabric | None = None
    try:
        extra_env: dict[str, str] = {}
        offset_file = base / "clock-offset"
        if fault.needs == "clock-shim":
            offset_file.write_text("0")
            extra_env = {"LD_PRELOAD": str(build_shim(base)), "CHAOS_CLOCK_OFFSET_FILE": str(offset_file)}
        fabric = Fabric(base, binary, workers=fault.workers, link=fault.link, coordinator_env=extra_env, ignore_sigxfsz=fault.id == "disk-full", **fault.fabric).build()
        observed = fault.run(fabric, offset_file) if fault.needs == "clock-shim" else fault.run(fabric)
        return FaultResult(fault.id, fault.title, fault.expected, "pass", time.monotonic() - started, observed)
    except FaultSkipped as exc:
        return FaultResult(fault.id, fault.title, fault.expected, "skip", time.monotonic() - started, reason=str(exc))
    except (Expectation, AssertionError, TimeoutError, RuntimeError) as exc:
        tail = fabric.coordinator.log_tail(8) if fabric else ""
        kept = getattr(exc, "observed", None) or {}
        return FaultResult(fault.id, fault.title, fault.expected, "fail", time.monotonic() - started, {**kept, "coordinator_log_tail": tail},
                           reason=f"{type(exc).__name__}: {exc}")
    finally:
        if fabric is not None:
            fabric.close()


# --------------------------------------------------------------------------------------------
# Phase B: faults that need coordinator or protocol features that are not on this branch
# --------------------------------------------------------------------------------------------

PHASE_B: list[dict[str, str]] = [
    {"id": "clock-jump-native", "todo": "TODO(phase B): run clock-jump without the LD_PRELOAD shim once the coordinator reads its wall clock through a test "
     "override (expected: environment variable BRIDGE_COORDINATOR_CLOCK_OFFSET_SECS, re-read on every call), so the musl container build is covered too."},
    {"id": "stale-journal-after-restore", "todo": "TODO(phase B): after PR #31 merges, a restored backup lacks commands issued after it was taken; assert the worker's "
     "stored outcomes are reconciled into the journal (expected endpoint: GET /api/v1/commands?worker=NAME&state=unfinished) instead of staying unknown."},
]


def render_summary(results: list[FaultResult]) -> str:
    lines = ["", "Chaos summary", "============="]
    for item in results:
        lines.append(f"  {item.status.upper():5} {item.id} ({item.seconds:.0f}s) {item.title}")
        if item.status != "pass":
            lines.append(f"        {item.reason}")
        elif item.observed:
            lines.append(f"        observed: {json.dumps(item.observed, default=str)[:400]}")
    for entry in PHASE_B:
        lines.append(f"  TODO  {entry['id']}: {entry['todo']}")
    failed = [item for item in results if item.status == "fail"]
    lines.append("RESULT: " + ("FAIL" if failed else "PASS") + f" ({sum(item.status == 'pass' for item in results)} passed, {len(failed)} failed, "
                 f"{sum(item.status == 'skip' for item in results)} skipped)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--coordinator-bin")
    parser.add_argument("--build", action="store_true", help="run cargo build --release when no binary is found")
    parser.add_argument("--fault", action="append", default=[], help="run only this fault (repeatable); see --list")
    parser.add_argument("--list", action="store_true", help="list the faults and their expected outcomes")
    parser.add_argument("--report", type=Path, help="JSON report path (default: chaos-report.json in the current directory)")
    parser.add_argument("--keep", action="store_true", help="keep the run directories")
    parser.add_argument("--slow-link-seconds", type=float, default=SLOW_LINK.seconds,
                        help=f"how long the slow-link case holds the worker connection under load (default: {SLOW_LINK.seconds:g}; 1800 is the full case)")
    parser.add_argument("--allow-skips", action="store_true", help="exit 0 although a fault was skipped (a skip is a failure by default)")
    args = parser.parse_args(argv)
    if args.list:
        for fault in FAULTS:
            print(f"{fault.id}\n  {fault.title}\n  expected: {fault.expected}\n")
        for entry in PHASE_B:
            print(f"{entry['id']}\n  {entry['todo']}\n")
        return 0
    SLOW_LINK.seconds = args.slow_link_seconds
    known = {fault.id for fault in FAULTS}
    unknown = [name for name in args.fault if name not in known]
    if unknown:
        print(f"bridge_chaos: unknown fault {unknown}; known: {', '.join(sorted(known))}", file=sys.stderr)
        return 2
    binary = h.find_coordinator_binary(args.coordinator_bin, build=args.build)
    if binary is None:
        print("bridge_chaos: no bridge-coordinator binary; build it (cargo build --release --manifest-path coordinator/Cargo.toml), pass --coordinator-bin or --build", file=sys.stderr)
        return EXIT_NO_BINARY
    results = []
    for fault in FAULTS:
        if args.fault and fault.id not in args.fault:
            continue
        base = h.short_temp_dir(f"chaos-{fault.id[:12]}-")
        print(f"[{time.strftime('%H:%M:%S')}] {fault.id}: {fault.title}", flush=True)
        result = run_fault(fault, binary, base)
        print(f"[{time.strftime('%H:%M:%S')}] {fault.id}: {result.status} in {result.seconds:.0f}s {result.reason}", flush=True)
        results.append(result)
        if result.status == "pass" and not args.keep:
            shutil.rmtree(base, ignore_errors=True)
        else:
            print(f"  run directory kept: {base}")
    report = {"tool": "bridge_chaos", "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "binary": str(binary),
              "faults": [vars(item) for item in results], "phase_b": PHASE_B,
              "passed": all(item.status == "pass" or (item.status == "skip" and args.allow_skips) for item in results)}
    path = args.report or Path("chaos-report.json")
    path.write_text(json.dumps(report, indent=1, default=str))
    print(render_summary(results))
    print(f"report: {path}")
    return 0 if report["passed"] else EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
