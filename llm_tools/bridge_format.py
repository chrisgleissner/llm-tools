"""Human-readable renderings of Bridge CLI results.

The JSON responses stay the stable machine interface. These formatters only
turn the same dictionaries into short terminal text and deliberately leave out
bulky fields such as the frozen tool configuration and full prompts.
"""

from __future__ import annotations

import json
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from .bridge_states import FINISHED_MISSION_STATUSES, OPERATOR_DECLINED_EXIT_CODE, STARTED_MISSION_STATUSES
from .bridge_vocab import mission_mode
from .bridge_vocab import status_label
from . import bridge_verifier_result
from .bridge_wording import NEXT_NOTHING, approval_row, controller_hint, current_surface, finished_next, proposals_row

# Internal rotation reasons (ralph_robin) and their plain-word display forms.
# Only display text changes; event data and JSON keep the internal reason.
_PLAIN_ROTATION_REASONS = {
    "current-usable": "has capacity",
    "advanced-to-usable": "next with capacity",
    "even-burn": "spreading use",
    "all-unusable": "all limits reached",
    "max-runs": "run limit reached",
}


def plain_reason(reason: Any) -> str:
    """Human wording for a rotation reason; unknown reasons pass through unchanged."""
    text = "" if reason is None else str(reason)
    return _PLAIN_ROTATION_REASONS.get(text, text)


_PLAIN_CAPACITY_REASONS = {
    "not-authenticated": "is not signed in",
    "missing-cli": "is not installed",
    "unavailable": "has no usage data",
    "inconclusive-usage": "has no usage data",
    "stale-usage": "has only old usage data",
    "provider-busy": "is low and in use by another mission",
}


def plain_capacity_reason(reason: Any) -> str:
    """Human wording for why a provider's capacity is unknown; other reasons pass through."""
    text = "" if reason is None else str(reason)
    return _PLAIN_CAPACITY_REASONS.get(text, text)


# Exit statuses that Bridge or the scheduler produce itself.  A provider never returns them, so a user
# who searches the provider's documentation for "75" finds nothing; every screen says the meaning instead.
# Only `--json` and `events` also show the number.
_SYNTHETIC_EXITS: dict[int, tuple[str, str, str]] = {
    # code: (short form, full sentence, activity text)
    75: ("stopped by Bridge", "Bridge stopped the provider because it made no progress or was waiting for input",
         "Provider stopped by Bridge (no progress, or waiting for input)"),
    OPERATOR_DECLINED_EXIT_CODE: ("folder trust declined", "you declined the folder-trust prompt",
                                  "Provider stopped (you declined the folder-trust prompt)"),
    130: ("interrupted", "the provider was interrupted", "Provider interrupted"),
    143: ("interrupted", "the provider was interrupted", "Provider interrupted"),
}


def _exit_number(code: Any) -> int | None:
    try:
        return int(str(code).strip())
    except (TypeError, ValueError):
        return None


def exit_short(code: Any) -> str:
    """`stopped by Bridge` for a synthetic status, else `exit N`; for tables and one-line summaries."""
    known = _SYNTHETIC_EXITS.get(_exit_number(code) or -1)
    return known[0] if known else f"exit {code}"


def exit_sentence(code: Any) -> str | None:
    """The full explanation of a synthetic exit status, or None for an ordinary provider exit."""
    known = _SYNTHETIC_EXITS.get(_exit_number(code) or -1)
    return known[1] if known else None


def exit_activity_text(code: Any) -> str | None:
    """Activity wording for a synthetic exit status (``Provider stopped by Bridge (...)``), or None."""
    known = _SYNTHETIC_EXITS.get(_exit_number(code) or -1)
    return known[2] if known else None


def retry_text(failed: dict[str, Any], now: float) -> str:
    """`claude exited with status 1 · next try in 52s` for a provider that Bridge launches again after a failure."""
    name = _clip(failed.get("route") or failed.get("provider") or "the provider", 40)
    known = _SYNTHETIC_EXITS.get(_exit_number(failed.get("exit_code")) or -1)
    ended = f"was {known[0]}" if known else f"exited with status {failed.get('exit_code', '?')}"
    return f"{name} {ended} · next try in {duration(float(failed.get('retry_epoch') or now) - now)}"


NATIVE_STOP_HINT = "Stopping after the provider exits · if it stays open, run `llm-bridge stop --force --mission <id>`"


def nothing_to_pause(status: str, mission_id: Any = None) -> str:
    """A no-op pause. A mission that is already paused says so (exit status 0, like every no-op)."""
    if status == "PAUSED":
        return f"Already paused · mission {short_id(mission_id)} is PAUSED · resume it with: llm-bridge resume"
    return f"Nothing to pause · mission is not running ({status})"


def nothing_to_stop(mission_id: Any, status: str) -> str:
    """Stop never cancels: with no controller the mission just stays saved."""
    next_step = "resume it with: llm-bridge resume" if status == "PAUSED" else "start it with: llm-bridge start"
    lead = "Already stopped" if status == "STOPPED" else "Nothing to stop"
    return f"{lead} · mission {short_id(mission_id)} is saved ({status}) · {next_step}"
_NAME_LIMIT = 40
_TITLE_LIMIT = 70


def short_id(mission_id: Any) -> str:
    return str(mission_id)[:8]


def clipped_name(value: Any) -> str:
    """A mission name as a table shows it (cut to 40 cells)."""
    return _clip(value, _NAME_LIMIT)


def printable(value: Any) -> str:
    """Text safe to write to a raw terminal.

    Control characters (including ESC) become spaces, and surrogates and format
    characters (bidirectional overrides such as U+202E, zero-width marks) are
    removed, so mission names, task titles and agent-written proposals cannot
    inject escape sequences or reorder what the operator reads.
    """
    out: list[str] = []
    for char in str(value):
        category = unicodedata.category(char)
        if category == "Cc":
            out.append(" ")
        elif category not in {"Cs", "Cf"}:
            out.append(char)
    return "".join(out)


# Missions created before the execution policy existed carry no policy settings.
LEGACY_POLICY_TEXT = "defaults (teams and token spend not set)"
_AMENDMENT_ORDER = ("title", "priority", "acceptance", "prompt")


def amendment_text(changes: Any) -> str:
    """An amendment as words (``title: T; priority: 3``), not as a JSON object."""
    if not isinstance(changes, dict) or not changes:
        return "no changes"
    parts = []
    for key in [*_AMENDMENT_ORDER, *sorted(str(item) for item in changes if item not in _AMENDMENT_ORDER)]:
        if key not in changes:
            continue
        value = changes[key]
        if isinstance(value, (list, tuple)):
            parts.append(f"{key}: {len(value)} criteri{'on' if len(value) == 1 else 'a'}" if key == "acceptance" else f"{key}: {len(value)} items")
        else:
            parts.append(f"{key}: {_clip(value, 100)}")
    return "; ".join(parts)


def _clip(value: Any, limit: int) -> str:
    text = " ".join(printable(value).split())
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def _parse_time(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError):
        return None


def duration(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        hours, minutes = divmod(total // 60, 60)
        return f"{hours}h{minutes:02d}m" if minutes else f"{hours}h"
    return f"{total // 86400}d"


def countdown(seconds: float) -> str:
    """Time until an event with two units where useful: ``2d 9h``, ``3h 5m``, ``12m``, ``<1m``."""
    try:
        total = int(seconds)
    except (OverflowError, ValueError):  # infinity or NaN
        return "-"
    if total < 60:
        return "now" if total <= 0 else "<1m"
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def age(value: Any, now: float | None = None) -> str:
    stamp = _parse_time(value)
    if stamp is None:
        return "-"
    delta = (time.time() if now is None else now) - stamp
    return "just now" if delta < 5 else duration(delta) + " ago"


def home_relative(path: Any) -> str:
    text = str(path)
    home = str(Path.home())
    if text == home:
        return "~"
    return "~" + text[len(home):] if home != "/" and text.startswith(home + "/") else text


def table(headers: list[str], rows: list[list[str]]) -> str:
    """Left-aligned columns separated by at least two spaces; last column unpadded."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    def render(cells: list[str]) -> str:
        return "  ".join(cell if index == len(cells) - 1 else cell.ljust(widths[index]) for index, cell in enumerate(cells)).rstrip()
    return "\n".join([render(headers), *(render(row) for row in rows)])


_CONTROLLER_EXPECTED = STARTED_MISSION_STATUSES


def no_controller(item: dict[str, Any]) -> bool:
    """A mission that should have a live controller, but none holds its lock."""
    return str(item.get("status", "")).upper() in _CONTROLLER_EXPECTED and item.get("controller_running") is False


def format_mission_list(missions: list[dict[str, Any]], now: float | None = None) -> str:
    if not missions:
        return "No missions yet · create one with: llm-bridge mission create --prompt \"...\""
    rows = [
        [short_id(item["id"]), (f"INTERRUPTED (was {item.get('status', '?')})" if no_controller(item) else str(item.get("status", "?"))), age(item.get("updated_at"), now), (_clip(item.get("name", ""), _NAME_LIMIT) if sys.stdout.isatty() else " ".join(printable(item.get("name", "")).split())), home_relative(item.get("cwd", "")) + (f" [{item.get('branch')}]" if item.get("isolation") == "worktree" and item.get("branch") else "")]
        for item in missions
    ]
    return table(["ID", "STATUS", "UPDATED", "NAME", "FOLDER"], rows)


def task_number(task: dict[str, Any]) -> Any:
    """The number a person uses for a task: its place within the mission, not the global ID."""
    return task.get("ordinal", task.get("id"))


def format_mission_created(result: dict[str, Any]) -> str:
    mission = result["mission"]
    task = result.get("task") or {}
    mid = short_id(mission["id"])
    config = mission.get("config") or {}
    policy = config.get("team_policy_enabled")
    token_spend = config.get("token_spend")
    suffix = f" · teams {'on' if policy else 'off'} · token spend {token_spend}" if isinstance(policy, bool) and isinstance(token_spend, str) else ""
    verifier = config.get("verifier")
    argv = verifier.get("argv") if isinstance(verifier, dict) else None
    checks = f" · verifier {json.dumps([str(item) for item in argv])}" if argv else ""
    folder = f" in {home_relative(mission['cwd'])}" if mission.get("cwd") else ""
    return f"Created mission {mid} \"{_clip(mission.get('name', ''), _NAME_LIMIT)}\"{folder} · task {task_number(task) or 1}{suffix}{checks} · start with: llm-bridge start --mission {mid}" + uncommitted_notice(mission, "\n")


def uncommitted_notice(mission: dict[str, Any], before: str = "") -> str:
    """What becomes of an isolated mission's work that Bridge does not commit, after ``before``; empty for any other mission."""
    if mission.get("isolation") != "worktree":
        return ""
    from . import bridge_isolation

    if not bridge_isolation.stays_uncommitted(mission):
        return ""
    return (f"{before}{bridge_isolation.back_text(mission)}\n"
            "To have Bridge commit each verified task, create the mission with a verifier and --commit per-task")


def format_mission_settings(value: dict[str, Any]) -> str:
    """The `mission settings` line: review hold, suspend, guidance, then commit, push, budget and any Bridge hold."""
    policy = value.get("execution_policy") or {}
    text = (f"Auto-continue {'on' if value.get('auto_continue') else 'off'} · capacity-wait suspend {'on' if value.get('suspend_when_rate_limited') else 'off'} · "
            f"teams {'on' if policy.get('teams_enabled') else 'off'} · token spend {policy.get('token_spend')}")
    if value.get("commit") is not None:
        text += f" · commit {value['commit']} · push {value.get('push', 'never')}"
    budget = value.get("budget")
    if budget:
        from .bridge_budget import summary

        text += " · budget " + summary(budget)
    if value.get("hold_reason"):
        text += f" · held: {value['hold_reason']}"
    return text


def _hold_text(budget: dict[str, Any], mission_id: str) -> tuple[str, str]:
    """Why Bridge holds the mission with what to do about it, and the command that does it."""
    detail = f" — {budget['hold_detail']}" if budget.get("hold_detail") else ""
    if budget["hold_reason"] == "budget-exhausted":
        command = f"llm-bridge mission set --mission {short_id(mission_id)} --budget-runs N"
        fix = f"raise a limit with: {command} (or --budget-minutes, --budget-provider-changes, --budget-spend)"
    else:
        # `start` leaves a live controller's hold in place; `resume` releases it and runs the setup again.
        verb = "resume" if budget["hold_reason"] == "setup-failed" else "start"
        command = f"llm-bridge {verb} --mission {short_id(mission_id)}"
        change = f", or change the command with: llm-bridge mission set --mission {short_id(mission_id)} --setup CMD" if verb == "resume" else ""
        fix = f"fix the cause{change}, then run: {command}"
    return f"{budget['hold_reason']}{detail} · {fix}", command


def budget_lines(snapshot: dict[str, Any], mission_id: str) -> list[str]:
    """Status lines for commit/push policy, budget usage and a Bridge hold; empty when none applies."""
    from .bridge_budget import summary
    from .bridge_publish import policy_of

    mission = snapshot.get("mission") or {}
    policy = policy_of(mission.get("config"))
    lines: list[str] = []
    if policy["commit"] != "none":
        lines.append(f"Commit      {policy['commit']} · push {policy['push']}")
    budget = snapshot.get("budget")
    if isinstance(budget, dict):
        if budget.get("limits"):
            lines.append("Budget      " + summary(budget["limits"], budget.get("used")))
        if budget.get("hold_reason"):
            reason, _ = _hold_text(budget, mission_id)
            lines.append(f"Held        {reason}")
    return lines


def format_mission_colour(result: dict[str, Any]) -> str:
    """Receipt for `mission colour`."""
    how = "pinned" if result.get("pinned") else "automatic"
    return (f"Mission {short_id(result['mission_id'])} \"{_clip(result.get('name') or '', _NAME_LIMIT)}\" "
            f"colour: {result['number']} ({result['hue']}, {how})")


def format_task_line(task: dict[str, Any]) -> str:
    return f"task {task_number(task)} \"{_clip(task.get('title', ''), _TITLE_LIMIT)}\" · {status_label(task.get('status', '?'))}"


class TaskPage(list):  # type: ignore[type-arg]
    """One page of ``task list``: a plain list (so JSON output is unchanged) that remembers the mission's task total."""

    total: int | None = None
    offset: int = 0


def format_task_list(tasks: list[dict[str, Any]]) -> str:
    total = getattr(tasks, "total", None)
    offset = int(getattr(tasks, "offset", 0) or 0)
    if not tasks:
        if total and offset:
            return f"No tasks at position {offset + 1}; the mission has {total}"
        return "No tasks · add one with: llm-bridge task add --prompt \"...\""
    text = _format_task_rows(tasks)
    if total is not None and len(tasks) < total - offset:
        text += f"\nshowing {len(tasks)} of {total} tasks from position {offset + 1} · llm-bridge task list --all lists every task, --offset N continues"
    return text


TASK_LIST_LEGEND = "RUNS is the place in the run order (1 runs next) · PRIORITY: a higher number runs first · ORDER: a lower number runs first among equal priority"


def _format_task_rows(tasks: list[dict[str, Any]]) -> str:
    rows = [
        [
            str(task_number(task)), status_label(task.get("status", "?")),
            str(task["run_position"]) if task.get("run_position") is not None else "",
            str(task.get("priority", 0)), str(task.get("ordering", "")),
            ",".join(str(item) for item in task.get("depends_on_ordinals", task.get("depends_on")) or []), _clip(task.get("title", ""), _TITLE_LIMIT) + (f" · {failed}" if (failed := bridge_verifier_result.words(task)) else ""),
        ]
        for task in tasks
    ]
    return table(["TASK", "STATUS", "RUNS", "PRIORITY", "ORDER", "AFTER", "TITLE"], rows) + "\n" + TASK_LIST_LEGEND


def pending_amendment_line(pending: dict[str, Any]) -> str:
    text = pending.get("prompt")
    shown = _clip(text, 100) if isinstance(text, str) and text else "changes to " + ", ".join(sorted(str(key) for key in pending))
    return f"pending amendment (applies after the current step): {shown}"


def _evidence_line(item: Any, now: float | None) -> str:
    if not isinstance(item, dict):
        return f"  - {_clip(item, 100)}"
    source = str(item.get("source") or "")
    when = age(item.get("at"), now)
    extras = " · ".join(part for part in (source, when if when != "-" else "") if part)
    return f"  - {_clip(item.get('text', ''), 100)}" + (f" ({extras})" if extras else "")


def format_task_detail(task: dict[str, Any], now: float | None = None) -> str:
    after = task.get("depends_on_ordinals", task.get("depends_on")) or []
    lines = [
        format_task_line(task),
        f"priority {task.get('priority', 0)} (higher runs first) · order {task.get('ordering', 0)} (lower runs first) · revision {task.get('revision', 1)}"
        + (f" · depends on {', '.join(str(item) for item in after)}" if after else ""),
    ]
    failed = bridge_verifier_result.sentence(task, str(task.get("mission_id") or ""))
    if failed:
        lines.append(failed)
    acceptance = task.get("acceptance") or []
    if acceptance:
        lines.append("acceptance:")
        lines.extend(f"  - {_clip(item, 100)}" for item in acceptance)
    if task.get("pending"):
        lines.append(pending_amendment_line(task["pending"]))
    evidence = task.get("evidence") or []
    if evidence:
        lines.append("evidence:")
        lines.extend(_evidence_line(item, now) for item in evidence)
    prompt = str(task.get("prompt", ""))
    if prompt:
        shown = prompt.splitlines()[:12]
        lines.append("prompt:")
        lines.extend("  " + printable(line) for line in shown)
        if len(prompt.splitlines()) > len(shown):
            lines.append("  …")
    return "\n".join(lines)


def _mission_option(task: dict[str, Any]) -> str:
    """`` --mission <prefix>`` for a task that names its mission, so a suggested command works from any folder."""
    mission_id = task.get("mission_id")
    return f" --mission {short_id(mission_id)}" if mission_id else ""


def verify_needs_message(number: Any, mission_id: Any) -> str:
    """What `task verify` needs when it got neither evidence nor an approval."""
    mission = short_id(mission_id)
    return (f"task {number} needs evidence or approval · to complete it: llm-bridge task approve --mission {mission} --task {number}"
            f" · to record evidence without completing it: llm-bridge task verify --mission {mission} --task {number} --evidence \"TEXT\"")


def amend_in_review_message(number: Any, mission_id: Any) -> str:
    """Why `task amend` refuses a task that awaits review, and what to do instead."""
    return (f"task {number} is awaiting review · approve it first (llm-bridge task approve --mission {short_id(mission_id)} --task {number}) "
            f"or reject it, or pass --requeue to send the result back and run the amended task again (uses capacity)")


def _list_numbers(numbers: list[Any]) -> str:
    items = [str(number) for number in numbers]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


def _runs_after_text(task: dict[str, Any]) -> str:
    """` · runs next` or ` · runs after tasks 2 and 1` for a task that waits to run; empty for any other state."""
    if task.get("status") not in {"QUEUED", "READY", "RUNNING"} or not isinstance(task.get("runs_after"), list):
        return ""
    ahead = task["runs_after"]
    if not ahead:
        return " · runs next"
    if len(ahead) > 6:
        return f" · runs after {len(ahead)} other tasks"
    return f" · runs after task{'s' if len(ahead) > 1 else ''} {_list_numbers(ahead)}"


def _delivery_text(task: dict[str, Any]) -> str:
    """` · delivered to the running provider at its next prompt` or ` · starts after task 2`; empty when unknown."""
    delivery = task.get("delivery")
    text = delivery.get("text") if isinstance(delivery, dict) else None
    return f" · {text}" if isinstance(text, str) and text else ""


def format_task_result(action: str, result: dict[str, Any]) -> str:
    """Receipt for one task command (add, amend, verify, pause, ...)."""
    inner = result.get("result") if isinstance(result.get("result"), dict) and "status" in result and "payload" in result else result
    inner = inner if isinstance(inner, dict) else {}
    if action == "add":
        text = f"Added {format_task_line(inner)} · priority {inner.get('priority', 0)}{_delivery_text(inner)}"
        if inner.get("mission_reopened"):
            text += f"\nMission {short_id(inner.get('mission_id'))} reopened · start it with: llm-bridge start{_mission_option(inner)}"
        return text
    if action == "amend":
        number = inner.get("task_ordinal", inner.get("task_id"))
        text = f"Amended · task {number} is now revision {inner.get('revision')}"
        if inner.get("requeued"):
            when = "will run now" if inner.get("controller_running") is not False else "runs when the mission starts"
            return text + f" · the earlier result was sent back; revision {inner.get('revision')} {when} (uses capacity)"
        return (text if inner.get("applied", True) else text + " · applies after the current step") + _delivery_text(inner)
    if action in {"verify", "approve"}:
        if inner.get("status") == "VERIFYING":
            number = task_number(inner)
            return f"Evidence recorded · task {number} still awaits your review · llm-bridge task approve{_mission_option(inner)} --task {number}"
        overridden = bridge_verifier_result.sentence(inner, str(inner.get("mission_id") or ""), past=True)
        return f"{'Approved' if action == 'approve' else 'Verified'} · {format_task_line(inner)}" + (f"\n{overridden}" if overridden else "")
    if action == "reject":
        number = task_number(inner)
        option = _mission_option(inner)
        if inner.get("held"):
            return f"Sent back and held · {format_task_line(inner)} · it will not run until: llm-bridge task resume{option} --task {number}"
        if inner.get("controller_running") is False:
            return (f"Sent back · {format_task_line(inner)} · it runs again when the mission starts (uses capacity)"
                    f" · to hold it instead: llm-bridge task pause{option} --task {number}")
        return (f"Sent back · task {number} \"{_clip(inner.get('title', ''), _TITLE_LIMIT)}\" will run again now (uses capacity)"
                f" · to hold it instead: llm-bridge task pause{option} --task {number}")
    task_id = inner.get("ordinal", inner.get("task_ordinal", (result.get("payload") or {}).get("task_id", inner.get("task_id", inner.get("id", "?")))))
    if action in {"priority", "reorder"}:
        label = f"Priority of task {task_id} set to {inner.get('priority')}" if action == "priority" else f"Order of task {task_id} set to {inner.get('ordering')}"
        return label + _runs_after_text(inner)
    verb = {"pause": "Paused", "resume": "Resumed", "cancel": "Cancelled", "retry": "Queued for retry", "dependencies": "Dependency added to"}.get(action, action.capitalize())
    text = f"{verb} task {task_id}"
    if inner.get("status"):
        text += f" · {status_label(inner['status'])}"
    detail = inner.get("detail")
    return text + (f" · {detail}" if detail else "")


def rotation_names(config: dict[str, Any]) -> list[str]:
    """The saved rotation in order: routes win over providers."""
    for key in ("routes", "providers"):
        names = [item.strip() for item in str(config.get(key) or "").split(",") if item.strip()]
        if names:
            return names
    return []


def format_rotation_change(before: str, after: str) -> str:
    return f"Rotation changed: {before.replace(',', ', ')} → {after.replace(',', ', ')} (saved for this mission)"


def format_rotation(result: dict[str, Any]) -> str:
    """Saved rotation table, or the receipt for a rotation change."""
    if result.get("unblocked"):
        return f"{result['unblocked']} " + ("is no longer blocked; Bridge can launch it again, in every mission that uses it" if result.get("was_blocked") else "was not blocked")
    mid = short_id(result.get("mission_id", ""))
    lines: list[str] = []
    if result.get("changed"):
        lines.append(format_rotation_change(str(result.get("from", "")), str(result.get("to", ""))))
        lines.append(str(result.get("applies", "")))
    elif result.get("updated"):
        lines.append(f"Rotation unchanged: {str(result.get('to', '')).replace(',', ', ')} (already saved for this mission)")
    entries = result.get("entries") or []
    if not entries:
        lines.append("No rotation saved for this mission.")
    else:
        if lines:
            lines.append("")
        lines.append(f"Rotation for mission {mid} · {result.get('mode', 'providers')} mode · tried in this order")
        rows = [
            [str(entry.get("position")), str(entry.get("name")), str(entry.get("launch_cli") or "?"), str(entry.get("model") or "provider default"), "selected" if entry.get("selected") else ""]
            for entry in entries
        ]
        lines.append(table(["#", "NAME", "LAUNCH CLI", "MODEL", "NOW"], rows))
    if not result.get("updated"):
        lines.append(f"Change it with: llm-bridge rotation --mission {mid} --set LIST")
    return "\n".join(lines)


def format_proposals(proposals: list[dict[str, Any]], *, total: int | None = None) -> str:
    if not proposals:
        return "No proposals."
    rows = [[str(task_number(item)), str(item.get("proposal_status", "?")), _clip(item.get("title", ""), _TITLE_LIMIT)] for item in proposals]
    text = table(["TASK", "PROPOSAL", "TITLE"], rows)
    if total is not None and total > len(proposals):
        text += f"\nshowing {len(proposals)} of {total} proposals \u00b7 --limit N shows more \u00b7 --after N continues after task N"
    return text


def format_proposal_result(action: str, result: dict[str, Any]) -> str:
    inner = result.get("result") if isinstance(result.get("result"), dict) else result
    inner = inner if isinstance(inner, dict) else {}
    if action == "create":
        return f"Proposed {format_task_line(inner)}"
    task_id = inner.get("ordinal", (result.get("payload") or {}).get("task_id", inner.get("id", "?")))
    verb = "accepted" if action == "accept" else "rejected"
    return f"Proposal {verb} · task {task_id}"


def format_command_receipt(command: str, result: dict[str, Any], mission_id: str) -> str:
    """Receipt for pause/resume/stop/cancel and station/steer commands."""
    inner = result.get("result") if isinstance(result.get("result"), dict) and "payload" in result else result
    inner = inner if isinstance(inner, dict) else {}
    mid = short_id(mission_id)
    if inner.get("noop") and inner.get("detail"):
        return str(inner["detail"])
    if "station_status" in inner:
        mission = inner.get("mission") or {}
        if inner["station_status"] != "STOPPED" and mission.get("status") == "STOPPED":
            return nothing_to_stop(mission_id, "STOPPED")
        closed = "Station closed" if inner["station_status"] == "STOPPED" else "No station to close"
        return f"{closed} · mission {mid} is {mission.get('status', '?')}"
    if isinstance(inner.get("mission"), dict) and "mission_status" not in inner:
        if inner.get("no_provider_process"):
            return f"Stopped · no provider process was running · mission {mid} is {inner['mission'].get('status', '?')}"
        return f"Stop forced · mission {mid} is {inner['mission'].get('status', '?')}"
    if command == "station":
        viewed = (inner.get("config") or {}).get("viewed_station") or (result.get("payload") or {}).get("station") or inner.get("viewed_station", "?")
        return f"Viewing station {viewed} · mission {mid}"
    if command == "steer":
        number = inner.get("task_ordinal", inner.get("task_id"))
        target = f" task {number}" if number is not None else ""
        return f"Steering {inner.get('kind', '')}{target} · {inner.get('status', 'APPLIED')}"
    if command == "pause-after-task":
        return f"Pause scheduled · mission {mid} pauses when the provider finishes its current invocation; nothing is interrupted"
    if command == "stop-after-task":
        number = inner.get("task_ordinal", inner.get("task_id"))
        return f"Stop scheduled · mission {mid} stops once task {number} is completed (approved, when it needs review); nothing is interrupted"
    if command == "continue" and inner.get("detail"):
        return str(inner["detail"])
    verb = {"pause": "Pause", "resume": "Resume", "stop": "Stop", "cancel": "Cancel"}.get(command, command.capitalize())
    text = f"{verb} requested · mission {mid} is {inner.get('mission_status', '?')}"
    detail = inner.get("detail")
    return text + (f"\n{detail}" if detail else "")


def _event_time(event: dict[str, Any]) -> str:
    stamp = _parse_time(event.get("created_at"))
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S") if stamp is not None else "-"


def event_phrase(event: dict[str, Any], *, code: bool = False) -> str:
    """The operator wording the console's Activity view uses for this event.

    With ``code``, a synthetic exit status (75, 76, 130, 143) keeps its number in parentheses.
    """
    from .bridge_event_text import _humanize_event

    phrase = _humanize_event(event)[0]
    if code and event.get("kind") == "operation-exited":
        raw = event.get("data")
        status = raw.get("exit_code") if isinstance(raw, dict) else None
        if exit_sentence(status) is not None:
            phrase += f" (exit {status})"
    return phrase


def format_event_line(event: dict[str, Any], *, verbose: bool = False) -> str:
    """One event as a single line, for ``events --follow``."""
    cells = [str(event.get("id", "")), _event_time(event)]
    if verbose:
        cells.append(str(event.get("kind", "")))
    return "  ".join([*cells, event_phrase(event, code=True)])


# One event line stays readable on a terminal; the full payload is in `events --json`.
EVENT_TEXT_LIMIT = 200


def format_events(events: list[dict[str, Any]], *, total: int | None = None, newest: bool = True, verbose: bool = False, after: int = 0) -> str:
    """The events table, and a line saying so when more matching events exist than are shown."""
    if not events:
        return "No events."
    rows = [[str(event.get("id", "")), _event_time(event), *([_clip(event.get("kind", ""), 40)] if verbose else []), _clip(event_phrase(event, code=True), EVENT_TEXT_LIMIT)] for event in events]
    text = table(["ID", "TIME", *(["KIND"] if verbose else []), "EVENT"], rows)
    if total is not None and total > len(events):
        where = f"the last {len(events)}" if newest else f"{len(events)} from ID {after}"
        text += f"\nshowing {where} of {total} events · --limit N shows more · --after ID reads forward from an event ID (IDs are global)"
    return text


def provider_check_text(check: dict[str, Any], *, mission: bool = True) -> str:
    """``codex: installed, logged in`` / ``claude: not on PATH``.

    Removing a provider from the rotation needs a mission, so the advice names ``rotation`` only then.
    """
    name = str(check.get("name"))
    if check.get("installed") is False:
        if not mission:
            return f"{name}: not on PATH · install its CLI to use it"
        return f"{name}: not on PATH · install it, or remove it from the rotation with: llm-bridge rotation --set LIST"
    if check.get("installed") is None:
        return f"{name}: {check.get('detail') or 'not checked'}"
    login = check.get("logged_in")
    drift = f" · warning: {check['version_drift']}" if check.get("version_drift") else ""
    if login is True:
        return f"{name}: installed, logged in{drift}"
    if login is False:
        hint = f" ({check['detail']})" if check.get("detail") else ""
        return f"{name}: installed, not logged in{hint}{drift}"
    return f"{name}: installed, login not checked{drift}"


def format_doctor(report: dict[str, Any]) -> str:
    lines = [
        f"State directory  {report.get('state_dir')}",
        f"Database         {report.get('database')} · integrity {report.get('sqlite_integrity')}",
        f"tmux             {'available' if report.get('tmux_available') else 'NOT FOUND · native stations need tmux'}",
    ]
    for index, check in enumerate(report.get("providers") or []):
        lines.append(f"{'Providers' if index == 0 else '':<17}{provider_check_text(check, mission=isinstance(report.get('mission'), dict))}")
    for index, channel in enumerate(report.get("notifications") or []):
        lines.append(f"{'Notifications' if index == 0 else '':<17}{channel['channel']} · {'usable' if channel['usable'] else 'NOT usable'} · {channel['detail']}")
    mission = report.get("mission")
    if isinstance(mission, dict):
        lines.append(f"Mission          {short_id(mission['id'])} \"{_clip(mission.get('name', ''), _NAME_LIMIT)}\" · {mission.get('status')} · {home_relative(mission.get('cwd', ''))}")
    for index, step in enumerate(report.get("next_steps") or []):
        lines.append(f"{'Next' if index == 0 else '':<17}{step}")
    return "\n".join(lines)


def _window_text(window: dict[str, Any]) -> str:
    name = str(window.get("name", "?"))
    remaining = window.get("remaining_percent")
    if isinstance(remaining, (int, float)):
        return f"{name} {remaining:g}% left"
    amount = window.get("remaining_amount")
    if isinstance(amount, (int, float)):
        return f"{name} {window.get('currency', '')}{amount:g}".strip()
    return f"{name} {window.get('kind', 'unknown')}"


def _capacity_lines(snapshot: dict[str, Any]) -> list[str]:
    selection = (snapshot.get("capacity") or {}).get("selection") or {}
    decisions = selection.get("decisions") if isinstance(selection, dict) else None
    lines = []
    for decision in decisions if isinstance(decisions, list) else []:
        name = str(decision.get("route") or decision.get("provider") or "?")
        windows = " · ".join(_window_text(w) for w in decision.get("windows", []) if isinstance(w, dict)) or "no capacity data"
        state = "usable" if decision.get("usable") is True else str(decision.get("reason") or "not usable")
        lines.append(f"  {name:<14}{windows} · {state}")
    return lines


def format_waiting(waiting: dict[str, Any], mission_short: str, now: float | None = None) -> str:
    """``for capacity · copilot resets in 2d 9h · change providers with: ...``"""
    moment = time.time() if now is None else now
    if isinstance(waiting.get("failed"), dict):
        return f"{retry_text(waiting['failed'], moment)} · change providers with: llm-bridge rotation --mission {mission_short} --set LIST"
    parts = []
    for entry in waiting.get("entries") or []:
        if entry.get("reset_epoch") is not None:
            parts.append(f"{entry['name']} resets in {countdown(entry['reset_epoch'] - moment)}")
        else:
            parts.append(f"{entry['name']} {plain_capacity_reason(entry.get('reason')) if entry.get('reason') else 'is unavailable'}")
    launch = waiting.get("launch_epoch")
    if not parts and isinstance(waiting.get("until_epoch"), (int, float)):
        parts.append(f"next provider in {countdown(waiting['until_epoch'] - moment)}")
    subject = "for capacity" if waiting.get("reason") == "capacity" else "for a usable provider"
    tail = [f"change providers with: llm-bridge rotation --mission {mission_short} --set LIST"]
    if isinstance(launch, (int, float)):
        # The task has not started: no provider process runs until this deadline passes.
        subject = "for capacity data"
        clock = time.strftime("%H:%M", time.localtime(launch))
        parts.append(f"launches anyway in {countdown(launch - moment)} (at {clock})")
        if any(entry.get("reason") in {"not-authenticated", "missing-cli"} for entry in waiting.get("entries") or []):
            tail.insert(0, f"check sign-in with: llm-bridge doctor")
    return " · ".join([subject, *([", ".join(parts)] if parts else []), *tail])


PROVIDER_DISPLAY_NAMES = {"claude": "Claude Code", "codex": "Codex", "copilot": "GitHub Copilot"}


def declined_provider(snapshot: dict[str, Any], task: dict[str, Any]) -> str:
    """Display name of the provider the operator declined to trust for ``task``, or ``""``."""
    latest = None
    for operation in snapshot.get("operations") or []:
        if isinstance(operation, dict) and operation.get("task_id") == task.get("id"):
            latest = operation
    if latest is None or latest.get("exit_code") != OPERATOR_DECLINED_EXIT_CODE:
        return ""
    station = str(latest.get("station") or "")
    return PROVIDER_DISPLAY_NAMES.get(station, station or "The provider")


def declined_message(provider: str) -> str:
    return f"{provider} was not allowed to trust this folder · trust it and run /start again, or choose another provider with /rotation"


def question_attention(question: str, mid: str, number: Any) -> dict[str, Any]:
    """``needs_you`` for a task that stopped on a question nobody answered: the text and three ways forward."""
    amend = f"llm-bridge task amend --mission {mid} --task {number} --file TASK-WITH-ANSWER.txt"
    retry = f"llm-bridge task retry --mission {mid} --task {number}"
    cancel = f"llm-bridge task cancel --mission {mid} --task {number}"
    return {
        "kind": "question", "tasks": [int(number)] if isinstance(number, int) else [], "command": retry,
        "question": question,
        "actions": [
            {"name": "answer", "command": amend, "label": "put the answer into the task text, then retry"},
            {"name": "continue", "command": retry, "label": "run the task again unchanged"},
            {"name": "reject", "command": cancel, "label": "drop the task"},
        ],
        "message": (
            f'task {number} asked: "{question}" · answer: {amend}, then {retry} · '
            f"or continue: {retry} · or reject: {cancel}"
        ),
    }


def _operator_wait(snapshot: dict[str, Any], mission: dict[str, Any], mid: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A RUNNING mission whose controller idles because every unfinished task is blocked, failed or paused."""
    counts = snapshot.get("task_counts") or {}
    if mission.get("status") != "RUNNING" or any(counts.get(status) for status in ("RUNNING", "READY", "QUEUED", "VERIFYING")):
        return None
    held = [task for task in tasks if task.get("status") in {"BLOCKED", "FAILED", "PAUSED"}]
    total = sum(int(counts.get(status, 0)) for status in ("BLOCKED", "FAILED", "PAUSED"))
    if not total or not held:
        return None
    first = held[0]
    number = task_number(first)
    verb = "resume" if first["status"] == "PAUSED" else "retry"
    command = f"llm-bridge task {verb} --mission {mid} --task {number}"
    states = ", ".join(f"{int(counts[status])} {status.lower()}" for status in ("BLOCKED", "FAILED", "PAUSED") if counts.get(status))
    return {
        "kind": "operator", "tasks": [int(n) for n in (task_number(task) for task in held) if isinstance(n, int)], "command": command,
        "message": f"waiting for you · no task can run ({states}) · {command} (inspect first: llm-bridge events --mission {mid})",
    }


def awaits_review(task: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    """Whether the operator is asked to decide about ``task``: VERIFYING, and no verifier still at work on it."""
    return str(task.get("status") or "").upper() == "VERIFYING" and task_number(task) not in (snapshot.get("verifying") or ())


def limit_notice_text(snapshot: dict[str, Any]) -> str:
    """What the operator reads about a usage-limit notice that does not explain itself (``limit_notice``), or an empty string."""
    found = snapshot.get("limit_notice")
    if not isinstance(found, dict):
        return ""
    shown = f"{found.get('provider')} {'shows' if found.get('running') else 'ended with'} a limit notice (\"{_clip(printable(found.get('notice') or ''), 100)}\")"
    if found.get("model"):
        return f"{shown} for {found['model']}"
    left = found.get("left_percent")
    return f"{shown}, but {f'{left:.0f}% is' if isinstance(left, (int, float)) else 'usage shows capacity'} left"


def needs_attention(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """What the operator has to do next, from a status snapshot, or ``None``.

    Returns ``{"kind", "message", "command", "tasks"}``. ``kind`` is one of
    ``approval``, ``failed``, ``blocked``, ``operator``, ``proposal``, ``capacity`` or ``provider``;
    ``command`` is the CLI line that resolves it and ``tasks`` the task
    numbers involved.
    """
    mission = snapshot.get("mission") or {}
    mid = short_id(mission.get("id", ""))
    tasks = [task for task in snapshot.get("tasks") or [] if isinstance(task, dict)]
    awaiting = [int(task_number(task)) for task in tasks if awaits_review(task, snapshot) and task_number(task) is not None]
    if awaiting:
        first = awaiting[0]
        command = f"llm-bridge task approve --mission {mid} --task {first}"
        failures = [(task_number(task), text) for task in tasks if awaits_review(task, snapshot) and (text := bridge_verifier_result.words(task))]
        failed = "".join(f"{text if len(awaiting) == 1 else f'task {number}: {text}'} · " for number, text in failures[:3])
        hold = snapshot.get("hold")
        if isinstance(hold, dict) and hold.get("reason") == "review":
            held = int(hold.get("task_ordinal") or first)
            return {
                "kind": "approval", "tasks": awaiting, "command": command, "hold": True,
                "message": f"{failed}task {held} awaits your review · /approve {held} or /reject {held} reason · /continue to start the next task now",
            }
        return {"kind": "approval", "tasks": awaiting, "command": command, "message": failed + approval_row(current_surface(), awaiting, mid)}
    if mission.get("status") == "FAILED":
        reason = (snapshot.get("lifecycle") or {}).get("failure_reason")
        command = f"llm-bridge events --mission {mid}"
        return {"kind": "failed", "tasks": [], "command": command, "message": f"mission failed{' · ' + _clip(reason, 220) if reason else ''} · inspect with: {command}"}
    current = snapshot.get("current_task")
    if isinstance(current, dict) and current.get("status") in {"FAILED", "BLOCKED"}:
        number = task_number(current)
        if current["status"] == "FAILED":
            command = f"llm-bridge task retry --mission {mid} --task {number}"
            limit_notice = limit_notice_text(snapshot)
            message = f"task {number} failed{': ' + limit_notice if limit_notice else ''} · {command} (inspect first: llm-bridge events --mission {mid})"
            kind = "failed"
        else:
            command = f"llm-bridge task retry --mission {mid} --task {number}"
            message = f"task {number} is blocked, its provider run ended without a result · check llm-bridge events --mission {mid}, then {command}"
            kind = "blocked"
            if (snapshot.get("lifecycle") or {}).get("interrupted_task_id") == current.get("id"):
                command = f"llm-bridge start --mission {mid}"
                message = f"task {number} was interrupted by stop --force · {command} runs it again"
            declined = declined_provider(snapshot, current)
            if declined:
                command = f"llm-bridge start --mission {mid}"
                message = declined_message(declined)
            elif limit_notice := limit_notice_text(snapshot):
                message = f"task {number} is blocked: {limit_notice} · {command} (inspect first: llm-bridge events --mission {mid})"
            elif isinstance(snapshot.get("awaiting_answer"), dict) and snapshot["awaiting_answer"].get("question"):
                return question_attention(str(snapshot["awaiting_answer"]["question"]), mid, number)
        return {"kind": kind, "tasks": [int(number)] if isinstance(number, int) else [], "command": command, "message": message}
    pending = int((snapshot.get("proposal_counts") or {}).get("PENDING", 0))
    if pending:
        command = f"llm-bridge proposal list --mission {mid}"
        return {"kind": "proposal", "tasks": [], "command": command, "message": proposals_row(current_surface(), pending, mid)}
    stuck = _operator_wait(snapshot, mission, mid, tasks)
    if stuck is not None:
        return stuck
    if isinstance(snapshot.get("waiting"), dict):
        command = f"llm-bridge rotation --mission {mid} --set LIST"
        return {"kind": "capacity", "tasks": [], "command": command, "message": ("" if snapshot["waiting"].get("failed") else "waiting for provider capacity · ") + format_waiting(snapshot["waiting"], mid)}
    if limit_notice := limit_notice_text(snapshot):
        command = f"llm-bridge attach --mission {mid}"
        return {"kind": "provider", "tasks": [], "command": command, "message": f"{limit_notice}; check the session: {command}"}
    provider_wait = snapshot.get("provider_wait")
    if isinstance(provider_wait, dict):
        provider = _clip(provider_wait.get("provider") or "Provider", 40)
        command = f"llm-bridge attach --mission {mid}"
        question_count = provider_wait.get("question_count")
        if isinstance(question_count, int) and 1 <= question_count <= 32:
            noun = "question" if question_count == 1 else "questions"
            questions = provider_wait.get("questions")
            question_item = questions[0] if isinstance(questions, list) and questions and isinstance(questions[0], dict) else None
            question = question_item.get("question") if question_item else None
            options = question_item.get("options") if question_item else None
            if isinstance(question, str) and isinstance(options, list) and options and all(isinstance(option, str) for option in options):
                choices = "; ".join(f"{index}. {_clip(option, 200)}" for index, option in enumerate(options[:8], 1))
                message = f"{provider} asks: {_clip(question, 800)} · Choices: {choices} · take control of the terminal to answer: {command}"
            else:
                message = f"{provider} has {question_count} queued {noun} · take control of the terminal and press Shift+Left to answer: {command}"
        else:
            message = f"{provider} is waiting for your input at its terminal prompt · attach with: {command}"
        return {
            "kind": "provider", "tasks": [], "command": command,
            "message": message,
        }
    return None


def operator_attention(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """What ``wait --for needs-you`` waits for, or ``None``: the ``Needs you`` item of ``status``,
    a mission that Bridge holds (kind ``hold``) or one whose controller died (kind ``controller``).

    A capacity wait recovers by itself and is left out, unless a provider is not signed in or not
    installed: that does not recover without the operator.
    """
    attention = snapshot.get("needs_you") or needs_attention(snapshot)
    if attention and attention.get("kind") == "capacity":
        waiting = snapshot.get("waiting")
        entries = waiting.get("entries") if isinstance(waiting, dict) else None
        if not any(entry.get("reason") in {"not-authenticated", "missing-cli"} for entry in entries or []):
            attention = None
    mission = snapshot.get("mission") or {}
    mid = short_id(mission.get("id", ""))
    status = str(mission.get("status"))
    lifecycle = snapshot.get("lifecycle") or {}
    dead = status in {"RUNNING", "STOPPING"} and lifecycle.get("controller_running") is False
    if dead and (not attention or attention.get("kind") in {"capacity", "provider"}):
        command = f"llm-bridge start --mission {mid}"
        return {"kind": "controller", "tasks": [], "command": command, "message": f"not running (stopped unexpectedly) — run: {command}"}
    if attention:
        return attention
    budget = snapshot.get("budget")
    if status == "PAUSED" and isinstance(budget, dict) and budget.get("hold_reason"):
        text, command = _hold_text(budget, str(mission.get("id", "")))
        return {"kind": "hold", "tasks": [], "command": command, "message": f"Held {text}"}
    return None


def format_status(snapshot: dict[str, Any], now: float | None = None) -> str:
    mission = snapshot["mission"]
    config = mission.get("config") or {}
    mode = mission_mode(config)
    if config.get("trust_folder"):
        mode += ", trusts folder"
    lifecycle = snapshot.get("lifecycle") or {}
    heartbeat = lifecycle.get("heartbeat") or {}
    controller = lifecycle.get("controller", "unknown")
    heartbeat_age = heartbeat.get("age_seconds")
    if lifecycle.get("controller_running") is True:
        # The mission lock is the authority on whether a controller is alive;
        # the persisted ownership event may not exist yet.
        controller = "active"
        heartbeat_text = f" · heartbeat {duration(heartbeat_age)} ago" if isinstance(heartbeat_age, (int, float)) else ""
    else:
        heartbeat_text = f" · heartbeat {str(heartbeat.get('reported_state', 'unknown')).lower()} {duration(heartbeat_age)} ago" if isinstance(heartbeat_age, (int, float)) else ""
    controller_text = str(controller) + heartbeat_text
    mid = short_id(mission["id"])
    state = str(mission.get("status"))
    if state in {"CREATED", "STOPPED"}:
        controller_text = controller_hint(state, current_surface(), mid) or controller_text
    elif state == "PAUSED" and lifecycle.get("controller_running") is not False:
        controller_text = f"paused — run: llm-bridge resume --mission {mid}"
    elif state in FINISHED_MISSION_STATUSES:
        controller_text = "finished"
    elif state == "FAILED":
        reason = lifecycle.get("failure_reason")
        controller_text = f"failed — {_clip(reason, 220)}" if reason else f"failed — reason not recorded; inspect with: llm-bridge events --mission {mid}"
    elif no_controller({"status": mission.get("status"), "controller_running": lifecycle.get("controller_running")}):
        controller_text = f"not running (stopped unexpectedly) — run: llm-bridge start --mission {mid}"
    shown_state = f"{mission.get('status')} ({mode})"
    if no_controller({"status": mission.get("status"), "controller_running": lifecycle.get("controller_running")}):
        shown_state = f"INTERRUPTED (was {mission.get('status')}, {mode})"  # a mission with no live controller is not running
    lines = [
        f"Mission     {short_id(mission['id'])} \"{' '.join(printable(mission.get('name', '')).split())}\" · {shown_state}",
        f"Folder      {home_relative(mission.get('cwd', ''))}",
        f"Controller  {controller_text}",
    ]
    uncommitted = False
    if mission.get("isolation") == "worktree":
        from . import bridge_isolation

        uncommitted = state in FINISHED_MISSION_STATUSES and bridge_isolation.is_uncommitted(mission)
        lines.insert(2, f"Isolation   worktree on branch {mission.get('branch')} from {str(mission.get('base_commit') or '')[:10]} in {home_relative(mission.get('origin_cwd') or '')} · {bridge_isolation.back_text(mission)}")
    pr = config.get("pr") if isinstance(config.get("pr"), dict) else None
    if pr:
        watch = config.get("pr_watch") or {}
        lines.append(f"PR          {printable(pr.get('url', ''))} · {watch.get('state') or 'OPEN'} · details: llm-bridge mission pr {short_id(mission['id'])}")
    rotation = rotation_names(config)
    if rotation:
        lines.append(f"Rotation    {' → '.join(rotation)}")
    for block in snapshot.get("provider_blocks") or []:
        why = {"rate-limited": "usage limit"}.get(str(block.get("reason")), str(block.get("reason")))
        left = duration(float(block.get("until_epoch") or 0) - (time.time() if now is None else now))
        said = f": \"{_clip(printable(block['notice']), 100)}\"" if block.get("notice") else ""
        lines.append(f"Blocked     {block.get('name')} · {why}{said} · next try in {left} · try now with: llm-bridge rotation --mission {mid} --unblock {block.get('name')}")
    policy = mission.get("execution_policy")
    if not isinstance(policy, dict):
        from .bridge_policy import effective_settings

        policy = effective_settings(config)
    policy_label = LEGACY_POLICY_TEXT if policy.get("legacy") else f"teams {'on' if policy.get('teams_enabled') else 'off'} · token spend {policy.get('token_spend')}"
    lines.append(f"Policy      {policy_label}")
    lines.extend(budget_lines(snapshot, mid))
    context = snapshot.get("station_context") or {}
    current = snapshot.get("current_task")
    if current and current.get("status") in {"READY", "QUEUED"} and not isinstance(snapshot.get("waiting"), dict):
        current = None  # nothing runs; the waiting task is the Next row
    if snapshot.get("setting_up_since"):
        since = _parse_time(snapshot["setting_up_since"])
        age = f" · {duration((time.time() if now is None else now) - since)}" if since is not None else ""
        lines.append(f"Current     setting up{age}")
    elif current:
        operation = f" · operation {context['operation_status']}" if context.get("executing_operation") else ""
        if not operation and current.get("status") == "READY" and isinstance(snapshot.get("waiting"), dict):
            operation = " · waiting to start, no provider is running"
        lines.append(f"Current     {format_task_line(current)}{operation}")
        if isinstance(snapshot.get("retry_wait"), dict):
            lines.append(f"Retrying    {retry_text(snapshot['retry_wait'], time.time() if now is None else now)}")
    else:
        lines.append("Current     none")
    upcoming = next((task for task in snapshot.get("tasks", []) if task.get("status") in {"READY", "QUEUED"} and (not current or task.get("id") != current.get("id")) and task.get("origin", "operator") == "operator"), None)
    lines.append(f"Next        {format_task_line(upcoming)}" if upcoming else f"Next        {finished_next(state, current_surface(), mid, 'the Isolation row has the command that brings it in' if uncommitted else '') or NEXT_NOTHING}")
    counts = snapshot.get("task_counts") or {}
    total = sum(int(value) for value in counts.values())
    lines.append(f"Tasks       {total} total" + (": " + ", ".join(f"{count} {name}" for name, count in sorted((status_label(key), value) for key, value in counts.items())) if counts else ""))
    attention = operator_attention(snapshot)
    if attention and attention.get("kind") not in {"hold", "controller"}:  # the Held and Controller rows say these
        lines.append(f"Needs you   {attention['message']}")
    unverified = [task for task in snapshot.get("tasks") or [] if awaits_review(task, snapshot) and task.get("verifier_failure")]
    for task in unverified[:3]:
        lines.append(f"Verifier    task {task_number(task)}: {bridge_verifier_result.sentence(task, mid, console=current_surface() == 'console')}")
    hold = snapshot.get("hold")
    if isinstance(hold, dict) and hold.get("reason") == "review":
        since = _parse_time(hold.get("since"))
        age = f" for {duration((time.time() if now is None else now) - since)}" if since is not None else ""
        lines.append(f"Holding     the next task has not started{age} · task {hold.get('task_ordinal')} awaits your review")
    pending = snapshot.get("pending_commands") or []
    if pending:
        lines.append(f"Pending     {len(pending)} command(s) waiting for the controller")
    if mission.get("status") == "STOPPING" and config.get("native_tui") and not config.get("headless") and context.get("executing_operation"):
        lines.append(f"Stopping    {NATIVE_STOP_HINT}")
    capacity = _capacity_lines(snapshot)
    if capacity:
        lines.append("Capacity")
        lines.extend(capacity)
    eligible = (snapshot.get("capacity") or {}).get("next_eligible_epoch")
    waiting = snapshot.get("waiting")
    place = snapshot.get("group_place")
    if place:
        lines.append(f"Waiting     for a place in group {short_id(place['group'])} ({place['at_once']} at once)")
    elif isinstance(waiting, dict):
        lines.append(f"Waiting     {format_waiting(waiting, mid, now)}")
    elif isinstance(eligible, (int, float)) and not context.get("executing_operation"):
        lines.append(f"Waiting     next provider capacity in {duration(eligible - (time.time() if now is None else now))}")
    warning = (snapshot.get("health") or {}).get("stall_warning")
    if warning:
        lines.append(f"Warning     {_clip(warning, 160)}")
    return "\n".join(lines)
