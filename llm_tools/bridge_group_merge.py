"""``group merge``: combine the finished members of a group on one branch and verify after each merge.

Merges and verifier runs happen in the group's own worktree on a detached HEAD, so the group branch
only ever moves from one verified commit to the next. Both commits are saved in
``mission_groups.merge_json`` before the branch moves, so a call that was killed at any point is
continued by the next one. The user's checkout and the members' branches are only read.
"""

from __future__ import annotations

import contextlib
import fcntl
import glob
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

from . import bridge_format as fmt
from . import bridge_group_store as store_ops
from . import bridge_isolation, bridge_publish, bridge_runtime, bridge_setup, bridge_verifier_guard
from .bridge_store import default_state_dir

_QUIET = ("-c", "rerere.enabled=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false")


class Stop(Exception):
    """The merge cannot go on; ``code`` and ``status`` are those of the command's error."""

    def __init__(self, message: str, code: str = "wrong-state", status: int = 4) -> None:
        super().__init__(message)
        self.code, self.status = code, status


def _git(directory: str | Path, *args: str, pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", "-C", str(directory), *_QUIET, *args], capture_output=True, text=True, errors="replace",
                              env=bridge_publish._git_env(), stdin=subprocess.DEVNULL, timeout=bridge_publish.GIT_TIMEOUT_SECONDS,
                              check=False, pass_fds=pass_fds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Stop(f"git could not run in {directory}: {exc}", "failed", 1) from None


def _out(directory: str | Path, *args: str) -> str:
    done = _git(directory, *args)
    if done.returncode != 0:
        raise Stop(f"git {args[0]} failed in {directory}: {(done.stderr or done.stdout).strip()}", "failed", 1)
    return done.stdout.strip()


def _commit(directory: str | Path, ref: str) -> str:
    return _git(directory, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").stdout.strip()


def _ancestor(repo: str | Path, commit: str, of: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", commit, of).returncode == 0


def saved(group: dict[str, Any]) -> dict[str, Any] | None:
    return json.loads(group["merge_json"]) if group.get("merge_json") else None


def _save(group_id: str, state: dict[str, Any]) -> None:
    from . import bridge

    with bridge.open_store() as store:
        with store._transaction():
            store.db.execute("UPDATE mission_groups SET merge_json=? WHERE id=?", (json.dumps(state), group_id))


def _folder(group_id: str) -> Path:
    return default_state_dir() / "groups" / group_id


@contextlib.contextmanager
def _locked(group_id: str, again: str) -> Iterator[int]:
    path = default_state_dir() / "groups" / f"{group_id}.lock"
    _folder(group_id).mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop(f"group merge or delete is already running for this group; when it has ended: {again}") from None
        yield handle
    finally:
        os.close(handle)


def _repo(group: dict[str, Any]) -> str:
    top = _git(group["origin_cwd"], "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise Stop(f"the source repository {group['origin_cwd']} is not available")
    return top.stdout.strip()


def _into(group: dict[str, Any]) -> str:
    return f"refs/heads/{group['origin_branch']}" if group.get("origin_branch") else "HEAD"


def merge_line(group: dict[str, Any], branch: str) -> str:
    """The one command that brings the group branch into the user's branch."""
    repo = str(Path(group["origin_cwd"]))
    top = _git(repo, "rev-parse", "--show-toplevel").stdout.strip() or repo
    git = f"git -C {shlex.quote(top)}"
    target = group.get("origin_branch")
    if target and _git(top, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() != target:
        return f"{git} switch {shlex.quote(target)} && {git} merge --no-edit {branch}"
    return f"{git} merge --no-edit {branch}"


# -- the group worktree ---------------------------------------------------------------------------


def _clean(tree: Path, state: dict[str, Any]) -> None:
    """Drop what a merge or a verifier run left behind; ignored files and what ``--setup`` made stay."""
    _out(tree, "reset", "-q", "--hard", "HEAD")
    _out(tree, "clean", "-q", "-fd", *(part for name in state.get("setup_untracked", []) for part in ("-e", "/" + glob.escape(name))))


def _rest(tree: Path, state: dict[str, Any]) -> None:
    """Leave the worktree clean on the group branch."""
    _clean(tree, state)
    _out(tree, "checkout", "-q", "-f", state["branch"])


def _untracked(tree: Path) -> list[str]:
    return [name for name in _git(tree, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0") if name]


def _dirty(tree: Path, state: dict[str, Any]) -> list[str]:
    ours = set(state.get("setup_untracked", []))
    changed = _git(tree, "diff", "--name-only", "HEAD", "-z").stdout.split("\0")
    return [name for name in [*changed, *_untracked(tree)] if name and name not in ours]


def _record_ignored(tree: Path, state: dict[str, Any]) -> None:
    """Ignored paths that appeared during a run of ours may be removed with the worktree (as for ``--setup``)."""
    before = state.pop("before", None)
    if before is not None:
        state["setup_paths"] = bridge_setup.made_paths(state.get("setup_paths") or {}, before, bridge_isolation.ignored(tree))


def _end_left_over(state: dict[str, Any]) -> None:
    """A killed call may have left its setup or verifier running."""
    process = state.pop("process", None)
    if process:
        with contextlib.suppress(OSError, RuntimeError):
            bridge_runtime._terminate_owned_process_group(int(process[0]), str(process[1]))


def _open_tree(repo: str, tree: Path, state: dict[str, Any]) -> None:
    """The group worktree, clean; a person's commit or edit in it is refused."""
    branch, ref = state["branch"], f"refs/heads/{state['branch']}"
    again = state["again"]
    if not (tree / ".git").exists() or _git(tree, "rev-parse", "--verify", "HEAD").returncode != 0:
        _git(repo, "worktree", "remove", "-f", "-f", str(tree))  # what a killed `worktree add` left
        shutil.rmtree(tree, ignore_errors=True)
        _git(repo, "worktree", "prune")
        tree.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _out(repo, "worktree", "add", "-q", "--detach", str(tree), state["verified"])
        return
    _git(repo, "worktree", "unlock", str(tree))  # a killed `worktree add` leaves it locked
    _end_left_over(state)
    for lock in ("index.lock", "HEAD.lock"):  # stale: this process holds the group's lock
        Path(_out(tree, "rev-parse", "--absolute-git-dir"), lock).unlink(missing_ok=True)
    (Path(repo) / _out(repo, "rev-parse", "--git-common-dir") / f"{ref}.lock").unlink(missing_ok=True)
    head = _commit(tree, "HEAD")
    on = _git(tree, "symbolic-ref", "-q", "HEAD").stdout.strip()
    if on:
        changed = _dirty(tree, state)
        if changed:
            quoted = f"git -C {shlex.quote(str(tree))}"
            raise Stop(f"the group worktree has uncommitted changes ({bridge_isolation.shown(', '.join(changed[:5]))}); "
                       f"to discard them:\n  {quoted} reset -q --hard && {quoted} clean -q -fd\nthen: {again}")
    elif head not in {state["verified"], state["previous"], state.get("trial")}:
        parents = _out(tree, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        if parents != [state["verified"], state.get("pending")]:  # otherwise: killed right after the merge
            raise Stop(_foreign(repo, tree, state, head))


def _foreign(repo: str, tree: Path, state: dict[str, Any], head: str) -> str:
    """Name a commit a person made, with the command that keeps it and puts the branch back."""
    subject = bridge_isolation.shown(_git(repo, "log", "-1", "--format=%h %an: %s", head).stdout.strip())
    if (tree / ".git").exists():
        keep, back = f"git -C {shlex.quote(str(tree))}", f"checkout -q -B {state['branch']} {state['verified']}"
    else:
        keep, back = f"git -C {shlex.quote(repo)}", f"update-ref refs/heads/{state['branch']} {state['verified']}"
    return (f"{state['branch']} has a commit that group merge did not make ({subject}); nothing was changed. To keep it on another branch:\n"
            f"  {keep} branch keep-{head[:10]} {head} && {keep} {back}\n"
            f"then: {state['again']}")


def _prepare(group: dict[str, Any], repo: str, state: dict[str, Any] | None, again: str) -> tuple[Path, dict[str, Any], str]:
    """Check everything, then open the worktree detached at the last verified commit; returns a note for the output."""
    tip = _commit(repo, _into(group))
    if not tip:
        raise Stop(f"branch {group.get('origin_branch')}, which the members came from, no longer exists")
    fresh = state is None
    if state is None:
        state = {"branch": bridge_isolation.branch_name(group["name"], group["id"]), "base": tip, "verified": tip, "previous": tip}
    branch, tree = state["branch"], bridge_isolation.worktrees_root(default_state_dir()) / f"group-{group['id']}"
    state["again"] = again
    listing = _out(repo, "worktree", "list", "--porcelain")
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        if f"branch refs/heads/{branch}" in lines and Path(lines[0][len("worktree "):]).resolve() != tree.resolve():
            where = lines[0][len("worktree "):]
            raise Stop(f"{branch} is checked out in {where}, so it cannot be moved; switch that checkout to another branch:\n"
                       f"  git -C {shlex.quote(where)} switch {shlex.quote(group.get('origin_branch') or '--detach')}\nthen: {again}")
    current = _commit(repo, f"refs/heads/{branch}")
    if current and (fresh or current not in {state["verified"], state["previous"]}):
        if fresh or not _ancestor(repo, current, tip):
            raise Stop(_foreign(repo, tree, state, current))
        state["verified"] = state["previous"] = current
    if fresh:
        _save(group["id"], state)  # recorded before the branch and worktree exist
    _open_tree(repo, tree, state)
    _record_ignored(tree, state)
    note = ""
    if _ancestor(repo, state["verified"], tip):  # nothing here that the user's branch lacks: start from its tip
        state["previous"], state["verified"] = state["verified"], tip
    elif not _ancestor(repo, tip, state["verified"]) and tip != state["base"]:
        note = f"{group.get('origin_branch') or 'HEAD'} has moved since the group branch was made; the last command combines both or shows the conflicts."
    _save(group["id"], state)
    _out(tree, "checkout", "-q", "--detach")  # first, so that a kill below never leaves changed files on the branch
    _clean(tree, state)
    _out(tree, "checkout", "-q", "-f", "--detach", state["verified"])
    if current != state["verified"]:
        _out(repo, "update-ref", f"refs/heads/{branch}", state["verified"], current)
    return tree, state, note


# -- setup and verifier ---------------------------------------------------------------------------


def _run(group_id: str, tree: Path, state: dict[str, Any], argv: list[str], cwd: Path, timeout: float, log: Path,
         stopped: list[int]) -> dict[str, Any]:
    """One bounded command in the group worktree; the whole process tree ends with it (timeout or Ctrl-C)."""
    owned: list[tuple[int, str]] = []

    def started(pid: int, token: str) -> None:
        owned.append((pid, token))
        state["process"] = [pid, token]
        _save(group_id, state)

    def kill(proc: Any) -> None:
        for pid, token in owned:
            with contextlib.suppress(OSError, RuntimeError):
                bridge_runtime._terminate_owned_process_group(pid, token)
        bridge_runtime._kill_process_group(proc)

    state["before"] = bridge_isolation.ignored(tree)
    _save(group_id, state)
    try:
        result = bridge_runtime._run_bounded_verifier(argv, str(cwd), timeout, log, on_started=started, kill=kill,
                                                      should_stop=lambda: bool(stopped))
    except OSError as exc:
        log.write_text(f"could not start: {exc}\n", encoding="utf-8")
        result = {"exit_code": None, "timed_out": False, "output": b"", "output_truncated": False}
    _record_ignored(tree, state)
    state.pop("process", None)
    _save(group_id, state)
    if stopped:
        raise KeyboardInterrupt
    return result


def _passed(result: dict[str, Any]) -> bool:
    """As for a mission: exit status 0, complete output and no ``"passed": false`` in it."""
    if result["exit_code"] != 0 or result["timed_out"] or result["output_truncated"]:
        return False
    try:
        payload = json.loads(result["output"])
    except ValueError:
        return True
    return not (isinstance(payload, dict) and payload.get("passed") is False)


def _changed_verifier(verifier: dict[str, Any], cwd: Path) -> tuple[list[str], str]:
    changed = bridge_verifier_guard.changed_verifier_files(verifier, cwd)
    content = [(name, bridge_verifier_guard._digest(cwd / name)) for name in changed]
    return changed, hashlib.sha256(json.dumps(content).encode()).hexdigest()[:12]


def _verify(group_id: str, tree: Path, state: dict[str, Any], mission: dict[str, Any], task: dict[str, Any], cwd: Path,
            log: Path, stopped: list[int]) -> dict[str, Any]:
    verifier = mission["config"]["verifier"]
    context = log.with_suffix(".json")
    context.write_text(json.dumps({"mission_id": mission["id"], "objective": mission["objective"], "cwd": str(cwd), "task_id": task["id"],
                                   "title": task["title"], "revision": task["revision"], "prompt": task["prompt"],
                                   "acceptance": task["acceptance"]}), encoding="utf-8")
    values = {"{context}": str(context), "{mission_id}": str(mission["id"]), "{task_id}": str(task["id"]),
              "{revision}": str(task["revision"]), "{cwd}": str(cwd)}
    argv = [next((value + arg[len(key):] for key, value in values.items() if arg.startswith(key)), arg) for arg in verifier["argv"]]
    try:
        return _run(group_id, tree, state, argv, cwd, float(verifier.get("timeout_seconds", 300)), log, stopped)
    finally:
        context.unlink(missing_ok=True)


# -- the command ----------------------------------------------------------------------------------


def _members(group_id: str) -> list[dict[str, Any]]:
    from . import bridge

    with bridge.open_store(readonly=True) as store:
        result = []
        for row in store_ops.members(store.db, group_id):
            mission = store.get_mission(row["mission_id"])
            task = store.db.execute("SELECT id FROM tasks WHERE mission_id=? ORDER BY ordinal DESC LIMIT 1", (row["mission_id"],)).fetchone()
            result.append({**mission, "position": row["position"], "task": store.get_task(int(task["id"]))})
    return result


def _by_hand(mission: dict[str, Any], branch: str, again: str) -> str:
    """The commands that fix a member: merge the group branch into it, in its own worktree."""
    quoted = f"git -C {shlex.quote(str(mission['worktree_path']))}"
    return (f"To solve it in the member's worktree:\n  {quoted} merge --no-edit {branch}\n"
            f"edit the files, then:\n  {quoted} add -A && {quoted} commit --no-edit\nthen: {again}")


def _merge_one(group: dict[str, Any], repo: str, tree: Path, state: dict[str, Any], mission: dict[str, Any], head: str,
               approve: str | None, lock: int, stopped: list[int]) -> None:
    again, branch, name = state["again"], state["branch"], f"{mission['position']}  {fmt.printable(mission['name'])}"
    log = _folder(group["id"]) / f"verify-{mission['position']}.log"
    cwd = tree / Path(mission["cwd"]).resolve().relative_to(Path(mission["worktree_path"]).resolve())
    setup = mission["config"].get("setup")
    if setup and not state.get("setup_done"):
        setup_log = _folder(group["id"]) / "setup.log"
        result = _run(group["id"], tree, state, [str(a) for a in setup["argv"]], cwd, float(setup["timeout_seconds"]), setup_log, stopped)
        if result["exit_code"] != 0 or result["timed_out"]:
            raise Stop(f"--setup failed in the group worktree · log: {setup_log}\nfix the cause, then: {again}", "setup-failed", 1)
        _out(tree, "reset", "-q", "--hard", "HEAD")
        state["setup_untracked"], state["setup_done"] = _untracked(tree), True
    state["pending"] = head
    _save(group["id"], state)
    done = _git(tree, "merge", "-q", "--no-ff", "--no-edit", "-m", f"Merge {mission['branch']} into {branch}", head, pass_fds=(lock,))
    if stopped:
        raise KeyboardInterrupt
    if done.returncode != 0:
        conflicts = _git(tree, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
        if conflicts:
            raise Stop(f"{name}: merge conflict between {mission['branch']} and {branch} in {bridge_isolation.shown(', '.join(conflicts[:10]))}\n"
                       + _by_hand(mission, branch, again), "merge-conflict", 1)
        why = bridge_isolation.shown((done.stderr or done.stdout).strip()[:600])
        raise Stop(f"{name}: git could not commit the merge: {why}\nfix what git names (hook, signing, user.name and user.email), then: {again}",
                   "failed", 1)
    state["trial"] = _commit(tree, "HEAD")
    _save(group["id"], state)
    changed, token = _changed_verifier(mission["config"]["verifier"], cwd)
    if changed and approve == token:
        state["approved"] = [*state.get("approved", []), token]
    if changed and token not in state.get("approved", []):
        raise Stop(f"{name}: verifier files changed since the mission was created: {bridge_isolation.shown(', '.join(changed[:10]))}; "
                   f"the verifier was not run. Read them:\n  git -C {shlex.quote(repo)} diff {state['verified'][:12]} {state['trial'][:12]} -- "
                   f"{shlex.join(changed[:10])}\nto run the verifier with them: {again} --approve-verifier {token}", "verifier-failed", 1)
    result = _verify(group["id"], tree, state, mission, mission["task"], cwd, log, stopped)
    if not _passed(result):
        outcome = "timed out" if result["timed_out"] else f"exit status {result['exit_code']}"
        raise Stop(f"{name}: the verifier failed after merging {mission['branch']} ({outcome}); the merge is not kept · log: {log}\n"
                   + _by_hand(mission, branch, again), "verifier-failed", 1)
    old = state["verified"]
    state["previous"], state["verified"] = old, state["trial"]
    _save(group["id"], state)
    _out(repo, "update-ref", f"refs/heads/{branch}", state["verified"], old)
    _clean(tree, state)
    _out(tree, "checkout", "-q", "-f", "--detach", state["verified"])


def merge(group: dict[str, Any], approve: str | None, say: Any) -> None:
    """Merge every finished member that is not in the group branch yet; ``say`` gets one line at a time."""
    short = fmt.short_id(group["id"])
    again = f"llm-bridge group merge {short}"
    stopped: list[int] = []
    with _locked(group["id"], again) as lock:
        from . import bridge

        with bridge.open_store() as store:  # read again: another call may have just ended
            group = next(row for row in store_ops.groups(store.db) if row["id"] == group["id"])
        repo = _repo(group)
        members = _members(group["id"])
        state = saved(group)
        ready: list[tuple[dict[str, Any], str]] = []
        skipped: list[str] = []
        for mission in members:
            head = _commit(repo, f"refs/heads/{mission.get('branch')}")
            why = (f"not finished ({mission['status']})" if mission["status"] != "COMPLETED"
                   else "no commit" if not head or head == mission.get("base_commit") else "")
            if why:
                skipped.append(f"  {mission['position']}  {fmt.printable(mission['name'])}  skipped: {why}")
            else:
                ready.append((mission, head))
        if not ready and state is None:
            for line in skipped:
                say(line)
            raise Stop(f"no finished member to merge yet; wait for one: llm-bridge wait --group {short} --any, then: {again}")
        previous_handlers = {sig: signal.signal(sig, lambda *_: stopped.append(1)) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        tree = None
        try:
            tree, state, note = _prepare(group, repo, state, again)
            say(f"Group {short} · merging into {state['branch']}")
            if note:
                say(note)
            for line in skipped:
                say(line)
            for mission, head in ready:
                if stopped:
                    raise KeyboardInterrupt
                name = f"  {mission['position']}  {fmt.printable(mission['name'])}"
                if _ancestor(repo, head, state["verified"]):
                    say(f"{name}  already in")
                    continue
                _merge_one(group, repo, tree, state, mission, head, approve, lock, stopped)
                say(f"{name}  merged, verifier passed")
        except (KeyboardInterrupt, Stop):
            if stopped:
                raise Stop(f"interrupted · {state and state['branch']} is at its last verified commit; continue with: {again}",
                           "failed", 130) from None
            raise
        finally:
            if tree is not None and state is not None:
                _rest(tree, state)
                _record_ignored(tree, state)
                _save(group["id"], state)
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
    if _ancestor(repo, state["verified"], _into(group)):
        say(f"Everything merged is already in {group.get('origin_branch') or 'HEAD'}.\nNext  llm-bridge group delete {short}")
    else:
        say(f"Next  {merge_line(group, state['branch'])}")


def cleanup(group: dict[str, Any]) -> tuple[bool, str]:
    """After the last member was deleted: remove the group branch and worktree when nothing in them can be lost."""
    state = saved(group)
    if state is None:
        return True, ""
    short = fmt.short_id(group["id"])
    again = f"llm-bridge group delete {short}"
    branch = state["branch"]
    tree = bridge_isolation.worktrees_root(default_state_dir()) / f"group-{group['id']}"
    try:
        with _locked(group["id"], again):
            repo = _repo(group)
            current = _commit(repo, f"refs/heads/{branch}")
            if current or tree.exists():
                if current and current not in {state["verified"], state["previous"]} and not _ancestor(repo, current, _into(group)):
                    state["again"] = again
                    raise Stop(_foreign(repo, tree, state, current))
                if (tree / ".git").exists() and not _git(tree, "symbolic-ref", "-q", "HEAD").stdout.strip():
                    _open_tree(repo, tree, {**state, "again": again})  # a killed merge left it detached
                    _rest(tree, state)
                for name in state.get("setup_untracked", []):
                    (tree / name).unlink(missing_ok=True)
                released = bridge_isolation.release({"worktree_path": str(tree), "branch": branch, "origin_cwd": repo,
                                                     "origin_branch": group.get("origin_branch"),
                                                     "config": {"setup_paths": state.get("setup_paths")}})
                if not released["removed"] or _commit(repo, f"refs/heads/{branch}"):
                    quoted = f"git -C {shlex.quote(repo)}"
                    raise Stop(f"kept {branch} and {tree}: {released.get('reason') or 'git could not delete the branch'}.\nMerge it first:\n"
                               f"  {merge_line(group, branch)}\nor discard it:\n  {quoted} worktree remove --force {shlex.quote(str(tree))} ; "
                               f"{quoted} branch -D {branch}\nthen: {again}")
            shutil.rmtree(_folder(group["id"]), ignore_errors=True)
            (_folder(group["id"]).parent / f"{group['id']}.lock").unlink(missing_ok=True)
    except Stop as exc:
        return False, str(exc)
    return True, f"Removed the group branch {branch} and its worktree."


def run(group: dict[str, Any], approve: str | None, as_json: bool) -> int:
    from . import bridge

    lines: list[str] = []

    def say(line: str) -> None:
        lines.append(line)
        if not as_json:
            print(line, flush=True)

    try:
        merge(group, approve, say)
    except Stop as exc:
        if as_json:
            return int(bridge._fail(str(exc), exc.code, exc.status, True))
        from .bridge_help import error_text

        print(error_text(str(exc), exc.code), file=sys.stderr)  # not wrapped: the commands in it must stay whole
        return exc.status
    if as_json:
        print(json.dumps({"schema_version": 1, "group": {"id": group["id"]}, "ok": True, "lines": lines}, ensure_ascii=False, indent=2))
    return 0
