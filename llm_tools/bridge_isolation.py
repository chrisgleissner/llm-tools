"""Worktree isolation for missions (ORCH-001).

``mission create --isolate worktree`` runs the mission in its own git worktree, created under the
Bridge state directory on the branch ``bridge/<mission-slug>`` from the commit that is checked out
when the mission is created. The branch lives in the operator's repository, so the work comes back
with an ordinary ``git merge bridge/<slug>`` (or a pull request) from that repository.

All git calls go through ``git -C <dir>`` with a timeout and return plain values; nothing here
touches the database.
"""

from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterator

from .bridge_states import FINISHED_MISSION_STATUSES

ISOLATION_NONE = "none"
ISOLATION_WORKTREE = "worktree"
ISOLATION_CHOICES = (ISOLATION_NONE, ISOLATION_WORKTREE)
BRANCH_PREFIX = "bridge/"
# Dependency and cache folders: when git ignores one, it never keeps a worktree, whoever wrote into it. Nothing else belongs here.
DISPOSABLE_FOLDERS = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox"})
_GIT_TIMEOUT_SECONDS = 30


class IsolationError(ValueError):
    """The mission cannot be isolated; the message says why and what to do."""


def _git(directory: str | Path, *args: str, pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", "-C", str(directory), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8", errors="surrogateescape", timeout=_GIT_TIMEOUT_SECONDS, check=False, pass_fds=pass_fds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IsolationError(f"git could not run in {directory}: {exc}") from exc


def ignored(worktree: str | Path) -> dict[str, list[int] | None]:
    """The git-ignored paths: ``None`` for a folder an ignore rule matches, ``[size, mtime_ns]`` for a file.

    ``matching`` names ``pkg/__pycache__/`` itself; the default mode would collapse it to ``pkg/``.
    """
    status = _git(worktree, "status", "--porcelain", "--ignored=matching", "--untracked-files=normal", "-z")
    if status.returncode != 0:
        raise IsolationError(f"git status failed in the worktree: {status.stderr.strip()}")
    found: dict[str, list[int] | None] = {}
    for entry in status.stdout.split("\0"):
        if entry.startswith("!! "):
            path = Path(worktree) / entry[3:]
            stat = None if entry.endswith("/") else path.lstat()
            found[entry[3:]] = None if stat is None else [stat.st_size, stat.st_mtime_ns]
    return found


def shown(text: str) -> str:
    """A file name or git message fit to print: control characters and undecodable bytes are escaped."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def stored(path: str) -> str:
    """A path as a string that any JSON writer and the database accept; ``_loaded`` gives the path back."""
    return os.fsencode(path).decode("latin-1")


def _loaded(key: str) -> str:
    return os.fsdecode(key.encode("latin-1"))


def _disposable(entry: str) -> bool:
    """Whether the ignored path (a folder ends in ``/``) is or lies in a dependency or cache folder."""
    return not DISPOSABLE_FOLDERS.isdisjoint(entry.split("/")[:-1])


def newer(folder: Path, ended: float) -> Iterator[str]:
    """The files in a folder that ``--setup`` made whose inode changed after that run; ctime, because copies keep an old mtime."""
    for root, folders, files in os.walk(folder):
        links = [name for name in folders if os.path.islink(os.path.join(root, name))]
        folders[:] = [name for name in folders if name not in DISPOSABLE_FOLDERS]
        for name in sorted((*files, *links)):  # the folder order differs between file systems
            if os.lstat(os.path.join(root, name)).st_ctime > ended:
                yield os.path.relpath(os.path.join(root, name), folder)


def mission_slug(name: str) -> str:
    """A lower-case branch-safe form of the mission name (at most 40 characters)."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")
    return slug or "mission"


def branch_name(name: str, mission_id: str) -> str:
    """``bridge/<slug>-<first 8 characters of the mission id>``; the id suffix keeps two missions with one name apart."""
    return f"{BRANCH_PREFIX}{mission_slug(name)}-{mission_id[:8]}"


def worktrees_root(state_dir: Path) -> Path:
    return state_dir / "worktrees"


def source_facts(origin_cwd: str | Path, in_place: str = "omit --isolate") -> tuple[Path, Path, str]:
    """``(folder, repository root, HEAD commit)``; raises ``IsolationError`` when a worktree could not be made from it."""
    origin = Path(origin_cwd).expanduser().resolve(strict=True)
    top = _git(origin, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise IsolationError(f"cannot isolate {origin}: it is not inside a git repository; {f'{in_place} or ' if in_place else ''}run git init first")
    root = Path(top.stdout.strip()).resolve()
    head = _git(root, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        raise IsolationError(f"cannot isolate {root}: the repository has no commit yet; commit first{f' or {in_place}' if in_place else ''}")
    dirty = _git(root, "status", "--porcelain")
    if dirty.returncode != 0:
        raise IsolationError(f"cannot read the git status of {root}: {dirty.stderr.strip()}")
    if dirty.stdout.strip():
        raise IsolationError(f"cannot isolate {root}: the working tree has uncommitted changes, which the worktree would not contain; commit or stash them{f', or {in_place}' if in_place else ''}")
    return origin, root, head.stdout.strip()


def prepare(origin_cwd: str | Path, *, mission_id: str, name: str, state_dir: Path, intent: int | None = None) -> dict[str, Any]:
    """Create the worktree and branch for a new mission and return its facts.

    Refuses a folder that is not in a git repository, a repository without a commit, and a working
    tree with uncommitted or untracked changes (they would not be in the worktree). The returned
    ``cwd`` is the folder the providers work in: the worktree root, or the same sub-folder of it when
    ``origin_cwd`` is below the repository root.
    """
    origin, root, base = source_facts(origin_cwd)
    current = _git(root, "symbolic-ref", "--short", "-q", "HEAD")
    origin_branch = current.stdout.strip() if current.returncode == 0 else ""
    branch = branch_name(name, mission_id)
    path = worktrees_root(state_dir) / mission_id
    if path.exists():
        raise IsolationError(f"cannot isolate: {path} already exists")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if intent is not None:  # recorded first, so a killed process leaves something `discard_leftovers` can act on
        os.write(intent, json.dumps({"origin": str(root), "branch": branch, "base": base, "path": str(path)}).encode())
        os.fsync(intent)
    try:
        made = _git(root, "worktree", "add", "-b", branch, str(path), base, pass_fds=() if intent is None else (intent,))
        if made.returncode != 0:
            raise IsolationError(f"git could not create the worktree: {made.stderr.strip() or made.stdout.strip()}")
        try:
            relative = origin.relative_to(root)
        except ValueError:
            relative = Path(".")
        effective = (path / relative).resolve()
    except BaseException:
        discard(root, path, branch)  # a timeout or a failing post-checkout hook may leave the directory and the branch behind
        raise
    return {"isolation": ISOLATION_WORKTREE, "origin_cwd": str(origin), "branch": branch, "base_commit": base, "origin_branch": origin_branch or None,
            "worktree_path": str(path), "cwd": str(effective)}


def discard(origin_cwd: str | Path, worktree: str | Path, branch: str) -> None:
    """Undo ``prepare`` after a later step failed; never raises."""
    try:
        _git(origin_cwd, "worktree", "remove", "--force", str(worktree))
        _git(origin_cwd, "branch", "-D", branch)
    except IsolationError:
        pass
    shutil.rmtree(worktree, ignore_errors=True)


@contextlib.contextmanager
def creating(state_dir: Path, mission_id: str) -> Iterator[int]:
    """The record of a worktree that has no mission yet, locked while this process (or its ``git``) makes it.

    It is removed when the block succeeds, or fails and leaves neither the worktree nor the branch.
    """
    marker = worktrees_root(state_dir) / f"{mission_id}.intent"
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = os.open(marker, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield handle
        except BaseException:
            facts = _intent(marker)
            if not facts or not (Path(facts["path"]).exists() or _tip(facts["origin"], facts["branch"])):
                marker.unlink(missing_ok=True)
            raise
        marker.unlink(missing_ok=True)
    finally:
        os.close(handle)


def _intent(marker: Path) -> dict[str, str] | None:
    try:
        facts = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None  # written before `git worktree add`, so an unreadable record made nothing
    return facts if isinstance(facts, dict) and {"origin", "branch", "base", "path"} <= facts.keys() else None


def _tip(origin: str, branch: str) -> str:
    return _git(origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()


def _remove_leftover(facts: dict[str, str]) -> str | None:
    """Remove what an interrupted create made; git itself refuses changed and untracked files. Returns why it was kept."""
    origin, path, branch, base = facts["origin"], Path(facts["path"]), facts["branch"], facts["base"]
    checkout = (path / ".git").exists()
    heads = [_tip(origin, branch), _git(path, "rev-parse", "--verify", "--quiet", "HEAD").stdout.strip() if checkout else ""]
    if any(head and head != base for head in heads):
        return "it has commits of its own"
    own = _git(path, "status", "--porcelain", "--ignored").stdout.splitlines() if checkout else []
    if own:
        return f"it holds changed, untracked or ignored files ({', '.join(line[3:] for line in own[:5])})"
    _git(origin, "worktree", "unlock", str(path))  # an interrupted `worktree add` leaves it locked
    removed = _git(origin, "worktree", "remove", str(path))  # this one only, never `prune`: an absent folder may be the user's
    if removed.returncode != 0 and path.exists():
        return removed.stderr.strip()
    if _tip(origin, branch) and _git(origin, "branch", "-D", branch).returncode != 0:
        return f"git could not delete branch {branch}"
    return None


def discard_leftovers(state_dir: Path, prefix: str, exists: Callable[[str], bool]) -> list[tuple[str, str | None]]:
    """Remove what a killed ``mission create`` or ``group create`` left: ``(mission id, why it was kept or None)``.

    Something kept is reported once, and again only when ``prefix`` names it.
    """
    found: list[tuple[str, str | None]] = []
    for marker in sorted(worktrees_root(state_dir).glob(f"{glob.escape(prefix)}*.intent")):
        with marker.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # still being created
            facts = _intent(marker)
            if facts is None or exists(marker.stem):
                marker.unlink(missing_ok=True)
                continue
            try:
                reason = _remove_leftover(facts)
            except IsolationError as exc:
                reason = str(exc)
            if reason is None:
                marker.unlink(missing_ok=True)
            elif facts.get("told") and not prefix:
                continue
            else:
                marker.write_text(json.dumps({**facts, "told": True}), encoding="utf-8")
                git = f"git -C {shlex.quote(facts['origin'])}"
                reason = (f"kept what an interrupted create left, worktree {facts['path']} and branch {facts['branch']}: {reason}; discard it with: "
                          f"{git} worktree remove -f -f {shlex.quote(facts['path'])}; {git} branch -D {facts['branch']}")
            found.append((marker.stem, reason))
    return found


def unmerged_reason(mission: dict[str, Any]) -> str | None:
    """Why deleting the mission's worktree would lose work or cannot be shown safe; ``None`` when it is clean and merged.

    The worktree must have no uncommitted changes (``git status --porcelain``: untracked files that are not
    git-ignored count, ignored ones do not), and the branch must be an ancestor of the branch the mission was created
    from (``origin_branch``; the repository's checked-out commit when that was a detached HEAD).
    """
    path = Path(str(mission.get("worktree_path") or ""))
    branch = str(mission.get("branch") or "")
    origin = str(mission.get("origin_cwd") or "")
    if not origin or not Path(origin).is_dir():
        return f"the source repository {origin or '(unknown)'} is not available to check for unmerged work"
    target = str(mission.get("origin_branch") or "")
    try:
        if path.is_dir():
            state = _git(path, "status", "--porcelain")
            if state.returncode != 0:
                return f"git status failed in the worktree: {state.stderr.strip()}"
            if state.stdout.strip():
                return "the worktree has uncommitted changes"
            made = {_loaded(key): value for key, value in ((mission.get("config") or {}).get("setup_paths") or {}).items()}
            names = []
            for name, signature in ignored(path).items():
                if _disposable(name):
                    continue
                if signature is not None:
                    if made.get(name) != signature:
                        names.append(name + (" (changed since --setup)" if name in made else ""))
                elif name not in made:
                    if any(newer(path / name, 0)):  # an empty folder holds nothing to lose
                        names.append(name)
                elif late := next(newer(path / name, made[name]), None):  # a folder is recorded with the end of the run that made it
                    names.append(f"{name}{late} (added or changed since --setup)")
            if names:
                listed = shown(", ".join(names[:5])) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
                return f"the worktree holds git-ignored files that deleting it would lose ({listed})"
        into = f"refs/heads/{target}" if target else "HEAD"
        if target and _git(origin, "rev-parse", "--verify", "--quiet", into).returncode != 0:
            return f"branch {target}, which the mission was created from, no longer exists, so merging cannot be checked"
        if path.is_dir():
            head = _git(path, "rev-parse", "HEAD")
            if head.returncode != 0 or _git(origin, "merge-base", "--is-ancestor", head.stdout.strip(), into).returncode != 0:
                return f"the worktree's HEAD ({head.stdout.strip()[:10] or 'unreadable'}) has commits that are not merged into {target or 'the checked-out commit'}"
        if _git(origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
            return None  # the branch is already gone; nothing is left to lose
        if _git(origin, "merge-base", "--is-ancestor", f"refs/heads/{branch}", into).returncode != 0:
            return f"branch {branch} has commits that are not merged into {target or 'the checked-out commit'}"
    except (IsolationError, OSError, ValueError) as exc:
        return shown(str(exc))
    return None


def removal_preview(mission: dict[str, Any]) -> str:
    """What deleting an isolated mission does with its worktree and branch, for the question before it."""
    path, branch = mission.get("worktree_path"), mission.get("branch")
    reason = unmerged_reason(mission)
    if reason:
        return f"Keeps worktree {path} and branch {branch}: {reason}"
    return f"Removes worktree {path} and branch {branch}{_with_setup_files(mission)}"


def _with_setup_files(mission: dict[str, Any]) -> str:
    """The ignored paths that go with a removable worktree."""
    path = Path(str(mission.get("worktree_path") or ""))
    made = (mission.get("config") or {}).get("setup_paths") or {}
    names = [shown(name) + (" and everything in it" if _disposable(name) else " (unchanged since --setup)")
             for name in (ignored(path) if path.is_dir() else []) if _disposable(name) or stored(name) in made]
    return f", also removing the git-ignored {', '.join(names)}" if names else ""


def stays_uncommitted(mission: dict[str, Any]) -> bool:
    """Whether Bridge leaves the work of this isolated mission uncommitted: the default, unless ``--commit per-task`` was given."""
    return mission.get("isolation") == "worktree" and (mission.get("config") or {}).get("commit") != "per-task"


def is_uncommitted(mission: dict[str, Any]) -> bool:
    """Whether the worktree holds uncommitted work now; unknown counts as no, and so does the worktree of a running provider."""
    path = str(mission.get("worktree_path") or "")
    if str(mission.get("status")) in {"RUNNING", "STOPPING"} or not path or not Path(path).is_dir():
        return False
    try:
        state = _git(path, "status", "--porcelain")
    except IsolationError:
        return False
    return state.returncode == 0 and bool(state.stdout.strip())


def merge_command(mission: dict[str, Any], commit: bool) -> str:
    """The shell line that brings an isolated mission's work into its source repository, run from any folder.

    Uncommitted work is not on the branch, and merging the branch alone would report "Already up to date",
    so with ``commit`` the line commits it first.
    """
    merge = f"git -C {shlex.quote(str(mission.get('origin_cwd') or '.'))} merge {shlex.quote(str(mission.get('branch') or ''))}"
    if not commit:
        return merge
    worktree, title = shlex.quote(str(mission.get("worktree_path") or "")), shlex.quote(" ".join(str(mission.get("name") or "Bridge mission").split()))
    return f"git -C {worktree} add -A && git -C {worktree} commit -m {title} && {merge}"


def bring_in(mission: dict[str, Any]) -> str:
    """``commit and merge it with: COMMAND`` when the worktree holds uncommitted work, else an empty string."""
    return f"commit and merge it with: {merge_command(mission, True)}" if is_uncommitted(mission) else ""


def back_text(mission: dict[str, Any]) -> str:
    """Where the work of an isolated mission is and the one command that brings it back."""
    done = "" if str(mission.get("status")) in FINISHED_MISSION_STATUSES else "when it is done, "
    now = bring_in(mission)
    if now:
        return f"the work is uncommitted in the worktree; {done}{now}"
    if done and stays_uncommitted(mission):
        return f"Bridge leaves the work uncommitted in the worktree; {done}commit and merge it with: {merge_command(mission, True)}"
    return f"{done}merge it back with: {merge_command(mission, False)}"


def release(mission: dict[str, Any]) -> dict[str, Any]:
    """Remove a deleted mission's worktree and branch when ``unmerged_reason`` finds nothing to lose; otherwise keep them.

    The result has ``removed`` (bool), ``path``, ``branch`` and a ``reason`` when kept.
    """
    path = Path(str(mission.get("worktree_path") or ""))
    branch = str(mission.get("branch") or "")
    origin = str(mission.get("origin_cwd") or "")
    result: dict[str, Any] = {"removed": False, "path": str(path), "branch": branch}
    reason = unmerged_reason(mission)
    result["uncommitted"] = is_uncommitted(mission)
    result["merge_command"] = merge_command(mission, result["uncommitted"])
    if reason:
        result["reason"] = reason
        return result
    try:
        result["with"] = _with_setup_files(mission)
        gone = _git(origin, "worktree", "remove", str(path))  # this one only, also when the folder is gone; never `prune`
        if gone.returncode != 0 and path.is_dir():
            result["reason"] = f"git could not remove the worktree: {gone.stderr.strip()}"
            return result
        _git(origin, "branch", "-D", branch)  # unmerged_reason showed the branch holds nothing the origin branch lacks
    except (IsolationError, OSError, ValueError) as exc:
        result["reason"] = shown(str(exc))
        return result
    result["removed"] = True
    del result["merge_command"], result["uncommitted"]
    return result
