"""``llm-bridge group merge`` on real git repositories (T13 to T16). Members are finished by committing in their
worktrees and setting the mission status; one test runs fake providers end to end. Crash tests use a real ``SIGKILL``."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llm_tools.bridge_store import BridgeStore, store_path

from .conftest import scaled, wait_for
from .test_bridge_groups import ROOT, _create, _git, _run, _status, world  # noqa: F401  (fixture)

VERIFY = """#!/bin/sh
# fails while bad.txt is in the folder; $T/sleep makes it hang once, $T/dirty makes it change files
T={tmp}
echo run >> $T/runs
if [ -e $T/sleep ]; then rm $T/sleep; echo $$ > $T/pid; sleep 60; fi
if [ -e $T/dirty ]; then echo changed >> README.md; echo junk > junk.txt; fi
test ! -e bad.txt
"""


@pytest.fixture()
def group(world, capsys):  # noqa: F811
    check = world.tmp / "check"
    check.write_text(VERIFY.format(tmp=world.tmp), encoding="utf-8")
    check.chmod(0o755)

    def make(*extra: str, verifier: str = str(check)) -> dict:
        code, out, err = _run(capsys, "group", "create", "--file", str(world.plan), "--verifier", verifier,
                              "--command-template", str(world.provider), "--json", *extra)
        assert code == 0, err + out
        value = json.loads(out)
        world.id = value["group"]["id"]
        world.members = value["members"]
        with BridgeStore(store_path()) as store:
            world.trees = [Path(store.get_mission(m["mission"])["worktree_path"]) for m in world.members]
        return value

    world.make = make
    world.cli = lambda *argv: _run(capsys, *argv)
    world.merge = lambda *argv: _run(capsys, "group", "merge", world.id, *argv)
    return world


def _finish(world, index: int, **files: str) -> None:  # noqa: F811
    tree = world.trees[index]
    for name, text in files.items():
        (tree / name.replace("_", ".")).write_text(text, encoding="utf-8")
    if files:
        _git(tree, "add", "-A")
        _git(tree, "commit", "-q", "-m", f"member {index}")
    with BridgeStore(store_path()) as store:
        store.db.execute("UPDATE missions SET status='COMPLETED' WHERE id=?", (world.members[index]["mission"],))
        store.db.commit()


def _branch(world) -> str:  # noqa: F811
    return _git(world.repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/bridge/*-{world.id[:8]}")


def _in_branch(world) -> list[str]:  # noqa: F811
    return _git(world.repo, "ls-tree", "--name-only", _branch(world)).split()


def _group_tree(world) -> Path:  # noqa: F811
    from llm_tools.bridge_store import default_state_dir

    return default_state_dir() / "worktrees" / f"group-{world.id}"


def _checkout(world) -> tuple:  # noqa: F811
    return (_git(world.repo, "rev-parse", "HEAD"), _git(world.repo, "symbolic-ref", "HEAD"), _git(world.repo, "status", "--porcelain"),
            _git(world.repo, "stash", "list"), (world.repo / ".git" / "index").read_bytes())


def _typed(world, line: str) -> subprocess.CompletedProcess:  # noqa: F811
    shim = world.tmp / "bin" / "llm-bridge"
    if not shim.exists():
        shim.parent.mkdir(exist_ok=True)
        shim.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(ROOT / "llm-bridge"))} "$@"\n')
        shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}", "GIT_EDITOR": "false"}
    return subprocess.run(line, shell=True, cwd=world.repo, env=env, capture_output=True, text=True)


def _commands(text: str) -> list[str]:
    """Every command the output prints, each on its own line after two spaces or ``Next``."""
    return [m[1] for m in (re.match(r"(?:  |Next  )((?:git|llm-bridge) .*)$", line) for line in text.splitlines()) if m]


def _type(world, line: str) -> subprocess.CompletedProcess:  # noqa: F811
    done = _typed(world, line)
    assert done.returncode == 0, f"{line}\n{done.stdout}{done.stderr}"
    return done


def test_t13_conflict_is_reported_and_the_printed_commands_solve_it(group) -> None:
    group.make()
    _finish(group, 0, README_md="alpha\n")
    _finish(group, 1, README_md="beta\n")
    _finish(group, 2, c_txt="c\n")
    members = [_git(tree, "rev-parse", "HEAD") for tree in group.trees]
    code, out, err = group.merge()
    assert code == 1 and "README.md" in out + err and "beta" in out + err, out + err
    assert "c.txt" not in _in_branch(group)  # later members are not tried
    assert not _group_tree(group).exists()
    assert [_git(tree, "rev-parse", "HEAD") for tree in group.trees] == members
    solve, commit, again = _commands(out + err)
    assert _typed(group, solve).returncode != 0  # the merge in the member's worktree stops at the conflict
    (group.trees[1] / "README.md").write_text("alpha and beta\n", encoding="utf-8")
    _type(group, commit)
    _type(group, again)
    assert "c.txt" in _in_branch(group)


def test_t14_a_failed_verifier_leaves_the_group_branch_at_the_verified_commit(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a\n")
    _finish(group, 1, bad_txt="x\n")
    _finish(group, 2, c_txt="c\n")
    code, out, err = group.merge()
    assert code == 1 and "beta" in out + err and "log:" in out + err, out + err
    assert "a.txt" in _in_branch(group) and "bad.txt" not in _in_branch(group) and "c.txt" not in _in_branch(group)
    assert not _group_tree(group).exists()
    merge, commit, again = _commands(out + err)
    _type(group, merge)
    (group.trees[1] / "bad.txt").unlink()
    _type(group, commit)
    _type(group, again)
    assert {"b.txt", "bad.txt"} & set(_in_branch(group)) == set() and "c.txt" in _in_branch(group)


def test_t16_a_dirty_checkout_on_another_branch_is_not_changed(group) -> None:
    group.make()
    for index, name in enumerate("abc"):
        _finish(group, index, **{f"{name}_txt": name})
    _git(group.repo, "switch", "-q", "-c", "other")
    (group.repo / "README.md").write_text("stashed\n", encoding="utf-8")
    _git(group.repo, "stash", "push", "-q")
    (group.repo / "README.md").write_text("mine\n", encoding="utf-8")
    (group.repo / "untracked.txt").write_text("mine\n", encoding="utf-8")
    before = _checkout(group)
    code, out, err = group.merge()
    assert code == 0, out + err
    assert _checkout(group) == before


@pytest.mark.parametrize("sleeping", ["verifier", "setup"])
def test_t15_sigkill_during_a_run_and_the_next_call_repeats_the_member(group, sleeping) -> None:
    extra = () if sleeping == "verifier" else ("--setup", f"sh -c 'test -e {group.tmp}/sleep && {{ rm {group.tmp}/sleep; echo $$ > {group.tmp}/pid; sleep 60; }}; true'")
    group.make(*extra)
    for index, name in enumerate("abc"):
        _finish(group, index, **{f"{name}_txt": name})
    (group.tmp / "sleep").touch()
    process = subprocess.Popen([sys.executable, str(ROOT / "llm-bridge"), "group", "merge", group.id], cwd=group.repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for(lambda: (group.tmp / "pid").exists() and (group.tmp / "pid").read_text().strip(), scaled(60), 0.05, "the run")
    child = int((group.tmp / "pid").read_text())
    process.send_signal(signal.SIGKILL)
    process.wait()
    code, out, err = group.merge()
    assert code == 0, out + err
    assert {"a.txt", "b.txt", "c.txt"} <= set(_in_branch(group))
    assert not Path(f"/proc/{child}/stat").exists() or Path(f"/proc/{child}/stat").read_text().split()[2] == "Z"


def test_a_command_does_not_run_before_its_pid_is_saved(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    script = f"""
import os, signal, sys, time
from llm_tools import bridge_group_merge as m
from llm_tools.bridge import main
real = m._save
def save(group_id, state, **event):
    if "process" in state:
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGKILL)
    real(group_id, state, **event)
m._save = save
main(["group", "merge", {group.id!r}])
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=group.repo, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True)
    assert done.returncode == -signal.SIGKILL, done
    time.sleep(0.5)
    assert not (group.tmp / "runs").exists()
    assert group.merge()[0] == 0 and (group.tmp / "runs").read_text().split() == ["run"]


def test_the_verifier_of_a_merge_starts_with_default_signals(group) -> None:
    """Python ignores SIGPIPE and SIGXFSZ; a verifier that inherits this can write into a closed pipe for ever."""
    seen, check = group.tmp / "ignored", group.tmp / "signals"
    check.write_text(f"#!/bin/sh\ngrep SigIgn /proc/self/status > {seen}\n", encoding="utf-8")
    check.chmod(0o755)
    group.make(verifier=str(check))
    _finish(group, 0, a_txt="a")
    code, out, err = group.merge()
    assert code == 0, out + err
    ignored = int(seen.read_text().split()[1], 16)
    assert not ignored & (1 << (signal.SIGPIPE - 1) | 1 << (signal.SIGXFSZ - 1))


def test_sigkill_right_after_the_merge_and_before_the_state_is_saved(group) -> None:
    group.make()
    for index, name in enumerate("abc"):
        _finish(group, index, **{f"{name}_txt": name})
    for point in ("merged", "verified"):
        script = f"""
import os, signal, sys
from llm_tools import bridge_group_merge as m
from llm_tools.bridge import main
real = m._save
def save(group_id, state, **event):
    if {point!r} == "merged" and state.get("merged"): os.kill(os.getpid(), signal.SIGKILL)
    real(group_id, state, **event)
    if {point!r} == "verified" and state["verified"] != state["previous"]: os.kill(os.getpid(), signal.SIGKILL)
m._save = save
sys.exit(main(["group", "merge", {group.id!r}]))
"""
        done = subprocess.run([sys.executable, "-c", script], cwd=group.repo, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True)
        assert done.returncode == -signal.SIGKILL, done
    code, out, err = group.merge()
    assert code == 0, out + err
    assert {"a.txt", "b.txt", "c.txt"} <= set(_in_branch(group))
    assert _git(group.repo, "rev-list", "--count", "--merges", f"main..{_branch(group)}") == "3"


def test_ctrl_c_ends_the_verifier_and_keeps_the_verified_commit(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    (group.tmp / "sleep").touch()
    process = subprocess.Popen([sys.executable, str(ROOT / "llm-bridge"), "group", "merge", group.id], cwd=group.repo,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    wait_for(lambda: (group.tmp / "pid").exists() and (group.tmp / "pid").read_text().strip(), scaled(60), 0.05, "the verifier")
    busy = group.merge()
    assert busy[0] == 4 and "already running" in busy[1] + busy[2]
    process.send_signal(signal.SIGINT)
    out, err = process.communicate(timeout=scaled(30))
    assert process.returncode == 130 and f"llm-bridge group merge {group.id[:8]}" in out + err, out + err
    assert "a.txt" not in _in_branch(group) and not _group_tree(group).exists()
    assert group.merge()[0] == 0 and "a.txt" in _in_branch(group)


def test_a_commit_of_a_person_on_the_group_branch_is_refused_and_named(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    hand = group.tmp / "by hand"
    _git(group.repo, "worktree", "add", "-q", str(hand), _branch(group))
    (hand / "mine.txt").write_text("mine", encoding="utf-8")
    _git(hand, "add", "-A")
    _git(hand, "commit", "-q", "-m", "by hand")
    mine = _git(hand, "rev-parse", "HEAD")
    _git(group.repo, "worktree", "remove", str(hand))
    _finish(group, 1, b_txt="b")
    code, out, err = group.merge()
    assert code == 4 and "by hand" in out + err and _git(group.repo, "rev-parse", _branch(group)) == mine, out + err
    for line in _commands(out + err):
        _type(group, line)
    assert "b.txt" in _in_branch(group) and _git(group.repo, "branch", "--contains", mine) != ""


def test_a_checked_out_group_branch_is_refused(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    _git(group.repo, "switch", "-q", _branch(group))
    _finish(group, 1, b_txt="b")
    before = _checkout(group)
    code, out, err = group.merge()
    assert code == 4 and "checked out" in out + err and _checkout(group) == before, out + err
    for line in _commands(out + err):
        _type(group, line)
    assert "b.txt" in _in_branch(group)


def test_a_sigkill_after_the_users_branch_moved_on_is_continued(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    _git(group.repo, "merge", "-q", "--no-edit", _branch(group))
    (group.repo / "later.txt").write_text("later", encoding="utf-8")
    _git(group.repo, "add", "later.txt")
    _git(group.repo, "commit", "-q", "-m", "later")
    _finish(group, 1, b_txt="b")
    _killed(group, "real = m._out\ndef out(d, *a):\n    if a[0] == 'update-ref': os.kill(os.getpid(), signal.SIGKILL)\n    return real(d, *a)\nm._out = out")
    code, out, err = group.merge()
    assert code == 0 and "b.txt" in _in_branch(group), out + err


def _killed(world, patch: str) -> None:  # noqa: F811
    script = f"import os, signal, sys\nfrom llm_tools import bridge_group_merge as m\nfrom llm_tools.bridge import main\n{patch}\nsys.exit(main(['group', 'merge', {world.id!r}]))"
    done = subprocess.run([sys.executable, "-c", script], cwd=world.repo, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True)
    assert done.returncode == -signal.SIGKILL, done


def test_sigkill_right_after_the_branch_moved(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 1, b_txt="b")
    _killed(group, "real = m._out\ndef out(d, *a):\n    value = real(d, *a)\n    if a[0] == 'update-ref' and a[-1] != '': os.kill(os.getpid(), signal.SIGKILL)\n    return value\nm._out = out")
    code, out, err = group.merge()
    assert code == 0 and {"a.txt", "b.txt"} <= set(_in_branch(group)), out + err


def test_g1_other_absent_worktrees_of_the_user_stay_registered(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 1)
    _finish(group, 2)
    disk = group.tmp / "unplugged"
    _git(group.repo, "worktree", "add", "-q", "--detach", str(disk))
    (disk / "only.txt").write_text("only here", encoding="utf-8")
    _git(disk, "add", "-A")
    _git(disk, "commit", "-q", "-m", "only here")
    disk.rename(group.tmp / "away")
    listed = lambda: str(disk) in _git(group.repo, "worktree", "list", "--porcelain")
    assert group.merge()[0] == 0 and listed()
    _git(group.repo, "merge", "-q", "--no-edit", _branch(group))
    assert group.cli("group", "delete", group.id, "--yes")[0] == 0 and listed()
    (group.tmp / "away").rename(disk)
    assert _git(disk, "log", "-1", "--format=%s") == "only here"


def test_g1_mission_delete_of_a_vanished_worktree_keeps_the_others(group) -> None:
    group.make()
    disk = group.tmp / "unplugged"
    _git(group.repo, "worktree", "add", "-q", "--detach", str(disk))
    disk.rename(group.tmp / "away")
    shutil.rmtree(group.trees[0])
    assert group.cli("mission", "delete", group.members[0]["mission"], "--yes")[0] == 0
    assert str(disk) in _git(group.repo, "worktree", "list", "--porcelain")
    assert str(group.trees[0]) not in _git(group.repo, "worktree", "list", "--porcelain")


def _submodule(world) -> Path:  # noqa: F811
    library = world.tmp / "library"
    library.mkdir()
    _git(library, "init", "-q", "-b", "main")
    (library / "version").write_text("1", encoding="utf-8")
    _git(library, "add", "-A")
    _git(library, "commit", "-q", "-m", "v1")
    _git(world.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
    _git(world.repo, "commit", "-q", "-m", "lib")
    (library / "version").write_text("2", encoding="utf-8")
    _git(library, "commit", "-q", "-am", "v2")
    return library


@pytest.mark.parametrize("wanted", ["1", "2"])
def test_g3_the_verifier_sees_the_merged_submodule(group, wanted) -> None:
    library = _submodule(group)
    group.make("--setup", "git -c protocol.file.allow=always submodule update -q --init", verifier=f"grep -qx {wanted} lib/version")
    tree = group.trees[0]
    _git(tree, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    _git(tree / "lib", "checkout", "-q", _git(library, "rev-parse", "HEAD"))
    _git(tree, "commit", "-q", "-am", "lib v2")
    _finish(group, 0)
    _finish(group, 1, b_txt="b")
    code, out, err = group.merge()
    assert code == (0 if wanted == "2" else 1), out + err
    assert ("2\trefs" not in out) and _git(group.repo, "ls-tree", _branch(group), "lib").split()[2] == (
        _git(library, "rev-parse", "HEAD") if wanted == "2" else _git(group.repo, "ls-tree", "main", "lib").split()[2])
    assert not _group_tree(group).exists()


def test_g4_the_diff_to_approve_is_never_empty(group) -> None:
    sub = group.repo / "sub"
    sub.mkdir()
    (sub / "check.sh").write_text("true\n", encoding="utf-8")
    _git(group.repo, "add", "-A")
    _git(group.repo, "commit", "-q", "-m", "check")
    os.chdir(sub)
    group.make(verifier="sh check.sh")
    os.chdir(group.repo)
    (sub / "check.sh").write_text("true # changed on main\n", encoding="utf-8")
    _git(group.repo, "commit", "-q", "-am", "changed")
    _finish(group, 0, a_txt="a")
    code, out, err = group.merge()
    diff, approve = _commands(out + err)
    assert code == 1 and "changed on main" in _type(group, diff).stdout, out + err
    token = approve.split()[-1]
    assert len(token) == 16 and group.merge("--approve-verifier", token[:15])[0] == 1
    _type(group, approve)
    with BridgeStore(store_path()) as store:
        saved = json.loads(store.db.execute("SELECT merge_json FROM mission_groups").fetchone()[0])
    assert len(saved["approved"][0]) == 64


def test_g5_an_ignored_result_of_one_run_does_not_pass_the_next(group) -> None:
    (group.repo / ".gitignore").write_text("out/\n", encoding="utf-8")
    _git(group.repo, "add", "-A")
    _git(group.repo, "commit", "-q", "-m", "ignore")
    group.make(verifier="sh -c 'test ! -e bad.txt && mkdir -p out && touch out/ok; test -e out/ok'")
    _finish(group, 0, a_txt="a")
    _finish(group, 1, bad_txt="x")
    assert group.merge()[0] == 1 and "bad.txt" not in _in_branch(group)


def test_h2_a_result_inside_a_folder_of_setup_does_not_pass_the_next(group) -> None:
    (group.repo / ".gitignore").write_text("out/\n", encoding="utf-8")
    _git(group.repo, "add", "-A")
    _git(group.repo, "commit", "-q", "-m", "ignore")
    group.make("--setup", "sh -c 'mkdir -p out/node_modules && touch out/tool'", verifier="sh -c 'test -e out/tool || exit 1; test ! -e bad.txt && touch out/ok out/node_modules/cache; test -e out/ok && test -e out/node_modules/cache'")
    _finish(group, 0, a_txt="a")
    _finish(group, 1, bad_txt="x")
    code, out, err = group.merge()
    assert code == 1 and "bad.txt" not in _in_branch(group) and "a.txt" in _in_branch(group), out + err


def test_a_failed_verifier_runs_setup_once_more(group) -> None:
    (group.repo / "deps.txt").write_text("old\n", encoding="utf-8")
    (group.repo / ".gitignore").write_text("installed\n", encoding="utf-8")
    _git(group.repo, "add", "-A")
    _git(group.repo, "commit", "-q", "-m", "deps")
    group.make("--setup", "cp deps.txt installed", verifier="cmp deps.txt installed")
    _finish(group, 0, deps_txt="new\n")
    _finish(group, 1, b_txt="b")
    code, out, err = group.merge()
    assert code == 0 and "b.txt" in _in_branch(group), out + err


def test_g8_a_verifier_may_leave_a_nested_repository_and_read_only_folders(group) -> None:
    group.make(verifier="sh -c 'git init -q nested; mkdir -p ro/x && chmod 500 ro'")
    _finish(group, 0, a_txt="a")
    _finish(group, 1, b_txt="b")
    code, out, err = group.merge()
    assert code == 0 and not _group_tree(group).exists(), out + err
    assert group.merge()[0] == 0


def test_g8_a_deleted_origin_branch_names_a_command_that_works(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    _git(group.repo, "switch", "-q", "--detach")
    _git(group.repo, "branch", "-q", "-D", "main")
    code, out, _ = group.cli("group", "status", group.id)
    assert "switch main" not in out
    code, out, err = group.merge()
    assert code == 4, out + err
    for line in _commands(out + err):
        _type(group, line)


def test_g9_a_member_reset_after_its_merge_is_said_to_be_merged(group) -> None:
    group.make()
    for index, name in enumerate("abc"):
        _finish(group, index, **{f"{name}_txt": name})
    assert group.merge()[0] == 0
    for tree in group.trees:
        _git(tree, "reset", "-q", "--hard", "HEAD~1")
    code, out, err = group.merge()
    assert code == 0 and out.count("was merged before") == 3, out + err
    code, out, _ = group.cli("group", "status", group.id)
    assert _commands(out)[-1].startswith("git "), out


def test_g10_the_delete_question_names_the_group_branch(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    _, out, err = group.cli("group", "delete", group.id)
    assert _branch(group) in out + err


def test_an_orphaned_git_merge_keeps_the_lock(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    hook = group.repo / ".git" / "hooks" / "commit-msg"
    hook.write_text(f"#!/bin/sh\ntest -e {group.tmp}/go && exit 0\necho x > {group.tmp}/pid\nwhile [ ! -e {group.tmp}/go ]; do sleep 0.1; done\n")
    hook.chmod(0o755)
    process = subprocess.Popen([sys.executable, str(ROOT / "llm-bridge"), "group", "merge", group.id], cwd=group.repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for(lambda: (group.tmp / "pid").exists(), scaled(30), 0.05, "the hook")
    process.send_signal(signal.SIGKILL)
    process.wait()
    code, out, err = group.merge()
    (group.tmp / "go").touch()
    assert code == 4 and "already running" in err, out + err
    wait_for(lambda: group.merge()[0] == 0, scaled(30), 0.2, "the orphan to end")


def test_h3_ctrl_c_in_a_terminal_lets_the_git_merge_end(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    hook = group.repo / ".git" / "hooks" / "commit-msg"
    hook.write_text(f"#!/bin/sh\necho x > {group.tmp}/pid\nwhile [ ! -e {group.tmp}/go ]; do sleep 0.1; done\necho x > {group.tmp}/ended\n")
    hook.chmod(0o755)
    process = subprocess.Popen([sys.executable, str(ROOT / "llm-bridge"), "group", "merge", group.id], cwd=group.repo, start_new_session=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_for(lambda: (group.tmp / "pid").exists(), scaled(30), 0.05, "the hook")
        os.killpg(process.pid, signal.SIGINT)  # what a terminal does: every process of the foreground group gets it
        time.sleep(0.5)
        (group.tmp / "go").touch()
        assert process.wait(scaled(30)) == 130 and (group.tmp / "ended").exists()
    finally:
        (group.tmp / "go").touch()
        process.wait(scaled(30))


def test_a_timed_out_verifier_that_exits_0_is_not_a_pass(group) -> None:
    group.make("--verifier-timeout", "1", verifier="sh -c 'trap \"exit 0\" TERM; sleep 60 & wait'")
    _finish(group, 0, a_txt="a")
    code, out, err = group.merge()
    assert code == 1 and "timed out" in err and "a.txt" not in _in_branch(group), out + err


def test_every_other_printed_command_works(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 1)
    _finish(group, 2)
    code, out, err = group.merge()
    (final,) = _commands(out)
    _git(group.repo, "switch", "-q", "-c", "other")
    switched = _commands(group.merge()[1])[-1]
    assert "switch main" in switched
    _type(group, switched)
    (nxt,) = _commands(group.cli("group", "status", group.id)[1])
    assert "group delete" in nxt
    _type(group, nxt + " --yes")


def test_the_no_finished_member_and_kept_branch_commands_work(group) -> None:
    group.make()
    code, out, err = group.merge()
    assert code == 4
    _finish(group, 0, a_txt="a")
    for line in _commands(out + err):
        _type(group, line)
    for tree in group.trees[:1]:
        _git(group.repo, "merge", "-q", "--no-edit", _git(tree, "rev-parse", "HEAD"))
    for index in (1, 2):
        _finish(group, index)
    code, out, err = group.cli("group", "delete", group.id, "--yes")
    merge, discard, again = _commands(out + err)
    assert code == 4, out + err
    _type(group, discard)
    _type(group, again + " --yes")
    assert _git(group.repo, "branch", "--list", "bridge/*") == ""


@pytest.mark.parametrize("broken", ["hook", "signing", "identity"])
def test_a_failing_commit_says_why_and_the_next_call_continues(group, broken) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    hook = group.repo / ".git" / "hooks" / "commit-msg"
    if broken == "hook":
        hook.write_text("#!/bin/sh\necho no-way >&2\nexit 1\n")
        hook.chmod(0o755)
    elif broken == "signing":
        _git(group.repo, "config", "commit.gpgsign", "true")
        _git(group.repo, "config", "gpg.program", "false")
    else:
        _git(group.repo, "config", "user.useConfigOnly", "true")
        _git(group.repo, "config", "--unset", "user.email")
    code, out, err = group.merge()
    assert code == 1 and "git could not commit" in out + err and f"llm-bridge group merge {group.id[:8]}" in out + err, out + err
    hook.unlink(missing_ok=True)
    _git(group.repo, "config", "commit.gpgsign", "false")
    _git(group.repo, "config", "user.email", "t@example.invalid")
    assert group.merge()[0] == 0 and "a.txt" in _in_branch(group)


def test_a_verifier_that_changes_files_and_an_unfinished_member(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 2)
    (group.tmp / "dirty").touch()
    code, out, err = group.merge()
    assert code == 0, out + err
    assert "beta" in out and "not finished" in out and "no commit" in out
    assert "junk.txt" not in _in_branch(group) and not _group_tree(group).exists()
    assert _git(group.repo, "show", f"{_branch(group)}:README.md") == "hello"


def test_a_changed_verifier_file_needs_approval(group) -> None:
    (group.repo / "check.sh").write_text("true\n", encoding="utf-8")
    _git(group.repo, "add", "check.sh")
    _git(group.repo, "commit", "-q", "-m", "check")
    group.make(verifier="sh check.sh")
    _finish(group, 0, check_sh="echo changed >/dev/null\n")
    _finish(group, 1, b_txt="b")
    code, out, err = group.merge()
    assert code == 1 and "check.sh" in out + err and "--approve-verifier" in out + err, out + err
    line = next(l for l in (out + err).splitlines() if "--approve-verifier" in l)
    token = line.split("--approve-verifier")[1].split()[0]
    assert group.merge("--approve-verifier", "0" * 12)[0] == 1
    code, out, err = group.merge("--approve-verifier", token)
    assert code == 0 and "b.txt" in _in_branch(group), out + err


def test_origin_moved_is_said_and_a_fix_on_main_is_picked_up_while_nothing_is_merged(group) -> None:
    (group.repo / "bad.txt").write_text("broken main", encoding="utf-8")
    _git(group.repo, "add", "bad.txt")
    _git(group.repo, "commit", "-q", "-m", "broken")
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 1, b_txt="b")
    assert group.merge()[0] == 1
    _git(group.repo, "rm", "-q", "bad.txt")
    _git(group.repo, "commit", "-q", "-m", "fixed")
    assert group.merge()[0] == 0
    (group.repo / "later.txt").write_text("later", encoding="utf-8")
    _git(group.repo, "add", "later.txt")
    _git(group.repo, "commit", "-q", "-m", "later")
    code, out, err = group.merge()
    assert code == 0 and "main has moved" in out, out + err
    for line in _commands(out):
        _type(group, line)
    assert {"a.txt", "b.txt", "later.txt"} <= set(os.listdir(group.repo))


def test_status_names_group_merge_then_delete_cleans_up_everything(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    _finish(group, 1, b_txt="b")
    _finish(group, 2)
    code, out, _ = group.cli("group", "status", group.id)
    assert f"llm-bridge group merge {group.id[:8]}" in out, out
    code, out, err = group.merge()
    assert code == 0, out + err
    line = next(l for l in out.splitlines() if "git " in l and " merge " in l).replace("Next  ", "").strip()
    code, out, _ = group.cli("group", "status", group.id)
    assert line in out, out
    _type(group, line)
    code, out, _ = group.cli("group", "status", group.id)
    assert f"llm-bridge group delete {group.id[:8]}" in out, out
    tree = _group_tree(group)
    code, out, err = group.cli("group", "delete", group.id, "--yes")
    assert code == 0, out + err
    assert not tree.exists() and _git(group.repo, "branch", "--list", "bridge/*") == "" and _git(group.repo, "worktree", "list").count("\n") == 0
    assert group.cli("group", "status", group.id)[0] == 3


def test_delete_before_the_final_merge_keeps_the_group_branch_when_members_are_gone(group) -> None:
    group.make()
    for index, name in enumerate("abc"):
        _finish(group, index, **{f"{name}_txt": name})
    assert group.merge()[0] == 0
    branch = _branch(group)
    for tree in group.trees:  # merged by hand instead
        _git(group.repo, "merge", "-q", "--no-edit", _git(tree, "rev-parse", "HEAD"))
    code, out, err = group.cli("group", "delete", group.id, "--yes")
    assert code == 4 and branch in out, out + err
    assert _typed(group, f"git merge -q --no-edit {branch}").returncode == 0
    code, out, err = group.cli("group", "delete", group.id, "--yes")
    assert code == 0 and _git(group.repo, "branch", "--list", "bridge/*") == "", out + err


def test_three_real_members_end_to_end(group, capsys) -> None:
    group.provider.write_text("#!/bin/sh\ncase $LLM_BRIDGE_MISSION_ID in *) echo $LLM_BRIDGE_MISSION_ID > work-$LLM_BRIDGE_MISSION_ID.txt;; esac\necho done\n")
    group.make()
    assert group.cli("group", "start", group.id)[0] == 0
    code, out, err = group.cli("wait", "--group", group.id, "--for", "finished", "--timeout", str(scaled(90)))
    assert code == 0, out + err
    code, out, err = group.merge()
    assert code == 0 and out.count("merged, verifier passed") == 3, out + err
