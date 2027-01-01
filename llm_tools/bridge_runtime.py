"""Bridge mission controller and the thin hooks into Ralph Robin."""

from __future__ import annotations

import json
import hashlib
import os
import secrets
import select
import signal
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import common
from .fileio import read_proc_text
from .common import LAUNCH_REFUSED_STATUS, python_module_argv, rooted_module_argv, scrubbed_environment
from .bridge_notify import Notifier, start_for_controller
from .bridge_notify import load as load_notify_config
from .bridge_sockets import (  # noqa: F401  (re-exported; defined where mission list can use them without loading this module)
    _RUN_USER_ROOT,
    _TMP_ROOT,
    _cache_runtime_dir,
    _private_owned_directory,
    _short_enough,
    _socket_candidate_dirs,
    _tmp_fallback_dirs,
    _trusted_tmp_directory,
    mission_socket_path,
)
from .bridge_store import BridgeStore, MissionLock, TransitionError, default_state_dir, store_path
from .bridge_states import (
    ACTIVE_OPERATION_STATUSES,
    CONTROLLED_MISSION_STATUSES, ENDED_MISSION_STATUSES, FINISHED_MISSION_STATUSES, HALTED_MISSION_STATUSES,
    OPERATOR_DECLINED_EXIT_CODE, STATION_CLOSING_MISSION_STATUSES,
)
from . import bridge_task_notice
from .bridge_limit_watch import END, GONE, LimitWatch
from .bridge_refresh import CapacityRefreshWorker, ProgressCounter
from .bridge_progress import repository_checkpoint
from .bridge_review import recorded_change
from .bridge_sessions import (
    NativeSessionIdentity,
    boot_id,
    child_pids,
    confirm_restored,
    codex_owned_argv,
    DB_SESSION_PROVIDERS,
    discover_new_db_session,
    discover_owned_codex_session,
    new_session_argv,
    provider_session_metadata,
    resume_argv,
)
from .terminal import DeadStationError, TerminalHandle, TmuxTerminalBackend

if TYPE_CHECKING:
    from .scheduler import ReachedLimit


def __getattr__(name: str) -> Any:
    # ``ralph_robin`` (and the scheduler behind it) is only needed by the controller; importing it here would
    # slow every command that merely locates a station socket. It stays readable as ``bridge_runtime.ralph_robin``.
    if name == "ralph_robin":
        from . import ralph_robin

        globals()[name] = ralph_robin
        return ralph_robin
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


NATIVE_COMPLETION_NOTE = (
    "When the task is complete, summarise what you did and ask the operator to exit this CLI "
    "(for example /exit) so Bridge can verify the work."
)
_CHECKPOINT_LIMIT = 12000
IDLE_POLL_SECONDS = 0.5  # first poll interval while no task can run
IDLE_POLL_MAX_SECONDS = 4.0  # the interval doubles up to this while nothing changes
_EVENT_LINE_LIMIT = 300


def _compact(value: Any, limit: int = _EVENT_LINE_LIMIT) -> str:
    """One bounded line for a scalar or nested value."""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _format_acceptance(acceptance: Any) -> str:
    """Acceptance criteria as a numbered list, or ``none recorded``."""
    items = acceptance if isinstance(acceptance, (list, tuple)) else ([acceptance] if acceptance else [])
    lines = [f"{number}. {_compact(item, 1000)}" for number, item in enumerate(items, 1) if item not in (None, "")]
    return "\n".join(lines) or "none recorded"


def _event_summary(data: Any) -> str:
    if isinstance(data, dict):
        if isinstance(data.get("summary"), str) and data["summary"].strip():
            others = {key: value for key, value in data.items() if key != "summary" and value not in (None, "")}
            extra = ", ".join(f"{key}={_compact(value, 80)}" for key, value in others.items())
            return _compact(data["summary"]) + (f" ({extra})" if extra else "")
        return ", ".join(f"{key}={_compact(value, 80)}" for key, value in data.items() if value not in (None, "")) or "no details"
    return _compact(data) if data not in (None, "") else "no details"


def _format_checkpoint(checkpoint: dict[str, Any]) -> str:
    """Readable, deterministic, bounded text for the durable checkpoint."""
    lines = [
        f"restoration: {checkpoint.get('restoration')}",
        f"task revision: {checkpoint.get('task_revision')}",
    ]
    evidence = checkpoint.get("evidence")
    if isinstance(evidence, (list, tuple)):
        evidence_lines = [_compact(item) for item in evidence if item not in (None, "")]
    else:
        evidence_lines = [_compact(evidence)] if evidence not in (None, "", {}, []) else []
    if evidence_lines:
        lines.append("evidence:")
        lines.extend(f"- {line}" for line in evidence_lines)
    else:
        lines.append("evidence: none recorded")
    operations = checkpoint.get("operations") or []
    lines.append("operations (newest first):" if operations else "operations: none")
    for operation in operations:
        fields = (("station", "station"), ("route", "route_id"), ("model", "model"), ("status", "status"), ("exit", "exit_code"), ("logs", "logs_path"))
        detail = ", ".join(f"{label} {_compact(operation[key], 200)}" for label, key in fields if operation.get(key) not in (None, ""))
        lines.append(f"- operation {operation.get('id')}: {detail or 'no details'}")
    events = checkpoint.get("recent_events") or []
    lines.append("recent events (oldest first):" if events else "recent events: none")
    for event in events:
        lines.append(f"- {event.get('kind')}: {_event_summary(event.get('data'))} (event {event.get('id')}, {event.get('at')})")
    return "\n".join(lines)[:_CHECKPOINT_LIMIT]


CLI_VERSION_TTL_SECONDS = 3600.0


# Decision reasons that say only that the usage could not be read. Every other reason is a fact
# about the provider (not signed in, not installed, a recorded block), so it is not in this list.
UNKNOWN_USAGE_REASONS = frozenset({
    "unavailable", "inconclusive-usage", "stale-usage", "no-local-data", "no local data", "unknown", "refresh-pending",
    "reader-error", "capture-error", "format-changed", "timeout", "network-error", "quota-error",
})


class BridgeMissionHooks:
    """Translate durable Bridge task boundaries into the existing Ralph loop."""

    def __init__(
        self,
        mission_id: str,
        *,
        handle: TerminalHandle | None,
        headless: bool,
        native_tui: bool = False,
        max_provider_failures: int = 8,
        controller_logs: Path,
    ) -> None:
        self.mission_id = mission_id
        self.handle = handle
        self.headless = headless
        self.native_tui = native_tui
        self.max_provider_failures = max(1, int(max_provider_failures))
        self.controller_logs = controller_logs
        self._store: BridgeStore | None = None
        self.progress = ProgressCounter()  # ticked by the main loop; the heartbeat reports it (INT-016)
        self._iteration = 0
        self._last_selected_station = ""
        self._session_restore_expectations: dict[str, NativeSessionIdentity] = {}
        self._session_baselines: dict[str, dict[str, int]] = {}
        self._session_started_ns: dict[str, int] = {}
        self._session_candidates: dict[str, NativeSessionIdentity] = {}
        self._session_providers: dict[str, str] = {}
        self._session_cwds: dict[str, str] = {}
        self._codex_owned_operations: set[str] = set()
        self._db_session_seen: dict[str, NativeSessionIdentity] = {}  # session seen during a Kilo/OpenCode run, confirmed again at its end
        self._db_session_operations: dict[str, float] = {}  # Kilo/OpenCode runs awaiting their session row -> next look
        self._codex_observe_schedule: dict[str, tuple[int, float]] = {}  # operation -> (backoff step or -1 once found, next look)
        # The (providers, routes) pair the running Ralph loop currently uses.
        self.applied_rotation: tuple[str, str] | None = None
        # Set by a controller, which only an operator command starts: the first launch does not wait for usage data.
        self.operator_start = False
        self._waiting_message = ""
        self._hold_message = ""
        self._hold_message_tried = 0.0
        self._suspend_block_reason = ""
        self._pending_wake_cycle_id: str | None = None
        # Native usage-limit watch: operation -> its notice, compared with the usage data.
        self._usage_limited: dict[str, ReachedLimit] = {}
        self._limit_watch: tuple[str, LimitWatch] | None = None
        self._limit_next_look = 0.0
        # Task notices (DOG-017): the delivery state of the operation that runs now.
        self._notice_deliveries: dict[str, bridge_task_notice.TaskNoticeDelivery] = {}
        self._notice_next_look = 0.0
        self._cli_versions: dict[str, tuple[float, str]] = {}  # provider -> (monotonic time read, version)
        self._clock: Callable[[], float] = time.monotonic

    def bind(self, store: BridgeStore) -> None:
        self._store = store

    @staticmethod
    def _selection_projection(selection: dict[str, Any]) -> dict[str, Any]:
        from .bridge_refresh import _safe_decision

        return _safe_decision(selection)

    def _sample_spend(self, selection: dict[str, Any]) -> None:
        """At each provider selection: turn the rotation providers' reported spend into ``provider-spend`` events (best effort)."""
        try:
            from . import bridge_budget

            mission = self.store.get_mission(self.mission_id)
            if "spend" in bridge_budget.budget_of(mission.get("config")):
                bridge_budget.sample_spend(self.store, mission, selection)
        except Exception:  # noqa: BLE001 - a spend reading must never stop provider selection
            pass

    def _cli_version(self, provider: str) -> str:
        """The provider CLI version recorded with each selection (PROV-011); read at most once an hour per provider, since CLIs self-update."""
        now = self._clock()
        seen = self._cli_versions.get(provider)
        if seen is None or now - seen[0] >= CLI_VERSION_TTL_SECONDS:
            from . import bridge_capabilities

            seen = (now, bridge_capabilities.provider_version_record(provider)["cli_version"])
            self._cli_versions[provider] = seen
        return seen[1]

    def on_selection(self, selection: dict[str, Any]) -> None:
        self._sample_spend(selection)
        projection = self._selection_projection(selection)
        if projection.get("provider"):
            projection["cli_version"] = self._cli_version(str(projection["provider"]))
        station = projection["route"] or projection["provider"]
        if self._last_selected_station and station and station != self._last_selected_station:
            self.store.record_runtime_event(self.mission_id, "station-handoff", {
                "from": self._last_selected_station,
                "to": station,
                "provider": projection["provider"],
                "route": projection["route"],
                "reason": projection["rotation_reason"],
            })
        self.store.record_runtime_event(self.mission_id, "provider-selection", projection)
        if station:
            self._last_selected_station = station

    _wait_baseline: tuple[Any, ...] | None = None

    def _wait_signature(self) -> tuple[Any, ...]:
        """What an operator can change during a capacity wait: the rotation, its blocks and the runnable tasks."""
        config = self.store.get_mission(self.mission_id)["config"]
        ready = tuple(self.store.runnable_task_ids(self.mission_id, limit=50))  # read-only: a wait must not promote tasks or write
        from .local_blocks import provider_blocks

        return (str(config.get("providers", "")), str(config.get("routes", "")), ready, tuple(block["name"] for block in provider_blocks(config)))

    def on_wait(self, selection: dict[str, Any], target_epoch: int | None) -> None:
        from . import bridge_group_store

        bridge_group_store.give_up_turn(self.store, self.mission_id)  # waiting for capacity is not waiting for a place
        self.operator_start = False  # a launch after a wait is an unattended one
        self._wait_baseline = self._wait_signature()
        projection = self._selection_projection(selection)
        data = {
            "target_epoch": target_epoch,
            "all_rate_limited": projection["all_rate_limited"],
            "reason": projection["decision"].get("reason", projection["rotation_reason"]),
            "decisions": projection["decisions"],
        }
        if data["reason"] == "failure-backoff" and target_epoch is not None:
            last = self.store.db.execute(
                "SELECT station,exit_code FROM operations INDEXED BY operations_mission_history WHERE mission_id=? ORDER BY rowid DESC LIMIT 1", (self.mission_id,)
            ).fetchone()
            if last is not None and last["exit_code"]:
                data["failed"] = {"provider": str(last["station"]), "exit_code": int(last["exit_code"]), "retry_epoch": int(target_epoch)}
        self.store.record_runtime_event(self.mission_id, "provider-wait", data)
        self._show_waiting_message(data)

    def _show_waiting_message(self, wait_data: dict[str, Any]) -> None:
        """Tell the operator why an idle native provider pane stays empty.

        Only a pane with nothing in it is written to; a live provider, or the
        output of a previous provider, is never replaced. The scheduler
        respawns the pane when a provider launches, which removes the message.
        """
        if self.handle is None or not self.native_tui:
            return
        from .bridge_monitor import waiting_from_wait, waiting_message

        now = time.time()
        message = waiting_message(waiting_from_wait(wait_data, now), now)
        if message == self._waiting_message:
            return
        try:
            if TmuxTerminalBackend().show_provider_message(self.handle, message):
                self._waiting_message = message
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass  # the message is a courtesy; the wait itself must continue

    def _show_review_hold(self, hold: dict[str, Any]) -> None:
        """Tell the operator, in the provider pane, which task waits for their decision."""
        if self.handle is None or not self.native_tui:
            return
        message = f"Task {hold['task_ordinal']} ready for review · Ctrl-] B then /approve"
        now = time.monotonic()
        if message == self._hold_message or now - self._hold_message_tried < 5.0:
            return
        self._hold_message_tried = now
        try:
            # Only an empty provider pane takes the placeholder text; a pane that
            # still holds the finished provider's output is left alone (see
            # ``_publish_review_hint`` for its footer).
            if TmuxTerminalBackend().show_provider_message(self.handle, message):
                self._hold_message = message
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass  # a courtesy message; the hold itself must continue

    def _publish_review_hint(self, mission: dict[str, Any], task_id: int) -> None:
        """Prepare the footer tmux prints in the provider pane when this run exits cleanly.

        tmux formats that footer once, when the pane's process dies, so the text
        has to be in place before the provider is launched. A clean exit moves
        the task to review, so the hint names it; it is left out when a
        configured verifier may complete the task, or when the mission starts
        the next task without waiting.
        """
        if self.handle is None or not self.native_tui:
            return
        config = mission["config"]
        text = ""
        if not self.store.auto_continue_default(config) and not (config.get("verifier") or {}).get("argv"):
            ordinal = self.store.get_task(task_id)["ordinal"]
            text = f"Task {ordinal} ready for review · Ctrl-] B then /approve"
        try:
            TmuxTerminalBackend().set_review_hint(self.handle, text)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass  # a courtesy footer; the launch must continue

    def rotation_update(self) -> tuple[str, str] | None:
        """The saved rotation when it differs from the one the loop is using."""
        config = self.store.get_mission(self.mission_id)["config"]
        saved = (str(config.get("providers", "")), str(config.get("routes", "")))
        if self.applied_rotation is None or saved == self.applied_rotation:
            return None
        return saved

    def rotation_applied(self, rotation: tuple[str, str], error: str) -> None:
        """Record whether the loop switched to a changed rotation."""
        self.applied_rotation = rotation
        kind = "rotation-rejected" if error else "rotation-applied"
        self.store.record_runtime_event(self.mission_id, kind, {"providers": rotation[0], "routes": rotation[1], "error": error})

    @property
    def store(self) -> BridgeStore:
        if self._store is None:
            raise RuntimeError("Bridge hooks are not bound to a store")
        return self._store

    def before_iteration(self) -> dict[str, Any]:
        idle_delay = IDLE_POLL_SECONDS
        idle_state: tuple[Any, ...] | None = None
        while True:
            self.progress.tick()
            self._apply_pending_boundary_requests()
            mission = self.store.get_mission(self.mission_id)
            status = mission["status"]
            if status in {"STOPPING", "STOPPED", "CANCELLED", "COMPLETED", "FAILED"}:
                return {"action": "stop", "reason": f"mission {status.lower()}", "exit_code": 0}
            if status == "PAUSED":
                time.sleep(0.5)
                continue

            if mission["config"].get("hold_reason"):
                # The operator resumed a mission that Bridge held (budget, commit or push). The budget is checked
                # again before the next run, so a limit that is still reached holds the mission again.
                self.store.set_mission_config_values(self.mission_id, {"hold_reason": "", "hold_detail": ""}, event_kind="mission-hold-released")
                from .bridge_publish import retry_pending

                # A commit or push that failed is redone for its own task before the next task starts.
                if not retry_pending(self.store, self.store.get_mission(self.mission_id)):
                    continue
            hold = self.store.sync_review_hold_events(self.mission_id)
            from . import bridge_group_store

            if hold is not None:
                bridge_group_store.give_up_turn(self.store, self.mission_id)
                # A native operator is at the station: do not start the next
                # task (and its paid run) until they decide on the reviewed one.
                self._show_review_hold(hold)
                time.sleep(0.5)
                continue
            self._hold_message = ""

            # A read-only look first: an idle controller must not take the write lock every poll.
            tasks = self.store.ready_tasks(self.mission_id, limit=1) if self.store.runnable_task_ids(self.mission_id, limit=1) else []
            if not tasks:
                bridge_group_store.give_up_turn(self.store, self.mission_id)  # nothing to run, so nobody queues behind it
            if tasks:
                self._operator_wait_state = None
                self._wait_baseline = None  # a wait that ended is over; scheduler waits must not compare against it
                task = tasks[0]
                from . import bridge_budget

                if mission["config"].get("pr_watch_since"):
                    from .bridge_github import end_watch

                    end_watch(self.store, mission)
                if bridge_budget.hold_if_reached(self.store, mission) is not None:
                    continue  # held as budget-exhausted; the PAUSED branch waits for the operator
                current = self.store.begin_iteration(int(task["id"]))
                self._iteration += 1
                history = self.store.recent_task_history(self.mission_id, int(current["id"]))
                operations = self.store.db.execute(
                    "SELECT id,station,route_id,model,status,exit_code,logs_path FROM operations INDEXED BY operations_task_history WHERE task_id=? ORDER BY rowid DESC LIMIT 10",
                    (current["id"],),
                ).fetchall()
                checkpoint = {
                    "restoration": "RECONSTRUCTED",
                    "task_revision": int(current["revision"]),
                    "evidence": current["evidence"],
                    "operations": [dict(row) for row in operations],
                    "recent_events": [
                        {"id": int(row["id"]), "kind": row["kind"], "data": json.loads(row["data_json"]), "at": row["created_at"]}
                        for row in reversed(history)
                    ],
                }
                rejection = self.store.latest_rejection_reason(self.mission_id, int(current["id"]))
                rejection_text = (
                    f"Previous attempt was rejected by the operator: {rejection}\n"
                    "Address this feedback in this attempt before finishing.\n\n"
                    if rejection
                    else ""
                )
                task_content = (
                    "Same as the mission objective above."
                    if current["prompt"] == mission["objective"] else current["prompt"]
                )
                prompt = (
                    "LLM Bridge mission context. Provider session continuity is RECONSTRUCTED from durable state; "
                    "this is not an exact native conversation restore.\n\n"
                    f"Mission objective:\n{mission['objective']}\n\n"
                    f"Task {current['ordinal']} ({current['title']}), revision {current['revision']}:\n{task_content}\n\n"
                    f"Acceptance criteria:\n{_format_acceptance(current['acceptance'])}\n\n"
                    f"{rejection_text}"
                    f"Durable checkpoint (latest bounded history):\n{_format_checkpoint(checkpoint)}\n\n"
                    "Continue from this state. Do not claim work from an earlier provider session unless supported by the evidence above."
                )
                from .bridge_publish import policy_prompt

                policy_text = policy_prompt(mission["config"]).strip()
                if policy_text:
                    prompt += "\n\n" + policy_text
                if self.native_tui and not self.headless:
                    prompt += f" {NATIVE_COMPLETION_NOTE}"
                return {
                    "action": "run",
                    "task_id": int(current["id"]),
                    "revision": int(current["revision"]),
                    "prompt": prompt,
                    "source_content_bytes": len(mission["objective"].encode("utf-8")) + (
                        0 if current["prompt"] == mission["objective"] else len(current["prompt"].encode("utf-8"))
                    ),
                    "task_title": str(current["title"]),
                    "iteration": self._iteration,
                }

            counts = {
                row["status"]: int(row["n"])
                for row in self.store.db.execute(
                    "SELECT status,COUNT(*) AS n FROM tasks WHERE mission_id=? "
                    "AND (origin!='agent-proposal' OR proposal_status='ACCEPTED') GROUP BY status",
                    (self.mission_id,),
                )
            }
            total = sum(counts.values())
            completed, cancelled = counts.get("COMPLETED", 0), counts.get("CANCELLED", 0)
            if completed and completed + cancelled == total:
                if self._pr_loop is None:
                    from .bridge_github import PullRequestLoop

                    self._pr_loop = PullRequestLoop()
                step = self._pr_loop.step(self.store, mission)
                if step == "again":
                    continue  # held (push or pull request failed, feedback limit) or a feedback task was added
                if step == "wait":  # watching the pull request: the mission stays RUNNING
                    time.sleep(IDLE_POLL_SECONDS if self._pr_loop.in_flight() else IDLE_POLL_MAX_SECONDS)
                    continue
                self.store.set_mission_status(self.mission_id, "COMPLETED")
                return {"action": "stop", "reason": "all tasks verified", "exit_code": 0}
            if total and cancelled == total:
                self.store.set_mission_status(self.mission_id, "STOPPED")
                return {"action": "stop", "reason": "every task was cancelled", "exit_code": 0}
            # No task can run and the mission is not finished: an operator action (approve,
            # retry, start, add a task) is the only thing that changes that. Say so once per
            # distinct state, and poll less often the longer nothing changes.
            state = self._record_operator_wait(counts)
            idle_delay = IDLE_POLL_SECONDS if state != idle_state else min(IDLE_POLL_MAX_SECONDS, idle_delay * 2)
            idle_state = state
            time.sleep(idle_delay)

    _operator_wait_state: tuple[Any, ...] | None = None
    _pr_loop: Any = None  # bridge_github.PullRequestLoop, made when the last task has passed

    def _record_operator_wait(self, counts: dict[str, int]) -> tuple[Any, ...]:
        """Record ``mission-waiting-for-operator`` when the set of unfinished tasks changed; return that set."""
        rows = self.store.db.execute(
            "SELECT ordinal,status FROM tasks WHERE mission_id=? AND status NOT IN ('COMPLETED','CANCELLED') "
            "AND (origin!='agent-proposal' OR proposal_status='ACCEPTED') ORDER BY ordering,id LIMIT 20",
            (self.mission_id,),
        ).fetchall()
        state = tuple((int(row["ordinal"]), str(row["status"])) for row in rows)
        if state == self._operator_wait_state:
            return state
        self._operator_wait_state = state
        short = self.mission_id[:8]
        if not state:
            reason, command = "the mission has no tasks", f"llm-bridge task add --mission {short} PROMPT"
        else:
            first = next((ordinal for ordinal, status in state if status in {"BLOCKED", "FAILED", "PAUSED"}), state[0][0])
            reason = "no task can run: " + ", ".join(f"{count} {status.lower()}" for status, count in sorted(counts.items()) if status not in {"COMPLETED", "CANCELLED"})
            if any(status == "VERIFYING" for _, status in state):
                command = f"llm-bridge task approve --mission {short} --task {first}"
            else:
                command = f"llm-bridge task retry --mission {short} --task {first}"
        data: dict[str, Any] = {
            "reason": reason,
            "summary": f"{reason} · {command}",
            "tasks": [{"ordinal": ordinal, "status": status} for ordinal, status in state],
            "command": command,
        }
        asked_ordinal, asked = self._question_of_first_blocked_task(state)
        if asked:
            data["question"] = asked
            data["summary"] = f'{reason} · task {asked_ordinal} asked "{asked[:120]}" · {command}'
        self.store.record_runtime_event(self.mission_id, "mission-waiting-for-operator", data)
        return state

    def _question_of_first_blocked_task(self, state: tuple[Any, ...]) -> tuple[int, str]:
        """The ordinal and question of the first BLOCKED task that stopped on a question, else ``(0, "")``."""
        for ordinal, status in state:
            if status != "BLOCKED":
                continue
            row = self.store.db.execute("SELECT id FROM tasks WHERE mission_id=? AND ordinal=?", (self.mission_id, ordinal)).fetchone()
            asked = self.store.pending_question(self.mission_id, int(row["id"])) if row else None
            if asked:
                return int(ordinal), str(asked["question"])
        return 0, ""

    def _record_verifier_due(self, task_id: int) -> None:
        identity = {"pid": os.getpid(), "process_start": _process_start_token(os.getpid())}
        self.store.record_runtime_event(self.mission_id, "verifier-due", {"task_id": task_id, "controller": identity})

    def _run_verifier(self, task_id: int) -> dict[str, Any]:
        self._record_verifier_due(task_id)
        try:
            return run_configured_verifier(self.store, self.mission_id, task_id, runtime=self.controller_logs.parent, progress=self.progress)
        finally:
            self.store.record_runtime_event(self.mission_id, "verifier-done", {"task_id": task_id})

    def _apply_pending_boundary_requests(self) -> None:
        mission = self.store.get_mission(self.mission_id)
        config = mission["config"]
        requests = [int(value) for value in config.get("verification_requests", [])]
        remaining: list[int] = []
        for task_id in requests:
            task = self.store.get_task(task_id)
            if task["status"] == "VERIFYING":
                outcome = self._run_verifier(task_id)
                if outcome.get("reason") in {"interrupted", "mission-cancelled"}:
                    remaining.append(task_id)  # not run to the end: the request stays for the operator's next start
                    continue
                self.store.record_runtime_event(self.mission_id, "steering-verify-applied", {"task_id": task_id})
            else:
                remaining.append(task_id)
        if requests != remaining:
            self.store.set_mission_config_value(self.mission_id, "verification_requests", remaining, event_kind="steering-verify-drained")

        mission = self.store.get_mission(self.mission_id)
        config = mission["config"]
        stop_after = config.get("stop_after_task")
        if stop_after is not None and self.store.get_task(int(stop_after))["status"] == "COMPLETED":
            self.store.set_mission_config_value(self.mission_id, "stop_after_task", None, event_kind="steering-stop-task-applied")
            if mission["status"] == "RUNNING":
                self.store.set_mission_status(self.mission_id, "STOPPING")
            return
        if config.get("pause_after_iteration"):
            self.store.set_mission_config_value(self.mission_id, "pause_after_iteration", False, event_kind="steering-pause-applied")
            if mission["status"] == "RUNNING":
                self.store.set_mission_status(self.mission_id, "PAUSED")

    def apply_handoff_preference(self, selection: dict[str, Any]) -> dict[str, Any]:
        mission = self.store.get_mission(self.mission_id)
        preferred = str(mission["config"].get("handoff_preference", ""))
        if not preferred:
            return self._first_startable(selection) if self.operator_start else selection
        decisions = selection.get("decisions")
        if not isinstance(decisions, list):
            return selection
        for index, decision in enumerate(decisions):
            if not isinstance(decision, dict) or decision.get("usable") is not True:
                continue
            candidate = str(decision.get("route") or decision.get("provider") or "")
            if candidate != preferred:
                continue
            updated = dict(selection)
            updated.update({
                "index": index,
                "route": str(decision.get("route") or ""),
                "provider": str(decision.get("provider") or preferred),
                "rotation_reason": "operator-handoff",
                "all_rate_limited": False,
                "decision": decision,
            })
            self.store.set_mission_config_value(self.mission_id, "handoff_preference", "", event_kind="steering-handoff-consumed")
            self.store.record_runtime_event(self.mission_id, "provider-handoff-selected", {"station": preferred, "index": index})
            return updated
        return selection

    def _await_capacity_data(self, context: dict[str, Any], selection: dict[str, Any], scheduler_config: Any) -> bool:
        """Wait for a provider whose capacity cannot be determined, with no operation open.

        Ralph selects such a provider when no other one is usable, and the
        scheduler would then wait up to ``max_unavailable_wait`` before it
        launches optimistically. Waiting here instead keeps the task READY and
        the operation absent until a provider process is really about to start.
        The deadline is an absolute epoch recorded once, so a countdown that
        reads it only goes down. Returns ``False`` when the loop should select
        again (mission boundary, or the capacity became a known wait).
        """
        from .scheduler import _route_or_provider_decision, is_undetermined_reason

        if getattr(scheduler_config, "unavailable_wait_done", False):
            return True
        decision_raw = selection.get("decision")
        decision: dict[str, Any] = decision_raw if isinstance(decision_raw, dict) else {}
        if decision.get("usable") is not False or not is_undetermined_reason(str(decision.get("reason") or "")):
            return True  # usable, no decision recorded, or a known wait that Ralph's selection already handles
        if getattr(scheduler_config, "suspend_until_ready", False):
            return True  # the scheduler launches optimistically at once in suspend mode
        if self.operator_start and self._starts_with_unknown_usage(decision, scheduler_config):
            scheduler_config.unavailable_wait_done = True
            return True
        max_wait = int(scheduler_config.max_unavailable_wait)
        deadline = common.now_epoch() + max_wait if max_wait > 0 else None
        poll = max(1, int(scheduler_config.poll_interval))
        task_id = int(context["task_id"])
        self.on_wait(selection, deadline)
        next_read = time.monotonic() + poll
        try:
            while deadline is None or common.now_epoch() < deadline:
                if self._should_interrupt_wait(task_id):
                    return False
                if time.monotonic() >= next_read:
                    next_read = time.monotonic() + poll
                    _snapshot, fresh = _route_or_provider_decision(scheduler_config)
                    if fresh.get("usable") is True:
                        return True
                    if not is_undetermined_reason(str(fresh.get("reason") or "")):
                        return False  # a known wait: select again so the all-blocked path owns it
                time.sleep(0.25)
            scheduler_config.unavailable_wait_done = True
            return True
        finally:
            self._wait_baseline = None  # the wait is over; the scheduler's waits must not compare against it

    def _await_group_place(self, task_id: int) -> None:
        """Wait, with the task READY and no operation open, until the mission's group has a place."""
        from . import bridge_group_store

        while not self._should_interrupt_wait(task_id):
            self.progress.tick()
            if bridge_group_store.place_free(self.store.db, self.mission_id, *bridge_group_store.stale(self.store, self.mission_id)):
                return
            time.sleep(1.0)
        bridge_group_store.give_up_turn(self.store, self.mission_id)

    def _first_startable(self, selection: dict[str, Any]) -> dict[str, Any]:
        """For the operator's start with no usable provider: the first one that is signed in, although its usage is unknown."""
        from .scheduler import is_undetermined_reason

        decision = selection.get("decision") or {}
        if decision.get("usable") is not False or not is_undetermined_reason(str(decision.get("reason") or "")) or self._startable(str(selection.get("provider")), decision):
            return selection
        for index, other in enumerate(selection.get("decisions") or []):
            if self._startable(str(other.get("provider")), other):
                return {**selection, "index": index, "route": str(other.get("route") or ""), "provider": str(other["provider"]), "decision": other}
        return selection

    def _startable(self, provider: str, decision: dict[str, Any], template: str = "") -> bool:
        """Whether an installed and signed-in provider lacks nothing but readable usage data."""
        from . import bridge_doctor

        if str(decision.get("reason") or "") not in UNKNOWN_USAGE_REASONS:
            return False
        if template:  # it launches its own command
            return True
        check = bridge_doctor.provider_check(provider)
        return bool(check["installed"]) and check["logged_in"] is not False

    def _starts_with_unknown_usage(self, decision: dict[str, Any], scheduler_config: Any) -> bool:
        """Whether the operator's start launches this provider although its usage cannot be read; records it when so.

        The operator is there and asked for the run, so an installed and signed-in provider starts at
        once. A later launch of the same controller waits for the data as before.
        """
        provider, reason = str(scheduler_config.provider), str(decision.get("reason") or "")
        if not self._startable(provider, decision, getattr(scheduler_config, "command_template", "")):
            return False
        self.store.record_runtime_event(self.mission_id, "provider-usage-unknown", {
            "provider": provider, "route": str(getattr(scheduler_config, "route_id", "") or ""), "reason": reason,
        })
        return True

    def before_launch(self, context: dict[str, Any], selection: dict[str, Any], scheduler_config: Any, iteration: int) -> bool:
        mission = self.store.get_mission(self.mission_id)
        if mission["status"] != "RUNNING":
            return False
        if not self._await_capacity_data(context, selection, scheduler_config):
            return False
        mission = self.store.get_mission(self.mission_id)
        if mission["status"] != "RUNNING":
            return False
        provider = str(selection.get("provider") or scheduler_config.provider)
        route_id = str(selection.get("route") or "")
        from . import bridge_budget

        if bridge_budget.hold_if_reached(self.store, mission) is not None:
            return False  # every launch is checked, so a retry of a failed run counts against the limit too
        from . import bridge_group_store, bridge_setup

        task_id = int(context["task_id"])
        if not bridge_setup.ensure(self.store, mission, task_id, runtime=self.controller_logs.parent, progress=self.progress):
            return False
        if "runs" in bridge_budget.budget_of(mission.get("config")):
            # A scheduler-internal retry would start a provider process without passing here. With a run limit, each
            # launch is a new, counted operation instead; Ralph's own loop retries it.
            scheduler_config.retry_delays = ""
        gone, absent = bridge_group_store.stale(self.store, self.mission_id)
        try:
            operation_id = self.store.begin_operation(task_id, iteration=iteration, station=route_id or provider, gone=gone, absent=absent)
        except bridge_group_store.GroupFull:
            self._await_group_place(task_id)
            return False  # select again: capacity may have changed during the wait
        except TransitionError:
            # Mission pause/stop and operation intent serialize in SQLite. If
            # the command won that race, simply reject this launch boundary.
            task_state = self.store.get_task(int(context["task_id"]))["status"]
            if self.store.get_mission(self.mission_id)["status"] != "RUNNING" or task_state in {"PAUSED", "CANCELLED"}:
                return False
            raise
        self.operator_start = False
        pane_id = ""
        if self.handle is not None and self.native_tui:
            scheduler_config.exec_mode = "tmux"
            scheduler_config.tmux_target = f"{self.handle.session_name}:station"
            scheduler_config.tmux_socket = str(self.handle.socket_path)
            scheduler_config.tmux_pane = self.handle.provider_pane
            scheduler_config.native_tui = True
            scheduler_config.headless = False
            pane_id = self.handle.provider_pane
            self._publish_review_hint(mission, int(context["task_id"]))
        else:
            scheduler_config.exec_mode = "fresh"
            scheduler_config.headless = True
            scheduler_config.native_tui = False
        try:
            self.store.mark_operation_running(
                operation_id,
                pane_id=pane_id,
                route_id=route_id,
                model=str(scheduler_config.model or ""),
            )
        except TransitionError:
            task_state = self.store.get_task(int(context["task_id"]))["status"]
            mission_state = self.store.get_mission(self.mission_id)["status"]
            if mission_state != "RUNNING" or task_state in {"PAUSED", "CANCELLED"}:
                row = self.store.db.execute("SELECT status FROM operations WHERE id=?", (operation_id,)).fetchone()
                if row is not None and row["status"] == "PREPARED":
                    self.store.abort_prepared_operation(operation_id, reason="operator state change won before provider launch")
                # Otherwise `stop --force` already marked the operation UNCERTAIN while this controller was
                # still running; that verdict stays, and the launch is simply declined.
                return False
            raise
        context["operation_id"] = operation_id
        context["selected_route"] = route_id
        context["selected_provider"] = provider
        task_id = int(context["task_id"])
        task_revision = int(context.get("revision") or self.store.get_task(task_id)["revision"])
        controls = {
            "status": f"llm-bridge status --mission {self.mission_id}",
            "propose_follow_up": (
                f"llm-bridge proposal create --mission {self.mission_id} "
                f"--operation {operation_id} --file PATH"
            ),
        }
        identity = {
            "managed": True,
            "mission_id": self.mission_id,
            "task_id": task_id,
            "task_revision": task_revision,
            "operation_id": operation_id,
            "provider": provider,
            "route": route_id or None,
        }
        scheduler_config.env_overrides = {
            **getattr(scheduler_config, "env_overrides", {}),
            "LLM_BRIDGE_MANAGED": "1",
            "LLM_BRIDGE_MISSION_ID": self.mission_id,
            "LLM_BRIDGE_TASK_ID": str(task_id),
            "LLM_BRIDGE_TASK_REVISION": str(task_revision),
            "LLM_BRIDGE_OPERATION_ID": operation_id,
            "LLM_BRIDGE_PROVIDER": provider,
            "LLM_BRIDGE_ROUTE": route_id,
            "LLM_BRIDGE_CONTROL": "llm-bridge",
            "LLM_BRIDGE_CONTROLS": json.dumps(controls, ensure_ascii=True, sort_keys=True),
        }
        prior_prompt = str(getattr(scheduler_config, "prompt_text", ""))
        incoming_bytes = len(prior_prompt.encode("utf-8"))
        from .bridge_policy import apply_prefix_once

        prior_prompt, policy_applied = apply_prefix_once(
            prior_prompt,
            mission.get("config"),
            already_applied=bool(getattr(scheduler_config, "bridge_policy_applied", False)),
        )
        scheduler_config.bridge_policy_applied = policy_applied
        scheduler_config.prompt_text = (
            "Managed execution context (LLM Bridge): this provider process is launched and supervised by LLM Bridge; "
            "do not describe it as a direct or unmanaged invocation. These identifiers name the durable operation.\n"
            f"{json.dumps(identity, ensure_ascii=True, sort_keys=True)}\n"
            "Operator controls are available through the inherited LLM_BRIDGE_* environment variables. "
            "To suggest additional work, run `llm-bridge proposal create` with this mission and operation ID. "
            "Proposals require operator acceptance and are never scheduled automatically.\n\n"
            + prior_prompt
        )
        self.store.record_runtime_event(self.mission_id, "prompt-assembled", {
            "operation_id": operation_id,
            "incoming_bytes": incoming_bytes,
            "assembled_bytes": len(scheduler_config.prompt_text.encode("utf-8")),
            "bridge_added_bytes": len(scheduler_config.prompt_text.encode("utf-8")) - incoming_bytes,
            "source_content_bytes": context.get("source_content_bytes"),
            "total_wrapper_bytes": (
                len(scheduler_config.prompt_text.encode("utf-8")) - int(context["source_content_bytes"])
                if isinstance(context.get("source_content_bytes"), int) else None
            ),
            "token_count": None,
        })
        self._session_providers[operation_id] = provider
        try:
            self._session_cwds[operation_id] = str(Path(getattr(scheduler_config, "cwd", mission["cwd"])).expanduser().resolve(strict=True))
        except (OSError, RuntimeError, ValueError, TypeError):
            self._session_cwds[operation_id] = str(getattr(scheduler_config, "cwd", mission["cwd"]))
        checkpoint = repository_checkpoint(self._session_cwds[operation_id])
        context["repository_before"] = checkpoint.get("fingerprint")
        context["repository_base"] = checkpoint
        self.store.record_runtime_event(self.mission_id, "repository-checkpoint", {
            "operation_id": operation_id,
            "task_id": task_id,
            "revision": task_revision,
            "checkpoint": checkpoint,
        })
        log_config = self.store.get_mission(self.mission_id)["config"]
        scheduler_config.max_output_bytes = int(log_config.get("log_max_bytes", 4 * 1024 * 1024))
        scheduler_config.max_output_rotations = int(log_config.get("log_rotations", 3))
        scheduler_config.process_started = lambda process_pid: self._process_started(operation_id, process_pid, scheduler_config)
        scheduler_config.process_observer = lambda: self._observe_native_operation(operation_id, provider, route_id, scheduler_config)
        scheduler_config.on_retry_wait = lambda exit_code, attempt, delay, retry_at: self._record_retry_wait(operation_id, provider, route_id, exit_code, attempt, delay, retry_at)
        scheduler_config.should_interrupt_wait = lambda: self._should_interrupt_wait(int(context["task_id"]))
        scheduler_config.command_argv_transform = self._native_session_argv_transform(operation_id, provider, scheduler_config)
        return True

    def _native_session_argv_transform(self, operation_id: str, provider: str, scheduler_config: Any):
        if not self.native_tui or getattr(scheduler_config, "command_template", ""):  # type: ignore[arg-type]  # mypy picks the bool overload of getattr in a boolean context
            return None

        def transform(argv: list[str]) -> list[str]:
            if not argv:
                return argv
            if provider == "codex":
                owned_argv = codex_owned_argv(argv)
                if owned_argv is not None:
                    argv = owned_argv
                    self._codex_owned_operations.add(operation_id)
                    self._session_started_ns[operation_id] = time.time_ns()
            cwd = self._session_cwds.get(
                operation_id,
                str(Path(getattr(scheduler_config, "cwd", Path.cwd())).expanduser().resolve()),
            )
            mission = self.store.get_mission(self.mission_id)
            sessions = mission["config"].get("native_sessions", {})
            raw_identity = sessions.get(provider) if isinstance(sessions, dict) else None
            expected: NativeSessionIdentity | None = None
            if isinstance(raw_identity, dict) and raw_identity.get("owned_by_bridge") is True:
                try:
                    expected = NativeSessionIdentity(
                        provider=str(raw_identity["provider"]),
                        session_id=str(raw_identity["session_id"]),
                        cwd=str(raw_identity["cwd"]),
                        source=str(raw_identity["source"]),
                    )
                except (KeyError, TypeError, ValueError):
                    expected = None
            if expected is not None:
                resume = resume_argv(expected, executable=argv[0]) if expected.provider == provider and expected.cwd == cwd else None
                if resume and provider in DB_SESSION_PROVIDERS and provider_session_metadata(provider, expected.session_id, cwd=cwd) is None:
                    resume = None  # the saved session is gone from the store: start fresh
                if resume:
                    self._session_restore_expectations[operation_id] = expected
                    current = provider_session_metadata(provider, expected.session_id, cwd=cwd)
                    self._session_baselines[operation_id] = {str(current.path): current.modified_ns} if current else {}
                    self._session_started_ns[operation_id] = time.time_ns()
                    self.store.record_operation_session(
                        operation_id,
                        provider=provider,
                        restoration_state="RESTORING",
                        session_id=expected.session_id,
                        cwd=expected.cwd,
                        source=expected.source,
                    )
                    if provider == "codex":
                        # Codex treats -C as a global option; retain it before
                        # the exact resume subcommand and saved session UUID.
                        return [argv[0], *argv[1:-1], *resume[1:], argv[-1]]
                    return [*resume, *argv[1:]]
            if provider in DB_SESSION_PROVIDERS:
                # Kilo and OpenCode create their own session id; it is read from the session store
                # for this run only (parentless, in this directory, created after launch).
                self._db_session_operations[operation_id] = 0.0
                self._session_started_ns[operation_id] = time.time_ns()
                return argv
            if provider not in {"claude", "copilot"} or Path(argv[0]).name != provider:
                # New Codex IDs are captured only from this operation's owned
                # writable process descriptors, never from recency scans.
                return argv
            candidate = new_session_argv(provider, argv, cwd=cwd)
            if candidate is None:
                return argv
            transformed, session_id = candidate
            self._session_candidates[operation_id] = NativeSessionIdentity(
                provider,
                session_id,
                cwd,
                "claude:system.init" if provider == "claude" else "copilot:session.start",
            )
            current = provider_session_metadata(provider, session_id, cwd=cwd)
            self._session_baselines[operation_id] = {str(current.path): current.modified_ns} if current else {}
            self._session_started_ns[operation_id] = time.time_ns()
            return transformed

        return transform

    def wait_interrupted(self) -> bool:
        """Return whether an operator mission boundary should interrupt waits."""
        mission = self.store.get_mission(self.mission_id)
        if mission["status"] in HALTED_MISSION_STATUSES | ENDED_MISSION_STATUSES:
            return True
        config = mission["config"]
        if config.get("pause_after_iteration"):
            return True
        stop_after = config.get("stop_after_task")
        if stop_after is not None and self.store.get_task(int(stop_after))["status"] == "COMPLETED":
            return True
        # A rotation change or a newly runnable task ends the wait, so the loop
        # selects again instead of sleeping until the old reset time.
        baseline = self._wait_baseline
        return baseline is not None and self._wait_signature() != baseline

    def _record_session_outcome(self, operation_id: str, provider: str, cwd: str) -> None:
        expected = self._session_restore_expectations.pop(operation_id, None)
        if self._db_session_operations.pop(operation_id, None) is not None or operation_id in self._db_session_seen:
            # Kilo/OpenCode: the session is confirmed once more now. It is kept only if the store
            # still holds exactly one fitting row and it is the one seen during the run.
            seen = self._db_session_seen.pop(operation_id, None)
            self._session_candidates.pop(operation_id, None)
            found = discover_new_db_session(provider, cwd=cwd, started_ns=self._session_started_ns.get(operation_id, 0)) if expected is None else None
            if found is not None and (seen is None or seen.session_id == found.session_id):
                self._session_candidates[operation_id] = found
        candidate = self._session_candidates.pop(operation_id, None)
        baseline = self._session_baselines.pop(operation_id, {})
        started_ns = self._session_started_ns.pop(operation_id, 0)
        identity: NativeSessionIdentity | None = None
        restoration_state = "UNAVAILABLE"
        target = expected or candidate
        if target is not None and started_ns:
            observed = provider_session_metadata(target.provider, target.session_id, cwd=cwd)
            prior_mtime = baseline.get(str(observed.path), 0) if observed is not None else 0
            if observed is not None and observed.modified_ns >= started_ns and observed.modified_ns > prior_mtime:
                if expected is not None and confirm_restored(expected, observed.identity):
                    identity = observed.identity
                    restoration_state = "RESTORED_NATIVE"
                elif candidate is not None and confirm_restored(candidate, observed.identity):
                    identity = observed.identity
                    restoration_state = "NATIVE_CREATED"
                else:
                    restoration_state = "RECONSTRUCTED"
            elif expected is not None:
                restoration_state = "RECONSTRUCTED"
        self.store.record_operation_session(
            operation_id,
            provider=provider,
            restoration_state=restoration_state,
            session_id=identity.session_id if identity else None,
            cwd=identity.cwd if identity else None,
            source=identity.source if identity else None,
        )
        self._session_providers.pop(operation_id, None)
        self._session_cwds.pop(operation_id, None)
        self._codex_owned_operations.discard(operation_id)
        self._codex_observe_schedule.pop(operation_id, None)

    def _record_session_outcome_best_effort(self, operation_id: str, provider: str, cwd: Any) -> None:
        """``_record_session_outcome`` after the exit was recorded; a failure becomes an UNAVAILABLE session event."""
        try:
            self._record_session_outcome(operation_id, provider, str(Path(cwd).expanduser().resolve(strict=True)))
        except Exception:  # noqa: BLE001 - provider session files and the folder can disappear
            for pending in (self._session_restore_expectations, self._session_candidates, self._session_baselines, self._session_started_ns, self._session_providers, self._session_cwds, self._codex_observe_schedule, self._db_session_operations, self._db_session_seen):
                pending.pop(operation_id, None)
            self._codex_owned_operations.discard(operation_id)
            try:
                self.store.record_operation_session(operation_id, provider=provider, restoration_state="UNAVAILABLE")
            except Exception:  # noqa: BLE001
                pass

    # Seconds between looks for a Codex session while none has been found: the
    # session file is opened within the first moments of a run, so the search
    # starts fast and slows to a rarely-repeated check.
    CODEX_OBSERVE_BACKOFF = (1.0, 2.0, 5.0, 15.0)

    def _observe_owned_codex_session(self, operation_id: str, *, force: bool = False) -> None:
        if operation_id not in self._codex_owned_operations:
            return
        now = time.monotonic()
        step, next_at = self._codex_observe_schedule.get(operation_id, (0, 0.0))
        if step < 0 or (not force and now < next_at):
            return  # found already, or not yet due
        backoff = self.CODEX_OBSERVE_BACKOFF
        self._codex_observe_schedule[operation_id] = (min(step + 1, len(backoff) - 1), now + backoff[min(step, len(backoff) - 1)])
        operation = self.store.get_operation(operation_id)
        if operation.get("restoration_state") in {"NATIVE_CREATED", "RESTORED_NATIVE"}:
            self._codex_observe_schedule[operation_id] = (-1, 0.0)
            return
        pid = int(operation.get("process_pid") or 0)
        token = str(operation.get("process_start") or "")
        cwd = self._session_cwds.get(operation_id, "")
        identity = discover_owned_codex_session(pid, token, cwd=cwd)
        if identity is None:
            return
        expected = self._session_restore_expectations.get(operation_id)
        if expected is not None and not confirm_restored(expected, identity):
            return
        if expected is None:
            self._session_candidates[operation_id] = identity
        self.store.record_operation_session(operation_id, provider="codex",
            restoration_state="RESTORED_NATIVE" if expected else "NATIVE_CREATED",
            session_id=identity.session_id, cwd=identity.cwd, source=identity.source)
        self._codex_observe_schedule[operation_id] = (-1, 0.0)  # found: stop looking

    def _observe_db_session(self, operation_id: str, provider: str) -> None:
        """Record the Kilo/OpenCode session once exactly one fits this run; ambiguity records nothing."""
        due = self._db_session_operations.get(operation_id)
        now = time.monotonic()
        if due is None or now < due:
            return
        self._db_session_operations[operation_id] = now + 2.0
        cwd = self._session_cwds.get(operation_id, "")
        found = discover_new_db_session(provider, cwd=cwd, started_ns=self._session_started_ns.get(operation_id, 0)) if cwd else None
        if found is None:
            return
        self._db_session_seen[operation_id] = found  # persisted only by the end-of-run confirmation
        self._db_session_operations.pop(operation_id, None)

    # Seconds between reads of the provider pane while a native provider runs.
    USAGE_LIMIT_LOOK_SECONDS = 2.0

    def _observe_native_operation(self, operation_id: str, provider: str, route_id: str, scheduler_config: Any = None) -> int | None:
        """Per-second observer of a native run: session discovery and the usage-limit watch.

        Returns a status when the watch ended the provider run, else ``None``.
        """
        self._observe_owned_codex_session(operation_id)
        self._observe_db_session(operation_id, provider)
        ended = self._observe_usage_limit(operation_id, provider, route_id, scheduler_config)
        if ended is None and operation_id not in self._usage_limited:
            self._deliver_task_notices(operation_id, provider)
        return ended

    # Seconds between looks for tasks the operator added while a native provider works.
    TASK_NOTICE_LOOK_SECONDS = 2.0

    def _deliver_task_notices(self, operation_id: str, provider: str) -> None:
        """Type one notice about tasks added or amended during this run into the idle provider pane (DOG-017)."""
        if self.handle is None or not self.native_tui or self.headless or provider not in bridge_task_notice.notice_providers():
            return
        if not bridge_task_notice.notices_enabled():
            return
        moment = time.monotonic()
        if moment < self._notice_next_look:
            return
        self._notice_next_look = moment + self.TASK_NOTICE_LOOK_SECONDS
        delivery = self._notice_deliveries.get(operation_id)
        if delivery is None:
            self._notice_deliveries = {operation_id: bridge_task_notice.TaskNoticeDelivery(self.mission_id, operation_id, store=self.store)}
            delivery = self._notice_deliveries[operation_id]
        backend = TmuxTerminalBackend()
        handle = self.handle

        def capture() -> str | None:
            try:
                return backend.capture(handle, pane="provider", ansi=True)  # escapes tell a placeholder from an operator draft
            except (OSError, RuntimeError, subprocess.SubprocessError):
                return None

        def send(text: str) -> None:
            bridge_task_notice.type_notice(backend, handle, text)

        try:
            delivery.poll(capture=capture, send=send, now=moment)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass  # the pane or station vanished while typing; the next look decides again

    def _observe_usage_limit(self, operation_id: str, provider: str, route_id: str, scheduler_config: Any = None) -> int | None:
        """End a native run that waits at its provider's usage-limit notice and keep it from being picked again.

        ``bridge_limit_watch`` decides. The run ends with the autonomy-abort status, which makes Ralph
        rotate away; ``after_iteration`` records the block that keeps the provider out of the rotation.
        """
        if self.handle is None or not self.native_tui or provider not in ("claude", "codex"):
            return None
        if operation_id not in self._usage_limited:
            if self._limit_watch is None or self._limit_watch[0] != operation_id:
                from .scheduler import SchedulerConfig, judge_usage_limit

                config = scheduler_config or SchedulerConfig(provider=provider, route_id=route_id)
                self._limit_watch = operation_id, LimitWatch(provider, lambda notice: judge_usage_limit(config, notice), self._pane_holds_draft)
                self._limit_next_look = 0.0
            watch = self._limit_watch[1]
            moment = time.monotonic()
            if moment < self._limit_next_look:
                return None
            self._limit_next_look = moment + self.USAGE_LIMIT_LOOK_SECONDS
            try:
                reading = TmuxTerminalBackend().pane_activity_screen(self.handle, pane="provider", seen_epoch=watch.seen_epoch)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                return None
            if reading is None:
                return None
            watch.seen_epoch, screen = reading
            found = watch.look(screen, moment)
            if found is None:
                return None
            action, limit = found
            self._record_usage_limit(operation_id, provider, route_id, limit, gone=action == GONE)
            if action != END:
                return None
            self._usage_limited[operation_id] = limit
        return common.AUTONOMY_ABORT_STATUS if self._end_provider_process(operation_id) else None

    def _record_usage_limit(self, operation_id: str, provider: str, route_id: str, limit: ReachedLimit, *, gone: bool = False) -> None:
        notice = limit.notice
        self.store.record_runtime_event(self.mission_id, "provider-usage-limit", {
            "operation_id": operation_id,
            "task_id": int(self.store.get_operation(operation_id)["task_id"]),
            "provider": provider,
            "route": route_id,
            "notice": notice.notice,
            "reset_text": notice.reset_text,
            "reset_epoch": limit.blocked_until if limit.usage == "confirmed" else notice.reset_epoch,
            "blocked_until": limit.blocked_until,
            "reset_known": limit.usage == "confirmed",
            "usage": "gone" if gone else limit.usage,
            "left_percent": limit.left,
            "model": limit.model,
        })

    def _record_retry_wait(self, operation_id: str, provider: str, route_id: str, exit_code: int, attempt: int, delay: int, retry_at: int) -> None:
        """Say that a provider exited with a failure and when the scheduler launches it again."""
        self.store.record_runtime_event(self.mission_id, "provider-retry-wait", {
            "operation_id": operation_id,
            "task_id": int(self.store.get_operation(operation_id)["task_id"]),
            "provider": provider,
            "route": route_id,
            "exit_code": exit_code,
            "attempt": attempt,
            "delay_seconds": delay,
            "retry_epoch": retry_at,
        })

    def _end_provider_process(self, operation_id: str) -> bool:
        """Stop the provider process tree of a native run; False while it could not be stopped."""
        try:
            operation = self.store.get_operation(operation_id)
            pid, start = int(operation.get("process_pid") or 0), str(operation.get("process_start") or "")
            if pid and start:
                _terminate_owned_process_group(pid, start)
        except (OSError, PermissionError, TimeoutError, KeyError, ValueError):
            return False
        return True

    def _pane_holds_draft(self) -> bool:
        """Whether the operator has typed text into the provider's input line that is not sent yet."""
        try:
            return self.handle is not None and bridge_task_notice.holds_draft(TmuxTerminalBackend().capture(self.handle, pane="provider", ansi=True))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return True  # unreadable for now; the next look decides

    def unknown_limit_seconds(self) -> float:
        """Awake time for which every launch ended at a limit with unknown usage, kept over controller restarts."""
        return float(self.store.get_mission(self.mission_id)["config"].get("unknown_limit_seconds") or 0)

    def save_unknown_limit_seconds(self, seconds: float) -> None:
        self.store.set_mission_config_values(self.mission_id, {"unknown_limit_seconds": int(seconds)}, event_kind="unknown-limit-time")

    def hold_at_limit(self, text: str) -> None:
        """Hold the mission: for a day, every launch ended at a usage limit that usage data does not confirm."""
        from .bridge_publish import hold_mission

        hold_mission(self.store, self.mission_id, "usage-limit", text)

    def _block_limited_provider(self, operation_id: str, provider: str, route_id: str) -> None:
        """Mark the provider (or route) rate-limited until its reset, as a route runtime block.

        Written after the scheduler returned: for a route the scheduler records its own, shorter
        autonomy-abort block, which this replaces.
        """
        from . import routes, scheduler

        limit = self._usage_limited[operation_id]
        if limit.is_failure:
            routes.clear_local_block(route_id or provider)
        else:
            scheduler.record_limit_block(route_id or provider, limit)

    def _capture_session_after_launch(self, operation_id: str) -> None:
        """Wait briefly for exact provider-owned metadata from the live pane."""
        provider = self._session_providers.get(operation_id, "")
        cwd = self._session_cwds.get(operation_id, "")
        started_ns = self._session_started_ns.get(operation_id, 0)
        expected = self._session_restore_expectations.get(operation_id)
        candidate = self._session_candidates.get(operation_id)
        target = expected or candidate
        if target is None or not cwd or not started_ns:
            return
        baseline = self._session_baselines.get(operation_id, {})
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            identity: NativeSessionIdentity | None = None
            restoration_state = ""
            observed = provider_session_metadata(target.provider, target.session_id, cwd=cwd)
            prior_mtime = baseline.get(str(observed.path), 0) if observed is not None else 0
            if observed is not None and observed.modified_ns >= started_ns and observed.modified_ns > prior_mtime:
                if expected is not None and confirm_restored(expected, observed.identity):
                    identity = observed.identity
                    restoration_state = "RESTORED_NATIVE"
                elif candidate is not None and confirm_restored(candidate, observed.identity):
                    identity = observed.identity
                    restoration_state = "NATIVE_CREATED"
            if identity is not None:
                self.store.record_operation_session(
                    operation_id,
                    provider=provider,
                    restoration_state=restoration_state,
                    session_id=identity.session_id,
                    cwd=identity.cwd,
                    source=identity.source,
                )
                return
            if self.wait_interrupted():
                return
            time.sleep(0.25)
        self.store.record_operation_session(operation_id, provider=provider, restoration_state="UNAVAILABLE")

    def _should_interrupt_wait(self, task_id: int) -> bool:
        """A scheduler wait stops at any mission boundary or when this task is paused or cancelled."""
        if self.wait_interrupted():
            return True
        return self.store.get_task(task_id)["status"] in {"PAUSED", "CANCELLED"}

    def suspend_allowed(self) -> bool:
        """Suspend only when this mission opted in and no mission/device work is active."""
        mission = self.store.get_mission(self.mission_id)
        if mission["status"] != "RUNNING" or not mission["config"].get("suspend_when_rate_limited"):
            self._suspend_block_reason = "mission-not-running-or-suspend-disabled"
            return False
        from .bridge_power import suspend_block_reason

        self._suspend_block_reason = suspend_block_reason(self.store)
        return not self._suspend_block_reason

    def on_suspend_event(self, kind: str, data: dict[str, Any]) -> None:
        """Correlate Ralph's real suspend ledger cycle with this mission."""
        if kind not in {
            "suspend-decision", "suspend-intent", "suspend-outcome", "suspend-work-resumed",
        }:
            return
        self.store.record_runtime_event(self.mission_id, kind, data)
        if kind == "suspend-intent":
            self._pending_wake_cycle_id = None
        elif kind == "suspend-outcome":
            cycle_id = data.get("cycle_id")
            self._pending_wake_cycle_id = (
                str(cycle_id)
                if isinstance(cycle_id, str)
                and data.get("actual_sleep") is True
                and data.get("suspended") is True
                and data.get("simulated") is False
                else None
            )
        if kind == "suspend-outcome":
            from .bridge_power import reconcile_shared_wake

            reconcile_shared_wake()

    def prepare_suspend(self, target_epoch: int) -> tuple[int, common.WakeArm] | None:
        """Join the shared Bridge wake plan before Ralph enters its suspend cycle."""
        from .bridge_power import shared_wake_target, update_wake_request

        arm = update_wake_request(self.mission_id, target_epoch)
        planned = shared_wake_target()
        if not arm.armed or planned is None or arm.target_epoch != planned:
            return None
        return planned, arm

    def _process_started(self, operation_id: str, process_pid: int, scheduler_config: Any) -> None:
        self._record_process(operation_id, process_pid)
        try:  # best effort: the provider is already running, so this must never fail the launch
            run_dir = getattr(scheduler_config, "run_dir", None)
            logs = sorted(run_dir.glob("attempt-*.out")) if run_dir else []
            if logs:
                self.store.record_operation_log_path(operation_id, str(logs[-1]))
        except Exception:  # noqa: BLE001
            pass

    def _record_process(self, operation_id: str, process_pid: int) -> None:
        token = _process_start_token(process_pid)
        if not token:
            # A short provider may have exited before /proc can be read. The
            # operation will be resolved by after_iteration; a crash in this
            # small interval remains uncertain and cannot be force-signalled.
            return
        try:
            self.store.record_operation_process(operation_id, process_pid=process_pid, process_start=token)
        except TransitionError:
            if self.store.get_mission(self.mission_id)["status"] == "RUNNING":
                raise
            # `stop --force` marked the operation UNCERTAIN before this pid was recorded, so nothing else knows
            # about the provider. End it here and let the controller finish its stop; the caller would otherwise
            # raise into the controller's failure handler and leave the stopped mission FAILED.
            try:
                os.killpg(process_pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    os.kill(process_pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            return
        if self._pending_wake_cycle_id:
            operation = self.store.get_operation(operation_id)
            self.store.record_runtime_event(self.mission_id, "suspend-provider-started", {
                "cycle_id": self._pending_wake_cycle_id,
                "operation_id": operation_id,
                "task_id": int(operation["task_id"]),
                "process_pid": int(process_pid),
                "process_start": token,
                **common.diagnostic_clock_fields(),
            })
            self._pending_wake_cycle_id = None
        if operation_id in self._codex_owned_operations:
            self._observe_owned_codex_session(operation_id, force=True)
        else:
            self._capture_session_after_launch(operation_id)

    def after_iteration(
        self,
        context: dict[str, Any],
        selection: dict[str, Any],
        scheduler_config: Any,
        iteration: int,
        status: int,
        seconds: float,
    ) -> None:
        operation_id = context.get("operation_id")
        if not isinstance(operation_id, str):
            return
        try:
            operation = self.store.get_operation(operation_id)
        except KeyError:
            return
        if operation["status"] not in ACTIVE_OPERATION_STATUSES:
            return
        run_dir = scheduler_config.run_dir
        output_files = sorted(run_dir.glob("attempt-*.out")) if run_dir else []
        logs_path = str(output_files[-1]) if output_files else None
        try:
            task_before = self.store.get_task(int(operation["task_id"]))
            # The exit is recorded first: the session bookkeeping below is best
            # effort and must not turn a finished run into an uncertain one.
            if int(status) == 0 and self.store.get_mission(self.mission_id)["config"].get("verifier"):
                # Before the task can read VERIFYING: no one is asked to approve it until the verifier returned.
                self._record_verifier_due(int(operation["task_id"]))
            at_exit = getattr(scheduler_config, "usage_limit", None)
            if at_exit is not None and operation_id not in self._usage_limited:
                # The provider printed its usage-limit notice and exited; the scheduler recognised it in the output.
                self._usage_limited[operation_id] = at_exit
                self._record_usage_limit(operation_id, str(selection.get("provider") or scheduler_config.provider), str(selection.get("route") or ""), at_exit)
            limit = self._usage_limited.get(operation_id)
            limited = limit is not None
            scheduler_config.usage_limit = limit  # Ralph decides with it whether the run counts as a failure
            cause = "usage-limit" if limit is not None and not limit.is_failure else ""
            task = self.store.finish_operation(operation_id, exit_code=int(status), logs_path=logs_path, cause=cause)
            self._record_session_outcome_best_effort(
                operation_id, str(selection.get("provider") or scheduler_config.provider), scheduler_config.cwd,
            )
            provider_output = ""
            if logs_path:
                try:
                    with open(logs_path, "rb") as stream:  # a str name: Path(logs_path) would intern the run directory name
                        stream.seek(0, os.SEEK_END)
                        stream.seek(max(0, stream.tell() - 65536))
                        provider_output = stream.read(65536).decode("utf-8", "replace")
                except OSError:
                    pass
            failure = common.provider_failure_diagnostic(provider_output, int(status))
            if limited:
                # The provider printed a usage-limit notice: a capacity failure, not a crash.
                if at_exit is None:  # otherwise the scheduler recorded the block
                    self._block_limited_provider(operation_id, str(selection.get("provider") or scheduler_config.provider), str(selection.get("route") or ""))
            diagnostic_path = common.RunPath(logs_path).with_suffix(".diagnostic.json") if logs_path else None
            if diagnostic_path is not None:
                detail = common.read_provider_diagnostic(diagnostic_path)
                if detail is not None:
                    failure.update({key: detail[key] for key in (
                        "provider_exit_status", "scheduler_status", "provider_quota_diagnostic", "provider_credit_diagnostic", "blocking_prompt",
                    )})
                    for key in ("class", "code", "cause"):
                        failure[key] = detail[key]
            if limit is not None:
                failure = common.provider_failure_diagnostic(provider_output, int(status), provider_quota_diagnostic=True)
                if limit.is_failure:
                    failure.update({"class": "provider-error", "source": "process-exit"})
            self.store.record_runtime_event(self.mission_id, "provider-result-diagnosed", {
                "operation_id": operation_id,
                "task_id": int(task["id"]),
                "task_status": str(task["status"]),
                "provider": str(selection.get("provider") or scheduler_config.provider),
                "route": str(selection.get("route") or ""),
                "failure": failure,
                **common.diagnostic_clock_fields(),
            })
            if status == common.AUTONOMY_ABORT_STATUS and failure["cause"] == "question-timeout":
                question = _unanswered_question(provider_output)
                if question:
                    self.store.record_runtime_event(self.mission_id, "task-awaiting-answer", {
                        "operation_id": operation_id,
                        "task_id": int(task["id"]),
                        "provider": str(selection.get("provider") or scheduler_config.provider),
                        "question": question,
                    })
            if task_before["status"] != task["status"]:
                self.store.record_runtime_event(self.mission_id, "task-status-transition", {
                    "task_id": int(task["id"]),
                    "operation_id": operation_id,
                    "from": task_before["status"],
                    "to": task["status"],
                    "cause": failure["cause"],
                    "failure_class": failure["class"],
                    **common.diagnostic_clock_fields(),
                })
            run_cwd = getattr(scheduler_config, "cwd", self.store.get_mission(self.mission_id)["cwd"])
            checkpoint = repository_checkpoint(run_cwd)
            base = context.get("repository_base")
            changed = recorded_change(run_cwd, base) if isinstance(base, dict) and base.get("head") else {}
            self.store.record_runtime_event(self.mission_id, "operation-progress", {
                "operation_id": operation_id,
                "task_id": int(task["id"]),
                "revision": int(task["revision"]),
                "before": context.get("repository_before"),
                "after": checkpoint.get("fingerprint"),
                "checkpoint_reason": checkpoint.get("reason"),
                "station": str(selection.get("route") or selection.get("provider") or scheduler_config.provider),
                "exit_code": int(status),
                "output_sha256": _bounded_output_digest(output_files[-1]) if output_files else None,
                **changed,
            })
            if status == OPERATOR_DECLINED_EXIT_CODE:
                provider_name = str(selection.get("provider") or scheduler_config.provider)
                self.store.record_runtime_event(self.mission_id, "provider-declined", {
                    "operation_id": operation_id,
                    "task_id": int(task["id"]),
                    "provider": provider_name,
                    "reason": "folder-trust-declined",
                    "next_action": "operator",
                })
            elif status == LAUNCH_REFUSED_STATUS:
                reason = ""
                if logs_path:
                    try:
                        reason = common.RunPath(logs_path).read_text(encoding="utf-8", errors="replace").strip()[:500]
                    except OSError:
                        pass
                self.store.record_runtime_event(self.mission_id, "task-launch-refused", {
                    "task_id": int(task["id"]),
                    "operation_id": operation_id,
                    "provider": str(selection.get("provider") or ""),
                    "reason": reason or "the provider command could not be launched",
                })
            elif status != 0:
                if (
                    (limited or status not in {common.AUTONOMY_ABORT_STATUS, OPERATOR_DECLINED_EXIT_CODE, LAUNCH_REFUSED_STATUS})
                    and task["status"] in {"BLOCKED", "FAILED"}
                ):
                    # The completed provider invocation is the amendment boundary.
                    # Apply pending text before deciding whether this known
                    # provider failure can be handed to another route.
                    task = self.store.begin_iteration(int(task["id"]))
                # A run stopped by the scheduler watchdog (75) is handed to the next
                # rotation entry once per task; a second stop leaves the task BLOCKED.
                continued = self.store.continue_task_after_provider_failure(
                    operation_id,
                    max_failures=self.max_provider_failures,
                    max_autonomy_aborts=1,
                    cause=cause,
                )
                if continued is not None:
                    self.store.record_runtime_event(self.mission_id, "task-status-transition", {
                        "task_id": int(continued["id"]),
                        "operation_id": operation_id,
                        "from": task["status"],
                        "to": continued["status"],
                        "revision": int(continued["revision"]),
                        "cause": "provider-handoff",
                        "failure_class": failure["class"],
                        **common.diagnostic_clock_fields(),
                    })
                    self.store.record_runtime_event(self.mission_id, "task-provider-continuation", {
                        "task_id": int(task["id"]),
                        "operation_id": operation_id,
                        "provider": str(selection.get("provider") or ""),
                        "exit_code": int(status),
                        "next_action": "reselect-provider",
                    })
            verify_requests = self.store.get_mission(self.mission_id)["config"].get("verification_requests", [])
            if status == 0 and task["status"] == "VERIFYING" and int(task["id"]) not in verify_requests:
                self._run_verifier(int(task["id"]))
            self._apply_pending_boundary_requests()
            mission_config = self.store.get_mission(self.mission_id)["config"]
            log_root = getattr(scheduler_config, "log_dir", None)
            if log_root:
                _prune_old_run_logs(
                    self.store,
                    self.mission_id,
                    common.RunPath(log_root),  # the directories below it are named once per run
                    retain=int(mission_config.get("log_retained_runs", 20)),
                )
        except TransitionError:
            # A force stop may have durably reconciled this operation before
            # the scheduler noticed that its owned tmux server disappeared.
            return


def _unanswered_question(provider_output: str) -> str:
    """The question a run ended on, bounded for an event; the scheduler's own abort lines are ignored."""
    kept = [line for line in provider_output.splitlines() if not line.startswith("llm-scheduler: autonomous abort")]
    return (common.pending_question("\n".join(kept)) or "")[:300]


def _private_verifier_dir(runtime: Path) -> Path:
    directory = runtime / "verifier"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"verifier directory must be private: {directory}")
    return directory


def _prune_old_run_logs(store: BridgeStore, mission_id: str, log_root: Path, *, retain: int) -> None:
    """Retain a bounded number of scheduler run directories with audit digests."""
    if retain < 1 or not log_root.is_dir():
        return
    directories = [path for path in log_root.iterdir() if path.is_dir() and not path.is_symlink()]
    directories.sort(key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    for directory in directories[retain:]:
        try:
            canonical = directory.resolve(strict=True)
            canonical.relative_to(log_root.resolve(strict=True))
        except (OSError, ValueError):
            continue
        for operation in store.operation_logs_in_directory(mission_id, canonical):
            logs_path = common.RunPath(str(operation["logs_path"]))
            try:
                logs_path.resolve(strict=False).relative_to(canonical)
            except ValueError:
                continue
            try:
                data = logs_path.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                size = len(data)
            except OSError:
                digest, size = "unavailable", 0
            store.record_pruned_operation_log(mission_id, str(logs_path), size_bytes=size, sha256=digest)
        shutil.rmtree(canonical, ignore_errors=True)


def _bounded_output_digest(path: Path, *, max_bytes: int = 1_048_576) -> str | None:
    """Digest a bounded log snapshot without following links or trusting races."""
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_size < 0:
            return None
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                return None
            if before.st_size > max_bytes:
                stream.seek(before.st_size - max_bytes)
                data = stream.read(max_bytes + 1)
                if len(data) > max_bytes:
                    data = data[-max_bytes:]
                digest = hashlib.sha256(f"tail:{before.st_size}:".encode("ascii"))
            else:
                data = stream.read(max_bytes + 1)
                digest = hashlib.sha256()
        after = path.lstat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        ):
            return None
        digest.update(data)
        return digest.hexdigest()
    except OSError:
        return None


def _artifact_records(cwd: Path, artifacts: Any) -> list[dict[str, str]]:
    if not isinstance(artifacts, list) or len(artifacts) > 100:
        raise ValueError("verifier artifacts must be a list of at most 100 paths")
    result: list[dict[str, str]] = []
    for item in artifacts:
        if not isinstance(item, str) or not item:
            raise ValueError("verifier artifact paths must be non-empty strings")
        path = (cwd / item).resolve(strict=True) if not Path(item).is_absolute() else Path(item).resolve(strict=True)
        try:
            relative = path.relative_to(cwd.resolve(strict=True))
        except ValueError as exc:
            raise ValueError(f"verifier artifact is outside the mission working directory: {item}") from exc
        if not path.is_file():
            raise ValueError(f"verifier artifact is not a regular file: {item}")
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(chunk)
                if size > 50 * 1024 * 1024:
                    raise ValueError(f"verifier artifact exceeds 50 MiB: {item}")
                digest.update(chunk)
        result.append({"path": relative.as_posix(), "sha256": digest.hexdigest(), "size": str(size)})
    return result


def _signal_process_group(process_group: int, sig: int) -> None:
    """Send ``sig`` to a process group, ignoring a group that has already exited."""
    try:
        os.killpg(process_group, sig)
    except ProcessLookupError:
        pass


def _kill_process_group(proc: subprocess.Popen[bytes], grace: float = 0.5) -> None:
    """Stop a process started in its own session: SIGTERM, then SIGKILL after ``grace`` seconds, then reap it."""
    _signal_process_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        _signal_process_group(proc.pid, signal.SIGKILL)
        proc.wait()


VERIFIER_STOP_CHECK_SECONDS = 0.5
# A graceful stop lets a running verifier finish (the provider already did); only a cancel ends it.
VERIFIER_STOP_STATUSES = frozenset({"CANCELLED"})


def _run_bounded_verifier(
    argv: list[str],
    cwd: str,
    timeout: float,
    log_path: Path,
    *,
    on_started: Callable[[int, str], None] | None = None,
    on_finished: Callable[[int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    stop_check_seconds: float = VERIFIER_STOP_CHECK_SECONDS,
    on_tick: Callable[[], None] | None = None,
    kill: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> dict[str, Any]:
    """Drain verifier output to a capped private log without unbounded RAM/disk.

    ``should_stop`` is asked every ``stop_check_seconds``; when it returns true the verifier's process group is
    terminated and the result says ``interrupted`` (INT-016). ``on_tick`` runs at the same interval so the caller
    can show that its loop is still running. ``kill`` replaces the default, which ends the process group.

    After a timeout or an interruption the output is read only briefly once the process has ended: a detached child
    may hold the pipe open, and it is not waited for.
    """
    kill = kill or _kill_process_group
    drain_until = None
    log_limit = 10 * 1024 * 1024
    result_limit = 1024 * 1024
    started = time.monotonic()
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, env=scrubbed_environment(os.environ, None))
    assert proc.stdout is not None
    digest = hashlib.sha256()
    captured = bytearray()
    output_size = 0
    written = 0
    timed_out = False
    interrupted = False
    next_check = started + stop_check_seconds
    try:
        if on_started is not None:
            process_start = _process_start_token(proc.pid)
            if process_start:
                on_started(proc.pid, process_start)
            elif proc.poll() is None:
                raise RuntimeError("could not verify verifier process identity after launch")
            # else: the verifier already exited (and was reaped by poll), so
            # /proc has no identity to record. That is a normal fast exit, the
            # same tolerance _record_process has for short providers; its
            # output and exit code are collected below.
        with log_path.open("wb") as log:
            os.chmod(log_path, 0o600)
            while True:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0 and not timed_out:
                    timed_out = True
                    kill(proc)
                if not interrupted and time.monotonic() >= next_check:
                    next_check = time.monotonic() + stop_check_seconds
                    if on_tick is not None:
                        on_tick()
                    if should_stop is not None and should_stop():
                        interrupted = True
                        kill(proc)
                if (interrupted or timed_out) and proc.poll() is not None:
                    drain_until = drain_until or time.monotonic() + 0.5
                    if time.monotonic() >= drain_until:
                        break
                readable, _, _ = select.select([proc.stdout], [], [], 0.05 if timed_out else min(0.05, max(0, remaining)))
                if readable:
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if chunk:
                        digest.update(chunk)
                        output_size += len(chunk)
                        if len(captured) <= result_limit:
                            captured.extend(chunk[: max(0, result_limit + 1 - len(captured))])
                        if written < log_limit:
                            allowed = min(len(chunk), log_limit - written)
                            log.write(chunk[:allowed])
                            written += allowed
                        continue
                    break
                if proc.poll() is not None and time.monotonic() - started >= timeout:
                    timed_out = True
                    _signal_process_group(proc.pid, signal.SIGKILL)
                    break
            if output_size > written:
                log.write(b"\n[verifier output truncated at 10 MiB]\n")
            log.flush()
            os.fsync(log.fileno())
        exit_code = proc.wait()
        return {
            "exit_code": exit_code,
            "timed_out": timed_out,
            "interrupted": interrupted,
            "output": bytes(captured),
            "output_size": output_size,
            "output_sha256": digest.hexdigest(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "output_truncated": output_size > result_limit,
        }
    finally:
        if proc.poll() is None:
            _kill_process_group(proc)
        if on_finished is not None and proc.returncode is not None:
            on_finished(int(proc.returncode))


def run_configured_verifier(
    store: BridgeStore,
    mission_id: str,
    task_id: int,
    *,
    runtime: Path,
    timeout_override: float | None = None,
    progress: ProgressCounter | None = None,
) -> dict[str, Any]:
    """Run the mission's explicit argv verifier and bind evidence to a revision.

    A mission that becomes CANCELLED while the verifier runs ends it (INT-016), and none is started for a
    cancelled mission; a graceful stop (STOPPING) lets it finish. An interrupted verifier is never a pass; ``progress`` is ticked while the verifier runs.
    """
    mission = store.get_mission(mission_id)
    task = store.get_task(task_id)
    if task["mission_id"] != mission_id:
        raise TransitionError("configured verification task belongs to another mission")
    if task["status"] != "VERIFYING":
        return {"status": task["status"], "reason": "task-no-longer-verifying", "revision": int(task["revision"])}
    if mission["status"] == "CANCELLED":
        return {"status": task["status"], "reason": "mission-cancelled", "revision": int(task["revision"])}
    verifier = mission["config"].get("verifier")
    if not isinstance(verifier, dict) or not isinstance(verifier.get("argv"), list) or not verifier["argv"]:
        return {"status": "VERIFYING", "reason": "no-configured-verifier"}
    argv_template = verifier["argv"]
    if not all(isinstance(arg, str) and "\x00" not in arg for arg in argv_template):
        raise ValueError("verifier argv must contain only strings without NUL bytes")
    from .bridge_verifier_guard import changed_verifier_files

    changed = changed_verifier_files(verifier, str(mission["cwd"]))
    if changed:
        # The provider can edit these files, so a pass from them proves nothing:
        # do not run them and leave the task for the operator to approve.
        outcome = {
            "status": "VERIFYING",
            "passed": False,
            "reason": "verifier-modified",
            "detail": "verifier files changed since the mission was created: " + ", ".join(changed[:10]) + "; operator approval required",
            "changed_files": changed[:50],
            "revision": int(task["revision"]),
        }
        store.record_verification_attempt(task_id, outcome)
        return outcome
    timeout = float(timeout_override if timeout_override is not None else verifier.get("timeout_seconds", 300))
    if timeout <= 0 or timeout > 3600:
        raise ValueError("verifier timeout must be between 0 and 3600 seconds")
    directory = common.RunPath(_private_verifier_dir(runtime))  # one new file name per attempt
    attempt_id = secrets.token_hex(8)
    attempt_stem = f"{task_id}-r{task['revision']}-a{attempt_id}"
    context_path = directory / f"{attempt_stem}.json"
    context = {
        "mission_id": mission_id,
        "objective": mission["objective"],
        "cwd": mission["cwd"],
        "task_id": task_id,
        "title": task["title"],
        "revision": task["revision"],
        "prompt": task["prompt"],
        "acceptance": task["acceptance"],
    }
    with context_path.open("w", encoding="utf-8") as stream:
        os.chmod(context_path, 0o600)
        json.dump(context, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    substitutions = {
        "{context}": str(context_path),
        "{mission_id}": mission_id,
        "{task_id}": str(task_id),
        "{revision}": str(task["revision"]),
        "{cwd}": str(mission["cwd"]),
    }
    argv = [next((value + arg[len(key):] for key, value in substitutions.items() if arg.startswith(key)), arg) for arg in argv_template]
    log_path = directory / f"{attempt_stem}.log"
    managed_process_id = store.prepare_managed_process(mission_id, task_id, kind="verifier")
    managed_started = False
    managed_finished = False

    def mark_started(pid: int, process_start: str) -> None:
        nonlocal managed_started
        store.mark_managed_process_running(managed_process_id, process_pid=pid, process_start=process_start)
        managed_started = True

    def mark_finished(exit_code: int) -> None:
        nonlocal managed_finished
        store.finish_managed_process(
            managed_process_id,
            exit_code=exit_code,
            # A verifier that exited before its identity could be read ran to
            # completion (exit code >= 0); one killed because its identity
            # could not be verified did not.
            status="EXITED" if managed_started or exit_code >= 0 else "FAILED",
        )
        managed_finished = True

    try:
        run_result = _run_bounded_verifier(
            argv,
            str(mission["cwd"]),
            timeout,
            log_path,
            on_started=mark_started,
            on_finished=mark_finished,
            should_stop=lambda: str(store.get_mission(mission_id)["status"]) in VERIFIER_STOP_STATUSES,
            on_tick=progress.tick if progress is not None else None,
            stop_check_seconds=VERIFIER_STOP_CHECK_SECONDS,
        )
        output = run_result["output"].decode("utf-8", errors="replace")
        exit_code = int(run_result["exit_code"])
        reason = "interrupted" if run_result.get("interrupted") else "timeout" if run_result["timed_out"] else "output-too-large" if run_result["output_truncated"] else "nonzero-exit" if exit_code else "invalid-result"
    except OSError as exc:
        log_path.touch(mode=0o600, exist_ok=True)
        os.chmod(log_path, 0o600)
        run_result = {"exit_code": None, "timed_out": False, "output": b"", "output_size": 0, "output_sha256": hashlib.sha256(b"").hexdigest(), "elapsed_seconds": 0.0, "output_truncated": False}
        output = ""
        exit_code = None
        reason = f"launch-failed: {exc}"
    finally:
        if not managed_finished:
            store.finish_managed_process(
                managed_process_id,
                exit_code=None,
                status="UNCERTAIN" if managed_started else "FAILED",
            )
        # The context contains the mission and task prompts. It is only an
        # invocation input; the immutable result log and digest are retained.
        try:
            context_path.unlink()
        except FileNotFoundError:
            pass
    outcome: dict[str, Any] = {  # type: ignore[no-redef]  # the name is already bound earlier in this function
        "status": "VERIFYING",
        "passed": False,
        "reason": reason,
        "exit_code": exit_code,
        "elapsed_seconds": run_result["elapsed_seconds"],
        "logs_path": str(log_path),
        "revision": int(task["revision"]),
        "output_sha256": run_result["output_sha256"],
        "output_size": run_result["output_size"],
    }
    if exit_code == 0 and not run_result["output_truncated"] and not run_result.get("interrupted"):
        try:
            try:
                payload = json.loads(output) if output.strip() else {}
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if payload.get("passed") is False:
                raise ValueError("verifier reported passed: false")
            summary = str(payload.get("summary") or output.strip() or "verifier exited successfully")[:2000]
            artifacts = _artifact_records(Path(mission["cwd"]), payload.get("artifacts", []))
            evidence_payload = {
                "mission_id": mission_id,
                "task_id": task_id,
                "revision": int(task["revision"]),
                "summary": summary,
                "artifacts": artifacts,
                "output_sha256": run_result["output_sha256"],
            }
            digest = hashlib.sha256(json.dumps(evidence_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            outcome.update(status="COMPLETED", passed=True, reason="passed", summary=summary, artifacts=artifacts, digest=digest)
            try:
                store.verify_task(
                    task_id,
                    evidence=f"Configured verifier passed: {summary}",
                    source="verifier",
                    metadata={"digest": digest, "artifacts": artifacts, "logs_path": str(log_path)},
                )
            except TransitionError:
                current = store.get_task(task_id)
                outcome.update(status=current["status"], passed=False, reason="task-changed-during-verification")
            else:
                from .bridge_publish import commit_task

                # Bridge commits (and pushes, per the mission's policy) itself; a failure holds the mission.
                outcome["committed"] = commit_task(store, store.get_mission(mission_id), store.get_task(task_id), summary)
            return outcome
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            outcome["reason"] = f"invalid-result: {exc}"
    store.record_verification_attempt(task_id, outcome)
    return outcome


def _runtime_directory(mission_id: str) -> Path:
    directory = default_state_dir() / "runtime" / f"mission-{mission_id}"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"Bridge runtime directory must be private: {directory}")
    return directory


def _session_name(mission_id: str) -> str:
    return f"mission-{mission_id}"


def _process_start_token(process_pid: int) -> str:
    info = _proc_process_info(int(process_pid))
    return info["start"] if info and info["state"] != "Z" else ""


def _proc_process_info(process_pid: int) -> dict[str, Any] | None:
    try:
        raw = read_proc_text(f"/proc/{int(process_pid)}/stat")
        tail = raw[raw.rfind(")") + 2:].split()
        if len(tail) <= 19:
            return None
        boot = boot_id()
        return {
            "pid": int(process_pid),
            "state": tail[0],
            "ppid": int(tail[1]),
            "pgid": int(tail[2]),
            "start": f"{boot}:{tail[19]}" if boot else "",
        }
    except (OSError, ValueError, IndexError):
        return None


def _current_owned_tree(root_pid: int, root_start: str) -> dict[int, dict[str, Any]]:
    """``_owned_process_tree`` for repeated polling: follows child lists instead of scanning all of ``/proc``.

    Falls back to the scan when the kernel does not provide child lists or the
    root is not a live process. A root whose start token changed is refused,
    exactly as the scan refuses it.
    """
    root = _proc_process_info(root_pid)
    if root is None or child_pids(root_pid) is None:
        return _owned_process_tree(root_pid, root_start)
    if root["start"] != root_start:
        raise PermissionError("provider PID no longer matches its persisted process identity")
    owned: dict[int, dict[str, Any]] = {root_pid: root}
    pending = [root_pid]
    while pending:
        children = child_pids(pending.pop())
        if children is None:
            return _owned_process_tree(root_pid, root_start)
        for child_pid in children:
            if child_pid in owned:
                continue
            info = _proc_process_info(child_pid)
            if info and info["start"]:
                owned[child_pid] = info
                pending.append(child_pid)
    return owned


def _process_group_absent(process_group: int) -> bool:
    """True when no process, not even an unreaped zombie, belongs to the group (one syscall)."""
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _owned_process_tree(root_pid: int, root_start: str, *, _rescanned: bool = False) -> dict[int, dict[str, Any]]:
    """Snapshot a process and its current descendants with /proc start tokens.

    A root that is missing from the scan while the process is alive had an unreadable identity: it is read
    again (bounded), and one that stays unreadable raises ``PermissionError`` instead of yielding an empty tree.
    """
    try:
        entries = os.scandir("/proc")
    except OSError as exc:
        raise RuntimeError("cannot inspect /proc to verify owned provider descendants") from exc
    processes: dict[int, dict[str, Any]] = {}
    with entries:
        for entry in entries:
            if entry.name.isdigit():
                info = _proc_process_info(int(entry.name))
                if info and info["start"]:
                    processes[int(entry.name)] = info
    root = processes.get(root_pid)
    if root and root["start"] != root_start:
        raise PermissionError("provider PID no longer matches its persisted process identity")
    if root is None:
        if not _settled_process_start_token(root_pid) and _process_alive_but_unverifiable(root_pid):
            raise PermissionError("provider PID is alive but its persisted process identity cannot be read")
        if not _rescanned and _process_start_token(root_pid):
            return _owned_process_tree(root_pid, root_start, _rescanned=True)  # readable now: scan again
        return {}
    children: dict[int, list[int]] = {}
    for pid, info in processes.items():
        children.setdefault(int(info["ppid"]), []).append(pid)
    owned: dict[int, dict[str, Any]] = {root_pid: root}
    pending = [root_pid]
    while pending:
        parent = pending.pop()
        for child_pid in children.get(parent, []):
            if child_pid in owned:
                continue
            owned[child_pid] = processes[child_pid]
            pending.append(child_pid)
    return owned


def _signal_owned_process_tree(processes: dict[int, dict[str, Any]], sig: int) -> None:
    """Signal verified process groups where possible, otherwise exact PIDs."""
    group_leaders = {
        int(info["pgid"]): (int(pid), str(info["start"]))
        for pid, info in processes.items()
        if int(info["pgid"]) == int(pid)
    }
    signalled: set[int] = set()
    for process_group, (leader_pid, leader_start) in group_leaders.items():
        if _process_start_token(leader_pid) != leader_start:
            continue
        try:
            os.killpg(process_group, sig)
            signalled.add(process_group)
        except ProcessLookupError:
            pass
    for pid, info in processes.items():
        if int(info["pgid"]) in signalled:
            continue
        if _process_start_token(int(pid)) != str(info["start"]):
            continue
        try:
            os.kill(int(pid), sig)
        except ProcessLookupError:
            pass


def terminate_managed_processes(store: BridgeStore, mission_id: str) -> None:
    """Terminate persisted verifier groups before controller stop or restart."""
    for process in store.unresolved_managed_processes(mission_id):
        process = store.get_managed_process(str(process["id"]))
        if process["status"] not in {"STARTING", "RUNNING"}:
            continue
        pid = process.get("process_pid")
        expected = str(process.get("process_start") or "")
        if not pid or not expected:
            raise RuntimeError(
                f"managed {process['kind']} process {process['id']} has no verified identity; refusing stop/recovery"
            )
        process_pid = int(pid)
        current = _settled_process_start_token(process_pid)
        status = "UNCERTAIN"
        if current == expected:
            try:
                _terminate_owned_process_group(process_pid, expected)
                status = "TERMINATED"
            except PermissionError:
                # It may have exited between the preflight and signal check.
                # A live process with changed identity remains a hard refusal.
                after = _settled_process_start_token(process_pid)
                if after or _process_alive_but_unverifiable(process_pid):
                    raise
        elif not current and _process_alive_but_unverifiable(process_pid):
            raise PermissionError(f"managed process pid {process_pid} is alive but its identity cannot be verified")
        try:
            store.finish_managed_process(process["id"], exit_code=None, status=status)
        except TransitionError:
            # The verifier may have reported its exit while teardown was
            # waiting for the process group. Preserve that committed result.
            latest = store.get_managed_process(process["id"])
            if latest["status"] in {"STARTING", "RUNNING"}:
                raise


def terminate_active_provider_groups(store: BridgeStore, mission_id: str) -> bool:
    """Stop the provider process groups of this mission's unresolved operations.

    Called when the controller leaves through an exception, before the
    operations are reconciled and the mission is marked FAILED. Never raises:
    a group that cannot be stopped is recorded as a ``provider-orphaned`` event
    (pid and start token) so the next controller start and the operator can find
    it. Returns True when every recorded group is gone.
    """
    clean = True
    try:
        operations = [
            dict(row)
            for row in store.db.execute(
                "SELECT * FROM operations WHERE mission_id=? AND status IN ('INTENT','PREPARED','RUNNING')",
                (mission_id,),
            )
        ]
    except Exception:  # noqa: BLE001 - the database may be the reason the controller failed
        return False
    for operation in operations:
        process_pid = operation.get("process_pid")
        process_start = operation.get("process_start")
        if not process_pid or not process_start:
            continue
        try:
            _terminate_owned_process_group(int(process_pid), str(process_start))
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            clean = False
            try:
                store.record_runtime_event(mission_id, "provider-orphaned", {
                    "operation_id": operation["id"],
                    "process_pid": int(process_pid),
                    "process_start": str(process_start),
                    "reason": f"{type(exc).__name__}: {exc}"[:500],
                })
            except Exception:  # noqa: BLE001
                pass
    try:
        terminate_managed_processes(store, mission_id)
    except Exception:  # noqa: BLE001
        clean = False
    return clean


def _process_alive_but_unverifiable(process_pid: int) -> bool:
    """Distinguish a vanished process from one whose /proc identity is unreadable."""
    try:
        raw = read_proc_text(f"/proc/{process_pid}/stat")
    except FileNotFoundError:
        return False
    except OSError:
        try:
            os.kill(process_pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    tail = raw[raw.rfind(")") + 2:].split()
    return bool(tail and tail[0] != "Z")


def provider_operations_to_check(store: BridgeStore, mission_id: str) -> list[dict[str, Any]]:
    """Operations whose provider process may still be alive and must be checked before replacement work.

    Unresolved operations, plus UNCERTAIN ones that kept a recorded process identity: a recovery that was
    refused or failed part way marked its operations UNCERTAIN, and the next attempt must still see them.
    A recorded identity that no longer matches a live process is skipped, so old rows cost one ``/proc`` read.
    """
    return [
        dict(row)
        for row in store.db.execute(
            "SELECT * FROM operations WHERE mission_id=? AND (status IN ('INTENT','PREPARED','RUNNING') OR "
            "(status='UNCERTAIN' AND process_pid IS NOT NULL AND process_start IS NOT NULL AND process_start!='')) "
            "ORDER BY rowid DESC LIMIT 50",
            (mission_id,),
        )
    ]


IDENTITY_READ_ATTEMPTS = 5
IDENTITY_READ_DELAY_SECONDS = 0.02


def _settled_process_start_token(process_pid: int) -> str:
    """The process start token, read again while the process is alive but its identity could not be read.

    An empty token has two causes: the process is gone (or a zombie), or ``/proc`` could not be read for a
    moment (a descriptor limit, a process that is being torn down). Refusing at the first unreadable result
    turned the second cause into a refusal to stop a process that is ours. Only an identity that stays
    unreadable for the whole bounded wait is treated as unverifiable.
    """
    token = _process_start_token(process_pid)
    for _attempt in range(IDENTITY_READ_ATTEMPTS - 1):
        if token or not _process_alive_but_unverifiable(process_pid):
            break
        time.sleep(IDENTITY_READ_DELAY_SECONDS)
        token = _process_start_token(process_pid)
    return token


def _terminate_owned_process_group(process_pid: int, process_start: str, *, timeout: float = 2.0) -> None:
    if process_pid < 2 or not process_start:
        raise PermissionError("refusing to signal a process whose persisted identity does not match")
    current = _settled_process_start_token(process_pid)
    if current != process_start:
        if not current and not _process_alive_but_unverifiable(process_pid):
            return  # already exited (no /proc entry, or an unreaped zombie): nothing to signal
        raise PermissionError("refusing to signal a process whose persisted identity does not match")
    try:
        if os.getpgid(process_pid) != process_pid:
            raise PermissionError("owned provider process is not a process-group leader")
    except ProcessLookupError:
        return
    owned = _owned_process_tree(process_pid, process_start)
    if not owned:
        return
    _signal_owned_process_tree(owned, signal.SIGTERM)
    deadline = time.monotonic() + max(0.05, timeout)
    while time.monotonic() < deadline:
        owned_now = _current_owned_tree(process_pid, process_start)
        owned.update(owned_now)
        _signal_owned_process_tree(owned_now, signal.SIGTERM)
        if (_process_group_absent(process_pid) or not _live_process_group_members(process_pid)) and not _owned_process_records_alive(owned):
            return
        time.sleep(0.05)
    owned_now = _current_owned_tree(process_pid, process_start)
    owned.update(owned_now)
    _signal_owned_process_tree(owned, signal.SIGKILL)
    if (_process_group_absent(process_pid) or not _live_process_group_members(process_pid)) and not _owned_process_records_alive(owned):
        return
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        owned_now = _current_owned_tree(process_pid, process_start)
        owned.update(owned_now)
        _signal_owned_process_tree(owned, signal.SIGKILL)
        if (_process_group_absent(process_pid) or not _live_process_group_members(process_pid)) and not _owned_process_records_alive(owned):
            return
        time.sleep(0.05)
    raise TimeoutError(f"owned process tree rooted at {process_pid} did not exit after SIGKILL")


def _owned_process_records_alive(processes: dict[int, dict[str, Any]]) -> bool:
    for pid, info in processes.items():
        current = _proc_process_info(int(pid))
        if current and current["state"] != "Z" and current["start"] == info["start"]:
            return True
    return False


def _live_process_group_members(process_group: int) -> list[int]:
    """List non-zombie members while the group ID is still allocated."""
    members: list[int] = []
    try:
        entries = os.scandir("/proc")
    except OSError:
        # If procfs cannot establish that the group is gone, fail closed and
        # let the bounded termination path report its timeout.
        return [process_group]
    with entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = Path(entry.path, "stat").read_text(encoding="ascii")
                fields = raw[raw.rfind(")") + 2:].split()
                if len(fields) > 2 and fields[0] != "Z" and int(fields[2]) == process_group:
                    members.append(int(entry.name))
            except (OSError, ValueError):
                continue
    return members


def _ready_file(runtime: Path) -> Path:
    return runtime / "controller-ready.json"


def _write_controller_ready(ready: Path, startup_token: str, status: str, *, tmux: bool = False) -> None:
    payload = {
        "pid": os.getpid(),
        "process_start": _process_start_token(os.getpid()),
        "startup_token": startup_token,
        "status": status,
        "tmux": bool(tmux),
    }
    temporary = ready.with_name(f"{ready.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        os.chmod(temporary, 0o600)
        json.dump(payload, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, ready)


def _install_frozen_tool_config(mission: dict[str, Any], runtime: Path) -> None:
    path = runtime / "config.toml"
    # Notification settings are read from the operator's config, which the saved copy does not hold.
    from . import bridge_notify

    os.environ.setdefault(bridge_notify.OPERATOR_CONFIG_ENV, str(bridge_notify.operator_config_path().absolute()))
    content = str(mission["config"].get("frozen_tool_config", ""))
    with path.open("w", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.environ["LLM_TOOLS_CONFIG"] = str(path)


def _provider_station_argv(native_tui: bool, controller_log: Path) -> list[str]:
    if native_tui:
        # Native mode respawns this retained pane only after its prior CLI exits.
        return ["/bin/sh", "-c", "exit 0"]
    # Autonomous mode presents the real headless activity stream in the
    # provider-sized pane while the separate Bridge pane remains interactive.
    return ["tail", "-n", "50", "-F", str(controller_log)]




def _clean_line(text: Any, limit: int = 300) -> str:
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _runtime_source_identity() -> dict[str, Any]:
    """Identify on-disk source bytes and checkout revision at controller startup."""
    package_root = Path(__file__).resolve().parent.parent
    source_files = ("bridge_runtime.py", "bridge_refresh.py", "bridge_power.py", "common.py", "ralph_robin.py", "scheduler.py")
    digest = hashlib.sha256()
    for name in source_files:
        path = package_root / "llm_tools" / name
        try:
            digest.update(name.encode("ascii") + b"\0" + path.read_bytes())
        except OSError:
            digest.update(name.encode("ascii") + b"\0unavailable")
    from .bridge_progress import _git
    from .bridge import package_version

    commit_bytes = _git(package_root, "rev-parse", "--verify", "HEAD")
    status_bytes = _git(package_root, "status", "--porcelain", "--", "llm_tools/bridge_runtime.py", "llm_tools/bridge_refresh.py", "llm_tools/bridge_power.py", "llm_tools/common.py", "llm_tools/ralph_robin.py", "llm_tools/scheduler.py")
    dirty = bool(status_bytes)
    return {
        "module_path": str(Path(__file__).resolve()),
        "package_root": str(package_root),
        "version": package_version()[:40],
        "commit": commit_bytes.decode("ascii", "replace").strip()[:40] if commit_bytes else None,
        "dirty": dirty if status_bytes is not None else None,
        "dirty_hash": digest.hexdigest() if dirty else None,
        "source_sha256": digest.hexdigest(),
        "fingerprint_basis": "source-file-bytes-at-controller-start",
        "source_files": list(source_files),
    }


def _last_logged_error(log_path: Path) -> str:
    """The last ``error:`` line in the tail of the controller log, if the log has one yet."""
    try:
        sys.stderr.flush()
        time.sleep(0.2)  # the log sink drains the controller's stderr pipe asynchronously
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 4096))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    errors = [line.strip() for line in lines if line.strip().startswith("error:")]
    return errors[-1][len("error:"):].strip() if errors else ""


def controller_failure_reason(exc: BaseException, log_path: Path) -> str:
    """One line saying why the controller failed."""
    if isinstance(exc, SystemExit):
        logged = _last_logged_error(log_path)
        return _clean_line(logged or f"ralph-robin exited with status {exc.code}; see {log_path}")
    text = str(exc).strip()
    return _clean_line(text if text else type(exc).__name__)


def record_controller_failure(store: BridgeStore, mission_id: str, reason: str, fix: str = "") -> None:
    """Persist why the controller failed so status and the station can show it; ``fix`` is the command that resolves it."""
    try:
        data = {"reason": _clean_line(reason), "controller_pid": os.getpid()}
        if fix:
            data["fix"] = _clean_line(fix)
        store.record_runtime_event(mission_id, "controller-failed", data)
    except (ValueError, TransitionError, OSError):
        pass  # recording the reason must not mask the failure itself


def rotation_problem(mission: dict[str, Any], providers: str, routes: str) -> str | None:
    """Why this rotation can never launch under the mission's frozen config, or ``None``."""
    from . import bridge_rotation

    conf = bridge_rotation.parse_frozen(mission["config"].get("frozen_tool_config"))
    return bridge_rotation.check_rotation(
        bridge_rotation.frozen_enabled(conf), conf, providers, routes, config_label="", explicit=False,
    )


def station_detach_argv(mission_id: str) -> list[str]:
    """Command the station's tmux server runs whenever a client detaches."""
    package_root = str(Path(__file__).resolve().parent.parent)
    return [
        "env",
        f"LLM_BRIDGE_STATE_DIR={default_state_dir()}",
        "PYTHONPATH=" + os.pathsep.join(filter(None, (package_root, os.environ.get("PYTHONPATH", "")))),
        *python_module_argv("llm_tools.bridge", "_station-gc", "--mission", mission_id, "--exclude-client", "{client}"),
    ]


def close_finished_station(
    store: BridgeStore,
    backend: TmuxTerminalBackend,
    handle: TerminalHandle,
    mission_id: str,
    *,
    exclude_clients: tuple[str, ...] = (),
) -> str:
    """Close the station of a finished mission once nobody is using it.

    Returns ``closed``, ``not-finished``, ``provider-alive`` (a native provider
    process still runs in its pane) or ``clients-attached``. A station that is
    kept is closed later, when its last client detaches (see
    ``station_detach_argv``).
    """
    mission = store.get_mission(mission_id)
    if mission["status"] not in STATION_CLOSING_MISSION_STATUSES:
        return "not-finished"
    if mission["config"].get("native_tui") and backend.pane_runs_provider(handle):
        return "provider-alive"
    if backend.attached_clients(handle, exclude=exclude_clients):
        return "clients-attached"
    backend.stop(handle)
    store.record_runtime_event(mission_id, "station-stopped", {"mission_status": mission["status"], "source": "finished-mission"})
    return "closed"


def gc_finished_station(mission_id: str, exclude_clients: tuple[str, ...] = ()) -> str:
    """Close a finished mission's idle station from outside its controller."""
    lock = _process_controller_lock(mission_id)
    try:
        lock.acquire()
    except BlockingIOError:
        return "controller-active"
    try:
        with BridgeStore(store_path()) as store:
            if store.get_mission(mission_id)["status"] not in STATION_CLOSING_MISSION_STATUSES:
                return "not-finished"
            socket = mission_socket_path(mission_id)
            if not socket.exists():
                return "no-station"
            backend = TmuxTerminalBackend()
            try:
                handle = backend.open_existing(socket, _session_name(mission_id))
            except DeadStationError:
                return "no-station"
            return close_finished_station(store, backend, handle, mission_id, exclude_clients=exclude_clients)
    finally:
        lock.release()


# Liveness probes in other processes briefly hold the lock; wait them out
# before concluding that another controller owns the mission.
_LOCK_STARTUP_WAIT_SECONDS = 0.5


def _process_controller_lock(mission_id: str) -> MissionLock:
    return MissionLock(default_state_dir() / "locks", mission_id)


def _open_existing(backend: TmuxTerminalBackend, runtime: Path, mission_id: str) -> TerminalHandle | None:
    socket = mission_socket_path(mission_id)
    if not socket.exists():
        return None
    try:
        return backend.open_existing(socket_path=socket, session_name=_session_name(mission_id), bridge_rows=6)
    except DeadStationError:
        # The previous station is gone and its dead socket has been removed.
        return None


def station_server_environment(config: dict[str, Any]) -> dict[str, str]:
    """Environment of the station's tmux server, and so of every pane it starts.

    Credentials of providers this mission cannot use are removed, and so is the
    Bridge package root from PYTHONPATH. Credentials of providers the mission may
    rotate to stay: the launch script of each run removes the ones that belong
    to the other providers.
    """
    from . import bridge_rotation

    enabled = bridge_rotation.frozen_enabled(bridge_rotation.parse_frozen(config.get("frozen_tool_config"))).names
    env = common.without_package_root(os.environ)
    doomed = set(common.credential_variables_unused_by(env, enabled))
    return {name: value for name, value in env.items() if name not in doomed}


def ralph_argv(mission: dict[str, Any], runtime: Path, *, providers: str, routes: str) -> list[str]:
    """The ralph-robin arguments for one mission controller.

    Provider workspace-trust dialogs are acknowledged only for a mission created
    with ``--trust-folder``; otherwise a run that stops at one is aborted.
    """
    config = mission.get("config") or {}
    argv = [
        "--prompt", mission["objective"],
        "--cwd", mission["cwd"],
        "--providers", providers,
        "--max-iterations", "0",
        "--max-duration", "0",
        "--min-iteration-seconds", "0",
        "--log-dir", str(runtime / "ralph-logs"),
        "--state-file", str(runtime / "ralph-state.json"),
        "--auto-confirm" if config.get("trust_folder") else "--no-auto-confirm",
    ]
    if routes:
        argv.extend(["--routes", routes])
    command_template = str(config.get("command_template", ""))
    if command_template:
        argv.extend(["--command-template", command_template])
        owners = str(config.get("command_template_providers", ""))
        if owners:
            argv.extend(["--command-template-providers", owners])
    return argv


def run_controller(mission_id: str, *, headless: bool = False, native_tui: bool = False, background: bool = False, providers: str | None = None, routes: str | None = None, startup_token: str = "") -> int:
    """Own one mission until it is completed, stopped, or requires recovery."""
    notifiers: list[Notifier] = []
    try:
        return _own_mission(mission_id, notifiers, headless=headless, native_tui=native_tui, background=background,
                            providers=providers, routes=routes, startup_token=startup_token)
    finally:
        for notifier in notifiers:  # after the lock is released, so a new start is not kept waiting
            notifier.stop()


def _own_mission(mission_id: str, notifiers: list[Notifier], *, headless: bool, native_tui: bool, background: bool, providers: str | None, routes: str | None, startup_token: str) -> int:
    lock = _process_controller_lock(mission_id)
    try:
        lock.acquire(timeout=_LOCK_STARTUP_WAIT_SECONDS)
    except BlockingIOError:
        return 2
    # The lock file is the durable record of who owns the mission: it is written
    # while the lock is held, so it cannot go missing or stale the way
    # controller-ready.json can.
    try:
        lock.write_owner({"pid": os.getpid(), "process_start": _process_start_token(os.getpid()), "startup_token": startup_token})
    except OSError:
        pass  # best effort: controller-ready.json still carries the identity
    runtime = _runtime_directory(mission_id)
    ready = _ready_file(runtime)
    try:
        ready.unlink()
    except FileNotFoundError:
        pass

    with lock, BridgeStore(store_path()) as store:
        mission = store.get_mission(mission_id)
        # Recovery must use the mode that owned the previous station. A new
        # explicit mode takes effect only after old owned resources are cleaned
        # up successfully, then becomes durable before new provider work.
        prior_headless = bool(mission["config"].get("headless", False))
        prior_native_tui = bool(mission["config"].get("native_tui", False))
        if headless and native_tui:
            raise ValueError("--headless and --native cannot be combined")
        if headless:
            effective_headless, effective_native_tui = True, False
        elif native_tui:
            effective_headless, effective_native_tui = False, True
        elif background:
            effective_headless, effective_native_tui = False, False
        else:
            effective_headless, effective_native_tui = prior_headless, prior_native_tui
        headless, native_tui = effective_headless, effective_native_tui
        providers = str(providers or mission["config"].get("providers", "claude,codex,opencode"))
        routes = str(mission["config"].get("routes", "")) if routes is None else str(routes)
        interrupted = provider_operations_to_check(store, mission_id)
        interrupted_managed = store.unresolved_managed_processes(mission_id)
        # A controller crash does not kill a native tmux pane or a detached
        # headless process group. Resolve those exact owned identities before
        # creating a replacement controller/station. The checks run before the
        # operations are marked UNCERTAIN: a refusal or a failed termination
        # leaves them unresolved, so the next start repeats the check instead
        # of finding nothing to check and starting replacement work.
        prior_handle: TerminalHandle | None = None
        if not prior_headless and shutil.which("tmux"):
            prior_handle = _open_existing(TmuxTerminalBackend(), runtime, mission_id)
            if prior_handle is not None:
                TmuxTerminalBackend().stop(prior_handle)
        terminated_pids: set[int] = set()
        for operation in interrupted:
            process_pid = operation.get("process_pid")
            process_start = operation.get("process_start")
            if process_pid and process_start and int(process_pid) not in terminated_pids:
                # A different start token at that PID means the recorded provider is gone and the PID
                # was reused: there is nothing to signal, and the unrelated process is never touched.
                if _process_start_token(int(process_pid)) == str(process_start):
                    _terminate_owned_process_group(int(process_pid), str(process_start))
                terminated_pids.add(int(process_pid))
            elif operation["status"] == "RUNNING" and (prior_headless or prior_handle is None):
                way_out = f"llm-bridge stop --force --mission {mission_id[:8]}"
                refusal = f"cannot prove identity of surviving provider operation {operation['id']}; refusing to start replacement work"
                record_controller_failure(store, mission_id, refusal + " while a provider may run", way_out)
                raise RuntimeError(f"{refusal} · if no provider is running, acknowledge that with: {way_out}, then start again")
        # Ownership is established before recovery. An unresolved operation is
        # uncertain; its task is blocked and is never replayed automatically.
        store.reconcile_interrupted_operations(mission_id)
        if interrupted_managed:
            terminate_managed_processes(store, mission_id)
        for command in store.pending_commands(mission_id):
            store.finish_command(command["id"], status="REJECTED", result={"error": "controller restarted; queued command was not replayed"})
        store.release_declined_tasks(mission_id)
        store.release_interrupted_tasks(mission_id)
        mission = store.get_mission(mission_id)
        if mission["status"] in {"CREATED", "PAUSED", "STOPPED", "FAILED"}:
            store.set_mission_status(mission_id, "RUNNING")
        elif mission["status"] == "STOPPING":
            # The previous controller may have exited before finalizing its
            # transition. Its station cleanup was attempted above; only now
            # is STOPPED truthful.
            store.set_mission_status(mission_id, "STOPPED")
            _write_controller_ready(ready, startup_token, "STOPPED")
            return 0
        elif mission["status"] in FINISHED_MISSION_STATUSES:
            _write_controller_ready(ready, startup_token, mission["status"])
            return 0

        notifier = start_for_controller(mission_id, store_path(), runtime, load_notify_config())
        if notifier is not None:
            notifiers.append(notifier)
        backend: TmuxTerminalBackend | None = None
        handle: TerminalHandle | None = None
        try:
            # A start that names a different rotation changes the mission's saved
            # rotation; record it so the Activity view shows the change.
            store.set_rotation(mission_id, providers=providers, routes=routes, source="start")
            mission = store.set_mission_config_values(
                mission_id,
                {"headless": headless, "native_tui": native_tui},
                event_kind="controller-config",
            )
            prior_headless = bool(mission["config"].get("headless", False))

            _install_frozen_tool_config(mission, runtime)
            problem = rotation_problem(mission, providers, routes)
            if problem:
                record_controller_failure(store, mission_id, problem, f"llm-bridge rotation --mission {mission_id[:8]} --set LIST")
                store.set_mission_status(mission_id, "FAILED")
                print(f"controller failure: {problem}", file=sys.stderr, flush=True)
                return 2
            if not headless:
                if not shutil.which("tmux"):
                    record_controller_failure(store, mission_id, "tmux is required for native mode; retry with --mode headless")
                    store.set_mission_status(mission_id, "FAILED")
                    raise RuntimeError("tmux is required for native mode; retry with --mode headless")
                backend = TmuxTerminalBackend()
                handle = _open_existing(backend, runtime, mission_id)
                if handle is None:
                    controller_log = runtime / "controller.log"
                    controller_log.touch(mode=0o600, exist_ok=True)
                    os.chmod(controller_log, 0o600)
                    bridge_argv = rooted_module_argv("llm_tools.bridge", "console", "--mission", mission_id)
                    handle = backend.start(
                        provider_argv=_provider_station_argv(native_tui, controller_log),
                        bridge_argv=bridge_argv,
                        picker_argv=rooted_module_argv("llm_tools.bridge", "missions", "--pick", "--from", mission_id),
                        cwd=mission["cwd"],
                        socket_path=mission_socket_path(mission_id),
                        session_name=_session_name(mission_id),
                        size=(120, 40),
                        server_env=station_server_environment(mission["config"]),
                    )

            if backend is not None and handle is not None:
                try:
                    backend.set_detach_command(handle, station_detach_argv(mission_id))
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass  # without the hook a finished station is closed by `llm-bridge stop`
            _write_controller_ready(ready, startup_token, "RUNNING", tmux=bool(handle))
            actual_mode = "native" if native_tui else "headless" if headless else "background"
            store.record_runtime_event(mission_id, "controller-mode", {
                "verified": True,
                "actual_mode": actual_mode,
                "controller_pid": os.getpid(),
                "process_start": _process_start_token(os.getpid()) or None,
                "runtime_source": _runtime_source_identity(),
                **common.diagnostic_clock_fields(),
            })
        except BaseException as exc:
            # The mission is RUNNING here: a failure of the setup must not leave it that way with no controller.
            if store.get_mission(mission_id)["status"] in CONTROLLED_MISSION_STATUSES:
                record_controller_failure(store, mission_id, controller_failure_reason(exc, runtime / "controller.log"))
                store.set_mission_status(mission_id, "FAILED")
            if backend is not None and handle is not None:
                try:
                    backend.stop(handle)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass  # the station is a courtesy of a mission that already failed
            raise
        refresh_worker: CapacityRefreshWorker | None = None
        try:
            configured_routes = routes.split(",") if routes else providers.split(",")
            handoff_budget = max(2, len([item for item in configured_routes if item.strip()]) * 2)
            hooks = BridgeMissionHooks(mission_id, handle=handle, headless=headless, native_tui=native_tui, max_provider_failures=handoff_budget, controller_logs=runtime / "controller.log")
            hooks.bind(store)
            hooks.applied_rotation = (providers, routes)
            hooks.operator_start = True
            refresh_worker = CapacityRefreshWorker(
                mission_id,
                store_path(),
                interval_seconds=int(mission["config"].get("capacity_refresh_seconds", 60)),
                initial_refresh_delay_seconds=0,
                progress=hooks.progress,
            )
            refresh_worker.start()
            argv = ralph_argv(mission, runtime, providers=providers, routes=routes)
            from . import ralph_robin

            return ralph_robin.main(argv, bridge_hooks=hooks)
        except BaseException as exc:
            if not native_tui:
                # The headless provider runs in its own process group and would
                # otherwise keep editing the worktree after the mission is FAILED.
                terminate_active_provider_groups(store, mission_id)
            store.reconcile_interrupted_operations(mission_id)
            current = store.get_mission(mission_id)
            # An error after the operator asked to stop is a consequence of the stop, not a mission
            # failure: `stop --force` marks the running operation UNCERTAIN and removes its station
            # while this controller may still be launching it, so the launch raises. The cleanup below
            # completes the requested STOPPING -> STOPPED transition; the error stays in the controller log.
            if current["status"] in CONTROLLED_MISSION_STATUSES and current["status"] != "STOPPING":
                record_controller_failure(store, mission_id, controller_failure_reason(exc, runtime / "controller.log"))
                store.set_mission_status(mission_id, "FAILED")
            print(f"controller failure: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return int(exc.code) if isinstance(exc, SystemExit) and isinstance(exc.code, int) else 1
        finally:
            if refresh_worker is not None:
                refresh_worker.stop()
            current = store.get_mission(mission_id)
            # Confirm the managed terminal station is gone before claiming the
            # stop boundary. A cleanup error deliberately leaves STOPPING and
            # keeps the socket/config coordinates available for retry.
            if backend is not None and handle is not None and current["status"] in {"STOPPING", "CANCELLED"}:
                backend.stop(handle)
                handle = None
            if current["status"] == "STOPPING":
                store.set_mission_status(mission_id, "STOPPED")
                current = store.get_mission(mission_id)
            if current["status"] == "RUNNING":
                store.record_runtime_event(mission_id, "controller-exited-unexpectedly", {
                    "reason": "controller returned while the mission remained RUNNING",
                })
                record_controller_failure(store, mission_id, "the controller stopped while the mission was still running")
                store.set_mission_status(mission_id, "FAILED")
                current = store.get_mission(mission_id)
            if backend is not None and handle is not None and current["status"] in {"STOPPED", "CANCELLED"}:
                backend.stop(handle)
            elif backend is not None and handle is not None and current["status"] in {"COMPLETED", "FAILED"}:
                # Close the finished mission's station unless someone is still
                # attached; the client-detached hook closes it later.
                try:
                    close_finished_station(store, backend, handle, mission_id)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass


def _recorded_failure(mission_id: str) -> tuple[str, str]:
    """``(reason, fix command)`` from the latest controller-failed event; empty strings when none."""
    try:
        with BridgeStore(store_path()) as store:
            row = store.db.execute(
                "SELECT data_json FROM events WHERE mission_id=? AND kind='controller-failed' ORDER BY id DESC LIMIT 1", (mission_id,)
            ).fetchone()
        data = json.loads(row[0]) if row else {}
    except (OSError, ValueError, TypeError):
        return "", ""
    return str(data.get("reason") or ""), str(data.get("fix") or "")


# Longest a second `start` waits for the first one to finish launching its controller
# (the launcher waits up to 15 s for readiness while it holds the start lock).
_START_LOCK_WAIT_SECONDS = 20.0


def launch_controller(
    mission_id: str,
    *,
    headless: bool | None = None,
    providers: str | None = None,
    routes: str | None = None,
    native_tui: bool | None = None,
    attach: bool = True,
) -> int:
    """Start a detached mission owner, then attach the terminal if interactive.

    Launches for one mission are serialized by a short-lived start lock that is
    held from the controller-lock probe until the new controller reports ready.
    Without it, two concurrent launchers both see the controller lock free
    (each releases it right after the probe) and both spawn a controller.
    """
    start_lock = MissionLock(default_state_dir() / "locks", mission_id, kind="start")
    try:
        start_lock.acquire(timeout=_START_LOCK_WAIT_SECONDS)
    except BlockingIOError:
        short = mission_id[:8]
        raise RuntimeError(f"another start of mission {short} is still in progress; wait for it, then check: llm-bridge status --mission {short}") from None
    try:
        return _launch_controller_locked(
            mission_id, start_lock, headless=headless, providers=providers, routes=routes, native_tui=native_tui, attach=attach,
        )
    finally:
        start_lock.release()


def _launch_controller_locked(
    mission_id: str,
    start_lock: MissionLock,
    *,
    headless: bool | None,
    providers: str | None,
    routes: str | None,
    native_tui: bool | None,
    attach: bool = True,
) -> int:
    if native_tui is True and headless is True:
        raise ValueError("--headless and --native cannot be combined")
    with BridgeStore(store_path()) as store:
        mission = store.get_mission(mission_id)
        saved_headless = bool(mission["config"].get("headless", False))
        saved_native = bool(mission["config"].get("native_tui", False))
    if headless is None and native_tui is None:
        headless, native_tui = saved_headless, saved_native
    elif headless is True:
        headless, native_tui = True, False
    elif native_tui is True:
        headless, native_tui = False, True
    else:
        headless, native_tui = bool(headless), bool(native_tui)
    if native_tui and headless:
        raise ValueError("--headless and --native cannot be combined")
    if not headless and not shutil.which("tmux"):
        raise RuntimeError("tmux is required for native mode; retry with --mode headless")
    lock = _process_controller_lock(mission_id)
    try:
        lock.acquire(timeout=_LOCK_STARTUP_WAIT_SECONDS)
    except BlockingIOError:
        start_lock.release()  # nothing is being launched; the attach below can block for long
        # A controller that is already running is holding a task after the operator
        # declined the provider's trust prompt: starting again releases it.
        with BridgeStore(store_path()) as store:
            released = store.release_declined_tasks(mission_id)
        if released:
            label = ", ".join(str(ordinal) for ordinal in released)
            print(f"mission {mission_id[:8]} · released task {label} · the provider starts again", file=sys.stderr)
            return 0
        if attach and not headless and sys.stdin.isatty() and sys.stdout.isatty():
            runtime = _runtime_directory(mission_id)
            backend = TmuxTerminalBackend()
            handle = _open_existing(backend, runtime, mission_id)
            if handle is not None:
                return backend.attach(handle)
        from .bridge_wording import current_surface

        if current_surface() == "console":
            print(f"mission {mission_id[:8]} is already running · /status shows what it waits for", file=sys.stderr)
        else:
            print(f"mission {mission_id[:8]} already has a controller; use: llm-bridge attach --mission {mission_id[:8]} or llm-bridge status --mission {mission_id[:8]}", file=sys.stderr)
        return 2
    lock.release()

    with BridgeStore(store_path()) as store:
        mission = store.get_mission(mission_id)
        if providers:
            providers_value = providers
        else:
            providers_value = str(mission["config"].get("providers", "claude,codex,opencode"))
        if routes is not None:
            routes_value = routes  # an empty string is an explicit "no routes" for this start
        else:
            routes_value = str(mission["config"].get("routes", ""))
    if native_tui:
        from . import config as toolconfig
        from .bridge_rotation import native_refusal

        refusal = native_refusal(toolconfig.load_config(), providers_value, routes_value)
        if refusal:
            raise ValueError(refusal + " · or start with --mode background or headless")
    runtime = _runtime_directory(mission_id)
    log_path = runtime / "controller.log"
    ready = _ready_file(runtime)
    try:
        ready.unlink()
    except FileNotFoundError:
        pass
    startup_token = secrets.token_hex(16)
    env = os.environ.copy()
    env.pop("LLM_BRIDGE_MANAGED", None)  # a controller is the operator, never a managed provider
    env["LLM_BRIDGE_STATE_DIR"] = str(default_state_dir())
    package_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (package_root, env.get("PYTHONPATH", ""))))
    command = python_module_argv("llm_tools.bridge", "_controller", "--mission", mission_id, "--providers", providers_value, "--startup-token", startup_token)
    command += ["--routes", routes_value]
    if headless:
        command.append("--headless")
    if native_tui:
        command.append("--native")
    if not headless and not native_tui:
        command.append("--background")  # explicit, so a saved Native mode does not win over this start's Background
    with log_path.open("ab") as log:
        os.chmod(log_path, 0o600)
        proc = subprocess.Popen(command, cwd=mission["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True)

    short = mission_id[:8]
    ready_status = ""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if ready.is_file():
            try:
                status = json.loads(ready.read_text(encoding="utf-8"))
                if int(status.get("pid", -1)) == proc.pid and status.get("startup_token") == startup_token and status.get("status") in {"RUNNING", "COMPLETED", "STOPPED", "CANCELLED"}:
                    ready_status = str(status["status"])
                    break
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        if proc.poll() is not None:
            reason, fix = _recorded_failure(mission_id)
            if reason:
                hint = f" · fix it with: {fix}" if fix else ""
                raise RuntimeError(f"mission {short} could not start: {reason}{hint} · controller log: {log_path}")
            raise RuntimeError(f"mission controller exited with status {proc.returncode}; inspect {log_path}")
        time.sleep(0.05)
    else:
        raise RuntimeError(f"mission controller did not become ready; inspect {log_path}")
    if ready_status != "RUNNING":
        # The controller found nothing to run (a finished or stopping mission); never report that as running.
        raise RuntimeError(f"mission {short} is {ready_status.lower()}, so no provider was started · details: llm-bridge status --mission {short}")
    start_lock.release()  # the controller is up; attaching a terminal can block for long

    if headless or not attach or not (sys.stdin.isatty() and sys.stdout.isatty()):
        if headless:
            print(f"mission {mission_id[:8]} running without a terminal station · inspect with: llm-bridge status --mission {mission_id[:8]} · controller log: {log_path}")
        else:
            print(f"mission {mission_id[:8]} running · attach with: llm-bridge attach --mission {mission_id[:8]} · when the provider finishes, llm-bridge status --mission {mission_id[:8]} shows how to approve · controller log: {log_path}")
        return 0
    backend = TmuxTerminalBackend()
    handle = _open_existing(backend, runtime, mission_id)
    if handle is None:
        with BridgeStore(store_path()) as store:
            final = store.get_mission(mission_id)["status"]
        if final in STATION_CLOSING_MISSION_STATUSES:
            print(f"mission {mission_id[:8]} {final.lower()}; its station closed on its own · details: llm-bridge status --mission {mission_id[:8]}")
            return 0
        raise RuntimeError(f"mission is running but its terminal station is unavailable; inspect {log_path}")
    return backend.attach(handle)
