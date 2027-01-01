"""``group merge``: combine the finished members of a group on one branch and verify after each merge.

Each call makes a fresh worktree at the last verified commit, merges and verifies there on a detached
HEAD and removes it again, so the group branch only ever moves from one verified commit to the next.
``mission_groups.merge_json`` records both commits before the branch moves, and the worktree and
running process before they exist, so the next call continues after a kill and removes what this one
left. The user's checkout, the user's other worktrees and the members' branches are only read.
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
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from . import bridge_format as fmt
from . import bridge_group_store as store_ops
from . import bridge_isolation, bridge_publish, bridge_runtime, bridge_verifier_guard
from .bridge_store import default_state_dir

_QUIET = ("-c", "rerere.enabled=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false")
_TOKEN = 16  # characters of the verifier hash that the operator has to give
_held: list[int] = []  # the group lock, given to every git child so that an orphaned one keeps it


class Stop(Exception):
    """The merge cannot go on; ``code`` and ``status`` are those of the command's error."""

    def __init__(self, message: str, code: str = "wrong-state", status: int = 4, *, held: bool = False) -> None:
        super().__init__(message)
        self.code, self.status, self.held = code, status, held  # held: the merge waits for an approval


def _git(directory: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Git in its own session: Ctrl-C reaches this process only, and the step in progress ends whole."""
    try:
        return subprocess.run(["git", "-C", str(directory), *_QUIET, *args], capture_output=True, text=True, errors="replace",
                              env=bridge_publish._git_env(), stdin=subprocess.DEVNULL, timeout=bridge_publish.GIT_TIMEOUT_SECONDS,
                              check=False, pass_fds=tuple(_held), start_new_session=True)
    except subprocess.TimeoutExpired:
        raise Stop(f"git {args[0]} did not finish within {bridge_publish.GIT_TIMEOUT_SECONDS:g} s in {directory} (a slow hook or filter?)",
                   "failed", 1) from None
    except OSError as exc:
        raise Stop(f"git could not run in {directory}: {exc}", "failed", 1) from None


def _said(text: str) -> str:
    """Git's message, printable, with its line breaks."""
    return "\n".join(bridge_isolation.shown(line) for line in text.strip()[:600].splitlines())


def _out(directory: str | Path, *args: str) -> str:
    done = _git(directory, *args)
    if done.returncode != 0:
        raise Stop(f"git {args[0]} failed in {directory}: {_said(done.stderr or done.stdout)}", "failed", 1)
    return done.stdout.strip()


def _commit(directory: str | Path, ref: str) -> str:
    return _git(directory, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").stdout.strip()


def _ancestor(repo: str | Path, commit: str, of: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", commit, of).returncode == 0


def saved(group: dict[str, Any]) -> dict[str, Any] | None:
    return json.loads(group["merge_json"]) if group.get("merge_json") else None


def _save(group_id: str, state: dict[str, Any], **event: Any) -> None:
    from . import bridge

    with bridge.open_store() as store:
        store.save_group_merge(group_id, state, **event)


def _not_merged(group_id: str, state: dict[str, Any] | None, event_kind: str, reason: str) -> None:
    """End the merge that ``state`` names, if there is one, with its event."""
    member = (state or {}).pop("merging", None)
    if state is not None and member:
        _save(group_id, state, mission_id=member, event_kind=event_kind, data={"reason": reason})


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
        _held.append(handle)
        yield handle
    finally:
        _held.clear()
        os.close(handle)


def _repo(group: dict[str, Any]) -> str:
    top = _git(group["origin_cwd"], "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise Stop(f"the source repository {group['origin_cwd']} is not available")
    return top.stdout.strip()


def _into(group: dict[str, Any]) -> str:
    return f"refs/heads/{group['origin_branch']}" if group.get("origin_branch") else "HEAD"


def merge_line(group: dict[str, Any], branch: str) -> str | None:
    """The one command that brings the group branch into the user's branch; ``None`` when that branch is gone."""
    repo = str(Path(group["origin_cwd"]))
    top = _git(repo, "rev-parse", "--show-toplevel").stdout.strip() or repo
    git = f"git -C {shlex.quote(top)}"
    target = group.get("origin_branch")
    if target and not _commit(top, f"refs/heads/{target}"):
        return None
    if target and _git(top, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() != target:
        return f"{git} switch {shlex.quote(target)} && {git} merge --no-edit {branch}"
    return f"{git} merge --no-edit {branch}"


# -- the worktree of one call ---------------------------------------------------------------------


def _tree_path(group_id: str) -> Path:
    return bridge_isolation.worktrees_root(default_state_dir()) / f"group-{group_id}"


def _writable(tree: Path) -> None:
    """A verifier may leave read-only folders, which neither git nor ``rmtree`` can empty."""
    with contextlib.suppress(OSError):
        os.chmod(tree, os.stat(tree).st_mode | stat.S_IRWXU)
    for root, folders, _files in os.walk(tree):
        for name in folders:
            path = os.path.join(root, name)
            with contextlib.suppress(OSError):
                mode = os.lstat(path).st_mode
                if stat.S_ISDIR(mode):
                    os.chmod(path, mode | stat.S_IRWXU)


def _remove_tree(group_id: str, repo: str, state: dict[str, Any]) -> None:
    """Remove the worktree that ``state`` records, and the process a killed call left in it; nothing else."""
    process = state.pop("process", None)
    if process:
        with contextlib.suppress(OSError, RuntimeError):
            bridge_runtime._terminate_owned_process_group(int(process[0]), str(process[1]))
    tree = state.get("tree")
    if not tree:
        return
    _writable(Path(tree))
    _git(repo, "worktree", "unlock", tree)  # a killed `worktree add` leaves it locked
    _git(repo, "worktree", "remove", "-f", "-f", tree)
    shutil.rmtree(tree, ignore_errors=True)
    _git(repo, "worktree", "remove", "-f", "-f", tree)  # the registration of a folder that git could not remove itself
    del state["tree"]
    _save(group_id, state)


def _make_tree(group_id: str, repo: str, state: dict[str, Any]) -> Path:
    tree = _tree_path(group_id)
    tree.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state["tree"] = str(tree)
    _save(group_id, state)  # recorded first
    _out(repo, "worktree", "add", "-q", "--detach", str(tree), state["verified"])
    return tree


def _changes(tree: Path) -> set[str]:
    return {entry for entry in _git(tree, "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none").stdout.split("\0") if entry}


def _submodules(tree: Path, expected: set[str] | None, name: str) -> None:
    """Bring initialised submodules to the commits of HEAD; a verifier must not see others than the merge holds."""
    if not any(line[:1] != "-" for line in _git(tree, "submodule", "status").stdout.splitlines()):
        return
    done = _git(tree, "submodule", "update", "-q", "--recursive", "--force")
    left = [] if expected is None else sorted(_changes(tree) - expected)
    if done.returncode != 0 or left:
        why = _said(done.stderr) if done.returncode != 0 else bridge_isolation.shown(", ".join(entry[3:] for entry in left[:5]))
        raise Stop(f"{name}: the submodules could not be brought to the merged commits, so the verifier was not run: {why}", "failed", 1)


def _clean(tree: Path, dirt: set[str]) -> None:
    """Drop what a run or a hook changed; ``dirt`` is the status of what --setup added, whose new files stay."""
    _writable(tree)
    _out(tree, "reset", "-q", "--hard", "HEAD")
    keep = (entry[3:] for entry in dirt if entry.startswith("??"))
    _out(tree, "clean", "-q", "-ffd", *(part for path in keep for part in ("-e", "/" + glob.escape(path))))


def _drop_ignored(tree: Path, setup_made: set[str], setup_ended: float) -> None:
    """Ignored files of an earlier verifier run must not decide the next one; dependency folders and --setup's stay."""
    _writable(tree)
    for path in bridge_isolation.ignored(tree):
        if not bridge_isolation._disposable(path):
            if path in setup_made:
                for name in list(bridge_isolation.newer(tree / path, setup_ended)) if path.endswith("/") else ():
                    (tree / path / name).unlink()
            elif path.endswith("/"):
                shutil.rmtree(tree / path)
            else:
                (tree / path).unlink()


def _foreign(repo: str, state: dict[str, Any], head: str, again: str) -> str:
    """Name a commit a person made, with the command that keeps it and puts the branch back."""
    subject = bridge_isolation.shown(_git(repo, "log", "-1", "--format=%h %an: %s", head).stdout.strip())
    git = f"git -C {shlex.quote(repo)}"
    return (f"{state['branch']} has a commit that group merge did not make ({subject}); nothing was changed. To keep it on another branch:\n"
            f"  {git} branch keep-{head[:10]} {head} && {git} update-ref refs/heads/{state['branch']} {state['verified']} {head}\n"
            f"then:\n  {again}")


def _elsewhere(repo: str, branch: str, again: str) -> None:
    for block in _out(repo, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        if f"branch refs/heads/{branch}" in lines:
            where = lines[0][len("worktree "):]
            raise Stop(f"{branch} is checked out in {where}, so it cannot be moved; detach that checkout:\n"
                       f"  git -C {shlex.quote(where)} switch --detach\nthen:\n  {again}")


def _prepare(group: dict[str, Any], repo: str, state: dict[str, Any] | None, again: str, base: str) -> tuple[dict[str, Any], str]:
    """Check everything and move the group branch to the commit this call starts from; returns a note for the output."""
    target = group.get("origin_branch")
    tip = _commit(repo, _into(group))
    if not tip:
        raise Stop(f"branch {target}, which the missions came from, no longer exists; to make it again:\n"
                   f"  git -C {shlex.quote(repo)} branch {shlex.quote(str(target))} {(state or {}).get('base') or base}\nthen:\n  {again}")
    fresh = state is None
    if state is None:
        state = {"branch": bridge_isolation.branch_name(group["name"], group["id"]), "base": tip, "verified": tip, "previous": tip}
    ref = f"refs/heads/{state['branch']}"
    _not_merged(group["id"], state, "group-merge-failed", "interrupted")  # a call that was killed left it
    _remove_tree(group["id"], repo, state)
    _elsewhere(repo, state["branch"], again)
    (Path(repo) / _out(repo, "rev-parse", "--git-common-dir") / f"{ref}.lock").unlink(missing_ok=True)  # stale: the lock is held
    current = _commit(repo, ref)
    if current and (fresh or current not in {state["verified"], state["previous"]}):
        if fresh or not _ancestor(repo, current, tip):
            raise Stop(_foreign(repo, state, current, again))
        state["verified"] = state["previous"] = current
    note = ""
    if _ancestor(repo, state["verified"], tip):  # nothing here that the user's branch lacks: start from its tip
        state["previous"], state["verified"] = state["verified"], tip
    elif not _ancestor(repo, tip, state["verified"]) and tip != state["base"]:
        note = f"{target or 'HEAD'} has moved since the group branch was made; the last command combines both or shows the conflicts."
    _save(group["id"], state)  # recorded before the branch moves
    if current != state["verified"]:
        _out(repo, "update-ref", ref, state["verified"], current)
    return state, note


# -- setup and verifier ---------------------------------------------------------------------------


_GATE = """import os, signal, sys
gate = int(sys.argv[1])
if not os.read(gate, 1): sys.exit(1)
os.close(gate)
for name in (signal.SIGPIPE, signal.SIGXFSZ): signal.signal(name, signal.SIG_DFL)  # Python ignores both, and exec passes that on
try: os.execvp(sys.argv[2], sys.argv[2:])
except OSError as exc: sys.exit(f"could not start: {exc}")"""


def _run(group_id: str, tree: Path, state: dict[str, Any], argv: list[str], cwd: Path, timeout: float, log: Path,
         stopped: list[int]) -> dict[str, Any]:
    """One bounded command in the worktree; the whole process tree ends with it (timeout or Ctrl-C)."""
    owned: list[tuple[int, str]] = []
    gate, opener = os.pipe()  # the command starts once its PID is saved; the end of this process closes the pipe

    def started(pid: int, token: str) -> None:
        owned.append((pid, token))
        state["process"] = [pid, token]
        _save(group_id, state)
        os.write(opener, b"1")

    def kill(proc: Any) -> None:
        for pid, token in owned:
            with contextlib.suppress(OSError, RuntimeError):
                bridge_runtime._terminate_owned_process_group(pid, token)
        bridge_runtime._kill_process_group(proc)

    try:
        result = bridge_runtime._run_bounded_verifier([sys.executable, "-I", "-c", _GATE, str(gate), *argv], str(cwd), timeout, log, on_started=started,
                                                      kill=kill, should_stop=lambda: bool(stopped), pass_fds=(gate,))
    except OSError as exc:
        log.write_text(f"could not start: {exc}\n", encoding="utf-8")
        result = {"exit_code": None, "timed_out": False, "output": b"", "output_truncated": False}
    finally:
        os.close(gate)
        os.close(opener)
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


def _members(group_id: str) -> list[dict[str, Any]]:
    from . import bridge

    with bridge.open_store(readonly=True) as store:
        result = []
        for row in store_ops.members(store.db, group_id):
            mission = store.get_mission(row["mission_id"])
            task = store.db.execute("SELECT id FROM tasks WHERE mission_id=? ORDER BY ordinal DESC LIMIT 1", (row["mission_id"],)).fetchone()
            result.append({**mission, "position": row["position"], "task": store.get_task(int(task["id"]))})
    return result


def _changed_verifier(verifier: dict[str, Any], cwd: Path) -> tuple[list[str], str]:
    changed = bridge_verifier_guard.changed_verifier_files(verifier, cwd)
    content = [(name, bridge_verifier_guard._digest(cwd / name)) for name in changed]
    return changed, hashlib.sha256(json.dumps(content).encode()).hexdigest()


def _approval(mission: dict[str, Any], tree: Path, cwd: Path, changed: list[str], trial: str, token: str, again: str) -> str:
    """What to read before approving: the difference from the files that were recorded when the mission was created."""
    paths = list(changed[:10])
    for name in changed[:10]:  # the recorded hash is that of a link's target
        real = (cwd / name).resolve()
        if (cwd / name).is_symlink() and real.is_relative_to(tree.resolve()):
            paths.append(os.path.relpath(real, cwd.resolve()))
    base, where = str(mission["base_commit"])[:12], str(mission["cwd"])
    text = f"verifier files changed since the mission was created: {bridge_isolation.shown(', '.join(changed[:10]))}; the verifier was not run."
    if _git(where, "diff", "--quiet", base, trial, "--", *paths).returncode == 0:
        text += " Git has no difference to show for them (not tracked: made by --setup or ignored)."
    else:
        text += f" Read the changes:\n  git -C {shlex.quote(where)} diff {base} {trial[:12]} -- {shlex.join(paths)}"
    return text + f"\nTo run the verifier with them:\n  {again} --approve-verifier {token[:_TOKEN]}"


def _by_hand(mission: dict[str, Any], branch: str, again: str) -> str:
    """The commands that fix a member: merge the group branch into it, in its own worktree."""
    git = f"git -C {shlex.quote(str(mission['worktree_path']))}"
    return (f"To solve it in the member's worktree:\n  {git} merge --no-edit {branch}\n"
            f"edit the files, then:\n  {git} add -A && {git} commit -m {shlex.quote(f'Combine with {branch}')}\nthen:\n  {again}")


def _merge_one(group: dict[str, Any], repo: str, state: dict[str, Any], call: dict[str, Any], mission: dict[str, Any], head: str) -> None:
    again, branch, name = call["again"], state["branch"], f"{mission['position']}  {fmt.printable(mission['name'])}"
    log = _folder(group["id"]) / f"verify-{mission['position']}.log"
    relative = Path(mission["cwd"]).resolve().relative_to(Path(mission["worktree_path"]).resolve())
    setup = mission["config"].get("setup")
    if "tree" not in state:
        _make_tree(group["id"], repo, state)
    tree = Path(state["tree"])
    cwd = tree / relative

    def run_setup() -> None:
        _clean(tree, call["dirt"])
        before, ignored = _changes(tree), set(bridge_isolation.ignored(tree))
        log_path = _folder(group["id"]) / "setup.log"
        result = _run(group["id"], tree, state, [str(a) for a in setup["argv"]], cwd, float(setup["timeout_seconds"]), log_path, call["stopped"])
        if result["exit_code"] != 0 or result["timed_out"]:
            raise Stop(f"{name}: --setup failed in the group worktree · log: {log_path}\nfix the cause, then:\n  {again}", "setup-failed", 1)
        _out(tree, "reset", "-q", "--hard", "HEAD")
        _submodules(tree, None, name)
        call["dirt"] |= _changes(tree) - before
        call["setup_made"] |= set(bridge_isolation.ignored(tree)) - ignored
        call["setup_ended"] = time.time()

    _clean(tree, call["dirt"])
    _out(tree, "checkout", "-q", "-f", "--detach", state["verified"])
    if setup and not call["setup_ran"]:
        run_setup()
        call["setup_ran"] = True
    _submodules(tree, call["dirt"], name)
    done = _git(tree, "merge", "-q", "--no-ff", "--no-edit", "-m", f"Merge {mission['branch']} into {branch}", head)
    if call["stopped"]:
        raise KeyboardInterrupt
    earlier = state.get("merged", {}).get(mission["id"])
    if done.returncode != 0:
        conflicts = _git(tree, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
        if conflicts:
            note = ("\nIt was merged before and then rewritten; the group branch still has the earlier version."
                    if earlier and not _ancestor(repo, earlier, head) else "")
            raise Stop(f"{name}: merge conflict between {mission['branch']} and {branch} in "
                       f"{bridge_isolation.shown(', '.join(conflicts[:10]))}{note}\n" + _by_hand(mission, branch, again), "merge-conflict", 1)
        raise Stop(f"{name}: git could not commit the merge: {_said(done.stderr or done.stdout)}\n"
                   f"fix what git names (hook, signing, user.name and user.email), then:\n  {again}", "failed", 1)
    trial = _commit(tree, "HEAD")
    _clean(tree, call["dirt"])  # a hook must not leave files that differ from the commit
    _submodules(tree, call["dirt"], name)
    changed, token = _changed_verifier(mission["config"]["verifier"], cwd)
    approve = call["approve"]
    if changed and approve and len(approve) >= _TOKEN and token.startswith(approve):
        state["approved"] = [*state.get("approved", []), token]
        _save(group["id"], state)
    if changed and token not in state.get("approved", []):
        raise Stop(f"{name}: " + _approval(mission, tree, cwd, changed, trial, token, again), "verifier-failed", 1, held=True)
    for attempt in (1, 2):
        _drop_ignored(tree, call["setup_made"], call["setup_ended"])
        result = _verify(group["id"], tree, state, mission, mission["task"], cwd, log, call["stopped"])
        if _passed(result) or not setup or attempt == 2:
            break
        _drop_ignored(tree, call["setup_made"], call["setup_ended"])
        run_setup()  # the merge may need other dependencies than the commit it started from
    if not _passed(result):
        outcome = "timed out" if result["timed_out"] else f"exit status {result['exit_code']}"
        raise Stop(f"{name}: the verifier failed after merging {mission['branch']} ({outcome}); the merge is not kept · log: {log}\n"
                   + _by_hand(mission, branch, again), "verifier-failed", 1)
    old = state["verified"]
    state["previous"], state["verified"] = old, trial
    state["merged"] = {**state.get("merged", {}), mission["id"]: head}
    state.pop("merging", None)
    _save(group["id"], state, mission_id=mission["id"], event_kind="group-merged", data={"branch": branch, "sha": trial, "approved_files": changed[:10]})
    _out(repo, "update-ref", f"refs/heads/{branch}", trial, old)


def merge(group: dict[str, Any], approve: str | None, say: Any) -> None:
    """Merge every finished member that is not in the group branch yet; ``say`` gets one line at a time."""
    short = fmt.short_id(group["id"])
    again = f"llm-bridge group merge {short}"
    stopped: list[int] = []
    call: dict[str, Any] = {"again": again, "approve": approve, "stopped": stopped, "setup_ran": False, "dirt": set(), "setup_made": set(), "setup_ended": 0.0}
    with _locked(group["id"], again):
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
            if why == "no commit" and mission["id"] in (state or {}).get("merged", {}):
                why = "was merged before; the group branch still has the earlier version"
            if why:
                skipped.append(f"  {mission['position']}  {fmt.printable(mission['name'])}  skipped: {why}")
            else:
                ready.append((mission, head))
        if not ready and state is None:
            for line in skipped:
                say(line)
            raise Stop(f"no finished member to merge yet; wait for one, then merge:\n  llm-bridge wait --group {short} --any\n  {again}")
        previous_handlers = {sig: signal.signal(sig, lambda *_: stopped.append(1)) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            state, note = _prepare(group, repo, state, again, str(members[0].get("base_commit")) if members else "")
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
                state["merging"] = mission["id"]
                _save(group["id"], state, mission_id=mission["id"], event_kind="group-merge-started", data={"branch": state["branch"]})
                _merge_one(group, repo, state, call, mission, head)
                say(f"{name}  merged, verifier passed")
        except (KeyboardInterrupt, Stop, bridge_isolation.IsolationError) as exc:
            _not_merged(group["id"], state, "group-merge-held" if getattr(exc, "held", False) and not stopped else "group-merge-failed",
                        "interrupted" if stopped else getattr(exc, "code", "failed"))
            if stopped:
                raise Stop(f"interrupted · the group branch is at its last verified commit; continue with:\n  {again}", "failed", 130) from None
            raise
        finally:
            try:
                if state is not None:
                    _remove_tree(group["id"], repo, state)
            finally:
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)
    if _ancestor(repo, state["verified"], _into(group)):
        say(f"Everything merged is already in {group.get('origin_branch') or 'HEAD'}.\nNext  llm-bridge group delete {short}")
    else:
        say(f"Next  {merge_line(group, state['branch'])}")


def cleanup(group: dict[str, Any]) -> tuple[bool, str]:
    """After the last member was deleted: remove the group branch, unless it holds what the user's branch lacks."""
    state = saved(group)
    if state is None:
        return True, ""
    again = f"llm-bridge group delete {fmt.short_id(group['id'])}"
    branch = state["branch"]
    try:
        with _locked(group["id"], again):
            repo = _repo(group)
            _remove_tree(group["id"], repo, state)
            current = _commit(repo, f"refs/heads/{branch}")
            if current:
                _elsewhere(repo, branch, again)
                if not _ancestor(repo, current, _into(group)):
                    line = merge_line(group, branch)
                    first = f"Merge it first:\n  {line}\nor discard it" if line else "To discard it"
                    raise Stop(f"kept {branch}: it has commits that are not in {group.get('origin_branch') or 'HEAD'}.\n{first}:\n"
                               f"  git -C {shlex.quote(repo)} branch -D {branch}\nthen:\n  {again}")
                _out(repo, "update-ref", "-d", f"refs/heads/{branch}", current)
            shutil.rmtree(_folder(group["id"]), ignore_errors=True)
            (_folder(group["id"]).parent / f"{group['id']}.lock").unlink(missing_ok=True)
    except Stop as exc:
        return False, str(exc)
    return True, f"Removed the group branch {branch}."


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
        again = f"llm-bridge group merge {fmt.short_id(group['id'])}"
        if "llm-bridge group " not in str(exc):
            exc = Stop(f"{exc}\nafter fixing that:\n  {again}", exc.code, exc.status)
        if as_json:
            return int(bridge._fail(str(exc), exc.code, exc.status, True))
        from .bridge_help import error_text

        print(error_text(str(exc), exc.code), file=sys.stderr)  # not wrapped: the commands in it must stay whole
        return exc.status
    if as_json:
        print(json.dumps({"schema_version": 1, "group": {"id": group["id"]}, "ok": True, "lines": lines}, ensure_ascii=False, indent=2))
    return 0
