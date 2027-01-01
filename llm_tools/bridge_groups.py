"""``llm-bridge group``: several isolated missions as one piece of work.

A group is a list of ordinary missions plus a limit on simultaneous provider runs. There is no
group process: every controller asks for a place before it starts a provider
(:mod:`llm_tools.bridge_group_store`). The commands here apply the mission commands to each member.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import shlex
import sys
import textwrap
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import bridge_format as fmt
from . import bridge_group_store as store_ops
from . import bridge_isolation
from .bridge_missions import controller_running
from .bridge_states import FINISHED_MISSION_STATUSES
from .bridge_store import TransitionError, utc_now

MIN_MEMBERS, MAX_MEMBERS = 2, 8
DEFAULT_AT_ONCE = 3
_WIDTH = 80


def _bridge() -> Any:
    from . import bridge

    return bridge


def _wrap(text: str, indent: str = "") -> str:
    return textwrap.fill(text, _WIDTH, initial_indent=indent, subsequent_indent=indent + "  ", break_long_words=False, break_on_hyphens=False)


# -- reading a group ------------------------------------------------------------------------------


def _repository(path: str | Path) -> str:
    try:
        top = bridge_isolation._git(path, "rev-parse", "--show-toplevel")
    except bridge_isolation.IsolationError:
        return ""
    return str(Path(top.stdout.strip()).resolve()) if top.returncode == 0 else ""


def _unfinished(store: Any, group: dict[str, Any]) -> bool:
    members = store_ops.members(store.db, group["id"])
    if len(members) < group["expected"]:
        return True
    return any(store.get_mission(m["mission_id"])["status"] not in FINISHED_MISSION_STATUSES for m in members)


def resolve_group(ref: str | None) -> dict[str, Any]:
    """The group for an ID or unique prefix; without one, the only unfinished group of this repository."""
    from .bridge_missions import MIN_MISSION_PREFIX

    with _bridge().open_store(readonly=True) as store:
        rows = store_ops.groups(store.db)
        if ref:
            found = [row for row in rows if row["id"] == ref] or [row for row in rows if len(ref) >= MIN_MISSION_PREFIX and row["id"].startswith(ref)]
            if len(found) == 1:
                return found[0]
            what = f"group ID prefix {ref!r} matches {len(found)} groups; type more of it" if found else f"no group matches {ref!r}"
            listed = " ".join(fmt.short_id(row["id"]) for row in rows[:5])
            raise KeyError(f"{what}; " + (f"groups: {listed} · see: llm-bridge group status ID" if listed else "create one with: llm-bridge group create --help"))
        here = _repository(Path.cwd())
        mine = [row for row in rows if here and _repository(row["origin_cwd"]) == here]
        open_ones = [row for row in mine if _unfinished(store, row)]
        if len(open_ones) == 1:
            return open_ones[0]
        if open_ones:
            listed = " ".join(fmt.short_id(row["id"]) for row in open_ones)
            raise KeyError(f"several unfinished groups here: {listed}; name one: llm-bridge group status ID")
        if mine:
            raise KeyError(f"no unfinished group in this repository; the newest: llm-bridge group status {fmt.short_id(mine[0]['id'])}")
        raise KeyError("no group in this repository; create one with: llm-bridge group create --help")


def member_ids(ref: str) -> list[str]:
    group = resolve_group(ref)
    with _bridge().open_store(readonly=True) as store:
        return [str(row["mission_id"]) for row in store_ops.members(store.db, group["id"])]


def with_group(result: dict[str, Any]) -> dict[str, Any]:
    """``mission list --json``: add ``group`` (``{id, name, position}`` or null) to every mission."""
    with _bridge().open_store(readonly=True) as store:
        membership = store_ops.memberships(store.db)
    return {**result, "missions": [{**mission, "group": membership.get(str(mission["id"]))} for mission in result["missions"]]}


def _merged(mission: dict[str, Any]) -> bool:
    """Whether the member's branch has commits and all of them are in the branch it came from."""
    origin, branch = str(mission.get("origin_cwd") or ""), str(mission.get("branch") or "")
    try:
        head = bridge_isolation._git(origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if head.returncode != 0 or head.stdout.strip() == str(mission.get("base_commit")):
            return False
        into = f"refs/heads/{mission['origin_branch']}" if mission.get("origin_branch") else "HEAD"
        return bridge_isolation._git(origin, "merge-base", "--is-ancestor", head.stdout.strip(), into).returncode == 0
    except bridge_isolation.IsolationError:
        return False


def _observe(mission_id: str, position: int, waiting_since: float | None) -> dict[str, Any]:
    bridge = _bridge()
    snapshot = bridge.status_snapshot(mission_id, prompt_chars=200)
    attention = fmt.operator_attention(snapshot)
    if attention and attention.get("kind") == "controller":
        time.sleep(1.0)  # the status is read before the lock is probed: a run that just ended looks dead once
        snapshot = bridge.status_snapshot(mission_id, prompt_chars=200)
        attention = fmt.operator_attention(snapshot)
    mission = snapshot["mission"]
    status = str(mission["status"])
    with bridge.open_store(readonly=True) as store:
        saved = store.get_mission(mission_id)
        operation = store.db.execute(
            "SELECT o.station,o.status,o.created_at,t.ordinal FROM operations o JOIN tasks t ON t.id=o.task_id "
            "WHERE o.mission_id=? ORDER BY o.rowid DESC LIMIT 1", (mission_id,)).fetchone()
        total = int(store.db.execute("SELECT COUNT(*) FROM tasks WHERE mission_id=?", (mission_id,)).fetchone()[0])
    active = operation is not None and operation["status"] in {"INTENT", "PREPARED", "RUNNING"}
    live = controller_running(mission_id)
    waiting_for, until = None, None
    if status == "RUNNING" and live and not active and not attention:
        if waiting_since is not None:
            waiting_for = "place"
        elif snapshot.get("waiting"):
            waiting_for, until = "capacity", snapshot["waiting"].get("until_epoch")
    config = saved.get("config") or {}
    return {
        "position": position, "mission": mission_id, "name": str(saved.get("name") or ""), "status": status,
        "provider": str(operation["station"]) if operation is not None else None,
        "waiting_for": waiting_for, "needs_you": str(attention["message"]) if attention else None,
        "branch": saved.get("branch"), "merged": _merged(saved), "pull_request": (config.get("pr") or {}).get("url"),
        # for the text output only
        "_live": live, "_task": int(operation["ordinal"]) if operation is not None else None, "_tasks": total,
        "_since": operation["created_at"] if active else None, "_until": until,
    }


def report(group_id: str) -> dict[str, Any]:
    """The JSON of ``group status``; ``state`` is computed on each read, never stored."""
    with _bridge().open_store(readonly=True) as store:
        group = next((row for row in store_ops.groups(store.db) if row["id"] == group_id), None)
        if group is None:
            raise KeyError(f"no group matches {group_id[:8]!r}; it has been deleted")
        rows = store_ops.members(store.db, group_id)
    members = [_observe(row["mission_id"], row["position"], row["waiting_since"]) for row in rows]
    needs = [m for m in members if m["needs_you"]]
    waiting = [m for m in members if m["waiting_for"]]
    running = [m for m in members if m["status"] == "RUNNING" and m["_live"] and not m["waiting_for"] and not m["needs_you"]]
    finished = [m for m in members if m["status"] in FINISHED_MISSION_STATUSES]
    if needs or len(members) < group["expected"]:
        state = "needs-you"
    elif running:
        state = "running"
    elif waiting:
        state = "waiting"
    elif len(finished) == len(members):
        state = "finished"
    else:
        state = "stopped"
    return {
        "schema_version": 1,
        "group": {"id": group_id, "name": group["name"], "at_once": group["at_once"], "expected": group["expected"], "state": state, "branch": None},
        "counts": {"running": len(running), "waiting": len(waiting), "needs_you": len(needs), "finished": len(finished)},
        "members": members,
    }


def _public(value: dict[str, Any]) -> dict[str, Any]:
    return {**value, "members": [{k: v for k, v in member.items() if not k.startswith("_")} for member in value["members"]]}


def _detail(member: dict[str, Any], at_once: int) -> str:
    if member["waiting_for"] == "place":
        return f"waiting for a place ({at_once} at once)"
    if member["waiting_for"] == "capacity":
        until = member["_until"]
        return "waiting for capacity" + (time.strftime(" · resumes %H:%M", time.localtime(until)) if until else "")
    if member["status"] == "COMPLETED":
        return "merged" if member["merged"] else "done"
    if member["status"] == "CREATED":
        return "not started"
    if member["_task"] is None:
        return ""
    text = f"task {member['_task']} of {member['_tasks']}"
    parsed = fmt._parse_time(member["_since"])
    return f"{text}  {fmt.duration(time.time() - parsed)}" if parsed is not None else text


def format_status(value: dict[str, Any]) -> str:
    group, members = value["group"], value["members"]
    short = fmt.short_id(group["id"])
    counts = value["counts"]
    completed = sum(1 for m in members if m["status"] == "COMPLETED")
    created = len(members)
    if created < group["expected"]:
        summary = f"{created} of {group['expected']} created"
    elif group["state"] == "finished":
        summary = f"{completed} of {created} passed the verifier"
    elif all(m["status"] == "CREATED" for m in members):
        summary = "not started"
    else:
        labels = (("running", "running"), ("waiting", "waiting"), ("needs_you", "need you"), ("finished", "finished"))
        summary = " · ".join(f"{counts[key]} {word}" for key, word in labels if counts[key]) or "no controller"
    lines = [f"Group {short} · {group['state'].replace('-', ' ')} · {summary}"]
    width = min(16, max((len(fmt.printable(m["name"])) for m in members), default=0))
    for member in members:
        status = "WAITING" if member["waiting_for"] else member["status"]
        row = (f"  {member['position']}  {fmt.short_id(member['mission'])}  {fmt._clip(member['name'], width):<{width}}  "
               f"{status:<9}  {fmt._clip(member['provider'] or '-', 8):<6}  {_detail(member, group['at_once'])}")
        lines.append(row.rstrip())
        if member["needs_you"]:
            message = fmt.printable(member["needs_you"])
            if len(message) > 120:  # a hold names a command and a log path; the mission's own status has them in full
                message = f"{fmt._clip(message, 80)} · details: llm-bridge status --mission {fmt.short_id(member['mission'])}"
            lines.append(_wrap("needs you: " + message, "     "))
        if member["pull_request"]:
            lines.append(f"     {member['pull_request']}")
    lines += _next_lines(value)
    return "\n".join(lines)


def _next_lines(value: dict[str, Any]) -> list[str]:
    group, members = value["group"], value["members"]
    short, state = fmt.short_id(group["id"]), group["state"]
    if len(members) < group["expected"]:
        return [f"Next  llm-bridge group delete {short}"]
    if state == "needs-you":
        blocked = next(m for m in members if m["needs_you"])
        return [f"Next  llm-bridge status --mission {fmt.short_id(blocked['mission'])}"]
    if state in {"running", "waiting"}:
        first = next((m for m in members if m["_live"] and not m["waiting_for"]), members[0])
        return [f"Next  llm-bridge wait --group {short}", f"      watch one: llm-bridge attach --mission {fmt.short_id(first['mission'])}"]
    if state == "stopped":
        return [f"Next  llm-bridge group start {short}"]
    open_branches = [m for m in members if m["status"] == "COMPLETED" and not m["merged"] and not m["pull_request"]]
    if not open_branches:
        return [f"Next  llm-bridge group delete {short}"]
    return [("Next  " if index == 0 else "      ") + f"git merge {m['branch']}" for index, m in enumerate(open_branches)]


# -- create ---------------------------------------------------------------------------------------


def parse_plan(text: str) -> list[tuple[str, str]]:
    """``(name, objective)`` per ``## `` heading outside code blocks; the text before the first goes to all."""
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    fence = ""
    for line in text.splitlines():
        marker = re.match(r"\s*(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence):
                fence = ""
        if not fence and line.startswith("## ") and line[3:].strip():
            sections.append((line[3:].strip(), []))
        else:
            (sections[-1][1] if sections else preamble).append(line)
    shared = "\n".join(preamble).strip()
    return [(name, "\n\n".join(part for part in (shared, "\n".join(body).strip() or name) if part)) for name, body in sections]


def _member_requests(args: argparse.Namespace) -> list[tuple[str, dict[str, Any]]]:
    """``(label, argument values)`` per member, from ``--issue LIST`` or ``--file PATH``."""
    if (args.issue is None) == (args.file is None):
        raise ValueError("name the work with exactly one of --issue LIST or --file PLAN.md, for example: llm-bridge group create --issue 12,13,14 --verifier CMD")
    if args.issue is not None:
        refs = list(dict.fromkeys(part.strip() for part in args.issue.split(",") if part.strip()))
        requests = [(f"issue {ref}", {"issue": ref, "name": None, "prompt": None}) for ref in refs]
        what = "--issue names"
    else:
        plan = parse_plan(_bridge().read_verbatim(args.file, "--file"))
        requests = [(name, {"issue": None, "name": name, "prompt": objective}) for name, objective in plan]
        what = "the plan has"
    if not MIN_MEMBERS <= len(requests) <= MAX_MEMBERS:
        hint = "" if args.file is None else " ('## ' headings)"
        raise ValueError(f"{what} {len(requests)} missions{hint}; a group needs {MIN_MEMBERS} to {MAX_MEMBERS}. "
                         "For one, use: llm-bridge mission create --help")
    return requests


def _validate(args: argparse.Namespace) -> None:
    if args.at_once is None:
        args.at_once = DEFAULT_AT_ONCE
    if not 1 <= args.at_once <= MAX_MEMBERS:
        raise ValueError(f"--at-once must be from 1 to {MAX_MEMBERS}")
    if args.isolate != "worktree":
        raise ValueError("every mission of a group has its own worktree; leave --isolate out")
    if args.commit == "none":
        raise ValueError("a group commits each task, because an uncommitted branch cannot be merged; leave --commit out")
    args.commit = "per-task"
    if not (args.verifier_command or args.verifier_name or args.verifier_argv or getattr(args, "verifier_after_dashes", None)):
        raise ValueError("a group needs a verifier, because Bridge commits only what passed it: add --verifier \"python -m pytest -q\"")


def create(args: argparse.Namespace) -> dict[str, Any]:
    """Read and check everything, then save the group and its members; on an error nothing remains."""
    bridge = _bridge()
    _validate(args)
    args.cwd = bridge._validated_cwd(args.cwd)
    requests = _member_requests(args)
    try:
        origin, root, _head = bridge_isolation.source_facts(args.cwd)
    except bridge_isolation.IsolationError as exc:
        raise TransitionError(str(exc)) from None
    if args.push not in (None, "never"):
        _check_push(root)
    notes = io.StringIO()
    try:
        with contextlib.redirect_stderr(notes):
            prepared = []
            for _label, values in requests:
                member = argparse.Namespace(**{**vars(args), **values})
                prompt, config = bridge._mission_creation_inputs(member, auto_continue=bool(member.auto_continue))
                prepared.append((member, prompt, config))
            group_id = _save(args, origin, prepared)
    finally:
        for line in dict.fromkeys(notes.getvalue().splitlines()):  # each note once, not once per member
            print(line, file=sys.stderr)
    return report(group_id)


def _check_push(root: Path) -> None:
    from .bridge_publish import push_target

    if isinstance(push_target(str(root), "bridge/new-branch"), str):
        raise ValueError("--push: no push remote is configured for new branches; set one with: "
                         f"git -C {shlex.quote(str(root))} config remote.pushDefault origin")


def _save(args: argparse.Namespace, origin: Path, prepared: list[tuple[argparse.Namespace, str, dict[str, Any]]]) -> str:
    bridge = _bridge()
    group_id = uuid.uuid4().hex
    issues = [str(config["issue"]["number"]) for _m, _p, config in prepared if config.get("issue")]
    name = args.name or (f"Issues {', '.join(issues)}" if issues else Path(str(args.file)).stem if args.file != "-" else "Plan")
    branch = bridge_isolation._git(origin, "symbolic-ref", "--short", "-q", "HEAD")
    created: list[dict[str, Any]] = []
    with bridge.open_store() as store:
        store_ops.create_group(store, group_id=group_id, name=name, at_once=args.at_once, expected=len(prepared), origin_cwd=str(origin),
                               origin_branch=branch.stdout.strip() or None, created_at=utc_now())
        try:
            for position, (member, prompt, config) in enumerate(prepared, 1):
                member.group_member = (group_id, position)  # saved in the same transaction as the mission
                created.append(bridge._create_mission_with_task(store, member, prompt, config)["mission"])
        except BaseException:
            _discard(created)
            store_ops.remove_group(store, group_id)
            raise
    return group_id


def _discard(missions: list[dict[str, Any]]) -> None:
    from .bridge_delete import delete_mission

    for mission in missions:
        try:
            delete_mission(str(mission["id"]), force=True)
        except (OSError, RuntimeError, TransitionError):
            print(f"warning: could not remove mission {fmt.short_id(mission['id'])}; remove it with: llm-bridge mission delete "
                  f"{fmt.short_id(mission['id'])} --yes", file=sys.stderr)


def format_created(value: dict[str, Any], config: dict[str, Any]) -> str:
    group = value["group"]
    short, count = fmt.short_id(group["id"]), len(value["members"])
    lines = [f"Created group {short} · {count} missions · {group['at_once']} at once"]
    budget = config.get("budget")
    if budget:
        from .bridge_budget import summary

        lines.append(_wrap(f"Budgets apply to each mission ({summary(budget, None)}); the group may use {count} times that."))
    lines.append(f"Next  llm-bridge group start {short}")
    return "\n".join(lines)


# -- start, stop, cancel, delete ------------------------------------------------------------------


def _start_member(mission: dict[str, Any]) -> str:
    bridge = _bridge()
    mission_id, status, config = str(mission["id"]), str(mission["status"]), mission["config"]
    if status in FINISHED_MISSION_STATUSES:
        return "already finished"
    if controller_running(mission_id):
        if status != "PAUSED":
            return "already running"
        with bridge.open_store() as store:
            result = bridge._apply_operator_command(store, mission_id, {"action": "resume"})
        if result.get("status") == "REJECTED":
            raise TransitionError(str((result.get("result") or {}).get("error") or "resume rejected"))
        return "resumed"
    from .bridge_runtime import launch_controller

    bridge.require_launchable_rotation(config, config.get("providers"), config.get("routes"), explicit=False)
    with contextlib.redirect_stdout(io.StringIO()):
        code = launch_controller(mission_id, headless=bool(config.get("headless", False)), native_tui=bool(config.get("native_tui", False)),
                                 providers=config.get("providers"), routes=config.get("routes"), attach=False)
    return "started" if code == 0 else "already running"


def _command(operation: str, mission_id: str) -> None:
    from . import bridge_commands as commands

    result = commands.dispatch(commands.CommandRequest(operation, mission_id=mission_id))
    if result.get("status") == "REJECTED":
        raise TransitionError(str((result.get("result") or {}).get("error") or f"{operation} rejected"))


def _stop_member(mission: dict[str, Any]) -> str:
    mission_id, status = str(mission["id"]), str(mission["status"])
    if status in FINISHED_MISSION_STATUSES:
        return "already finished"
    if status in {"CREATED", "STOPPED", "FAILED"} and not controller_running(mission_id):
        return "not running"
    _command("mission.stop", mission_id)
    return "stopping"


def _cancel_member(mission: dict[str, Any]) -> str:
    if str(mission["status"]) in FINISHED_MISSION_STATUSES:
        return "already finished"
    _command("mission.cancel", str(mission["id"]))
    return "cancelled"


def _delete_member(mission: dict[str, Any]) -> str:
    from .bridge_delete import delete_mission

    result = delete_mission(str(mission["id"]))
    worktree = result.get("worktree") or {}
    if worktree and not worktree["removed"]:
        return f"deleted; worktree kept: {worktree.get('reason')}"
    return "deleted"


_ACTIONS: dict[str, Callable[[dict[str, Any]], str]] = {"start": _start_member, "stop": _stop_member, "cancel": _cancel_member, "delete": _delete_member}


def _apply(action: str, group: dict[str, Any]) -> list[dict[str, Any]]:
    """One result per member; a failure of one does not stop the others."""
    with _bridge().open_store(readonly=True) as store:
        missions = [(row["position"], store.get_mission(row["mission_id"])) for row in store_ops.members(store.db, group["id"])]
    results = []
    for position, mission in missions:
        try:
            ok, outcome = True, _ACTIONS[action](mission)
        except (ValueError, KeyError, OSError, RuntimeError, TransitionError, SystemExit) as exc:
            ok, outcome = False, str(exc)
        results.append({"position": position, "mission": str(mission["id"]), "name": str(mission["name"]), "ok": ok, "outcome": outcome})
    return results


def format_results(action: str, group_id: str, results: list[dict[str, Any]]) -> str:
    short = fmt.short_id(group_id)
    failed = [r for r in results if not r["ok"]]
    title = {"start": "started", "stop": "stopped", "cancel": "cancelled", "delete": "deleted"}[action]
    lines = [f"Group {short}: {len(results) - len(failed)} of {len(results)} {title}" if failed else f"Group {short}: {title}"]
    for item in results:
        head = f"  {item['position']}  {fmt.short_id(item['mission'])}  {fmt._clip(item['name'], 16)}"
        if item["ok"] and len(head) + 2 + len(item["outcome"]) <= _WIDTH:
            lines.append(f"{head}  {item['outcome']}")
        else:
            lines.append(head + ("" if item["ok"] else "  " + ("kept" if action == "delete" else "failed")))
            lines.append(_wrap(fmt.printable(item["outcome"]), "     "))
    if action == "start":
        lines.append(f"Next  llm-bridge group status {short}")
    elif action == "delete" and failed:
        lines.append(f"Next  after what is named above is done: llm-bridge group delete {short}")
    elif failed:
        lines.append(f"Next  llm-bridge group {action} {short}")
    return "\n".join(lines)


def _confirm(args: argparse.Namespace, action: str, short: str) -> bool:
    if args.yes:
        return True
    what = ("Cancel every unfinished mission of group" if action == "cancel" else "Delete the merged missions, tasks and logs of group")
    question = f"{what} {short}? This cannot be undone."
    if sys.stdin.isatty() and sys.stderr.isatty():
        print(f"{question} Type y to go on, anything else keeps them: ", end="", file=sys.stderr, flush=True)
        try:
            if input().strip().lower() in {"y", "yes"}:
                return True
        except EOFError:
            pass
        print(f"Kept group {short}; nothing was changed", file=sys.stderr)
        return False
    from .bridge_help import error_text

    print(error_text(f"{question} Pass --yes when there is no terminal to ask on: llm-bridge group {action} {short} --yes", "usage"), file=sys.stderr)
    return False


def _print(value: Any, as_json: bool, text: str) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) if as_json else text)


def run_group(args: argparse.Namespace) -> int:
    """The command: 0 done; 1 a member could not be handled; 3 no such group; 4 wrong state or a member was kept."""
    bridge = _bridge()
    as_json = bool(args.json)
    action = args.group_action
    if action == "create":
        from .bridge_github import GithubError

        try:
            value = create(args)
        except GithubError as exc:
            if not str(exc).startswith("cannot read issue"):
                raise
            return int(bridge._fail(f"{exc} · nothing was created", "failed", 1, as_json))
        with bridge.open_store(readonly=True) as store:
            config = store.get_mission(value["members"][0]["mission"])["config"]
        _print(_public(value), as_json, format_created(value, config))
        return 0
    group = resolve_group(args.group)
    short = fmt.short_id(group["id"])
    if action == "status":
        value = report(group["id"])
        _print(_public(value), as_json, format_status(value))
        return 0
    if action == "start":
        with bridge.open_store(readonly=True) as store:
            created = len(store_ops.members(store.db, group["id"]))
        if created < group["expected"]:
            return int(bridge._fail(
                f"group {short} is incomplete: {created} of {group['expected']} created; delete it and create it again: llm-bridge group delete {short}",
                "group-incomplete", 4, as_json))
    if action in {"cancel", "delete"} and not _confirm(args, action, short):
        return 2
    results = _apply(action, group)
    if action == "delete":
        with bridge.open_store() as store:
            if not store_ops.members(store.db, group["id"]):
                store_ops.remove_group(store, group["id"])
    ok = all(item["ok"] for item in results)
    _print({"schema_version": 1, "group": {"id": group["id"], "name": group["name"]}, "ok": ok, "results": results},
           as_json, format_results(action, group["id"], results))
    if ok:
        return 0
    return 4 if action == "delete" else 1
