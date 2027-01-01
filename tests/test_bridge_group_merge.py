"""``llm-bridge group merge`` on real git repositories (T13 to T16). Members are finished by committing in their
worktrees and setting the mission status; one test runs fake providers end to end. Crash tests use a real ``SIGKILL``."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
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
    env = {**os.environ, "PATH": f"{world.tmp}/bin{os.pathsep}{os.environ['PATH']}", "GIT_EDITOR": "true"}
    return subprocess.run(line, shell=True, cwd=world.repo, env=env, capture_output=True, text=True)


def _run_next(world, text: str) -> None:  # noqa: F811
    """Type the printed git commands as they are, then the printed group merge."""
    for line in text.splitlines():
        if line.strip().startswith("git "):
            done = _typed(world, line.strip())
            assert done.returncode == 0, line + done.stderr


def test_t13_conflict_is_reported_and_the_printed_commands_solve_it(group) -> None:
    group.make()
    _finish(group, 0, README_md="alpha\n")
    _finish(group, 1, README_md="beta\n")
    _finish(group, 2, c_txt="c\n")
    members = [_git(tree, "rev-parse", "HEAD") for tree in group.trees]
    code, out, err = group.merge()
    assert code == 1 and "README.md" in out + err and "beta" in out + err, out + err
    assert "c.txt" not in _in_branch(group)  # later members are not tried
    assert _git(_group_tree(group), "status", "--porcelain") == ""
    assert _git(_group_tree(group), "symbolic-ref", "--short", "HEAD") == _branch(group)
    assert [_git(tree, "rev-parse", "HEAD") for tree in group.trees] == members
    lines = [line.strip() for line in (out + err).splitlines() if line.strip().startswith("git ")]
    assert _typed(group, lines[0]).returncode != 0  # the merge in the member's worktree stops at the conflict
    (group.trees[1] / "README.md").write_text("alpha and beta\n", encoding="utf-8")
    assert _typed(group, lines[1]).returncode == 0
    code, out, err = group.merge()
    assert code == 0, out + err
    assert "c.txt" in _in_branch(group)


def test_t14_a_failed_verifier_leaves_the_group_branch_at_the_verified_commit(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a\n")
    _finish(group, 1, bad_txt="x\n")
    _finish(group, 2, c_txt="c\n")
    code, out, err = group.merge()
    assert code == 1 and "beta" in out + err and "log:" in out + err, out + err
    assert "a.txt" in _in_branch(group) and "bad.txt" not in _in_branch(group) and "c.txt" not in _in_branch(group)
    assert _git(_group_tree(group), "rev-parse", "HEAD") == _git(group.repo, "rev-parse", _branch(group))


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
def save(group_id, state):
    if {point!r} == "merged" and state.get("trial"): os.kill(os.getpid(), signal.SIGKILL)
    real(group_id, state)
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
    assert "a.txt" not in _in_branch(group) and _git(_group_tree(group), "status", "--porcelain") == ""
    assert group.merge()[0] == 0 and "a.txt" in _in_branch(group)


def test_a_commit_of_a_person_on_the_group_branch_is_refused_and_named(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    (_group_tree(group) / "mine.txt").write_text("mine", encoding="utf-8")
    _git(_group_tree(group), "add", "-A")
    _git(_group_tree(group), "commit", "-q", "-m", "by hand")
    mine = _git(_group_tree(group), "rev-parse", "HEAD")
    _finish(group, 1, b_txt="b")
    code, out, err = group.merge()
    assert code == 4 and "by hand" in out + err and _git(group.repo, "rev-parse", _branch(group)) == mine, out + err
    _run_next(group, out + err)
    assert group.merge()[0] == 0
    assert _git(group.repo, "branch", "--contains", mine) != ""


def test_a_sigkill_after_the_users_branch_moved_on_is_continued(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    assert _typed(group, f"git merge -q --no-edit {_branch(group)}").returncode == 0
    (group.repo / "later.txt").write_text("later", encoding="utf-8")
    _git(group.repo, "add", "later.txt")
    _git(group.repo, "commit", "-q", "-m", "later")
    _finish(group, 1, b_txt="b")
    script = f"""
import os, signal, sys
from llm_tools import bridge_group_merge as m
from llm_tools.bridge import main
real = m._clean
def clean(tree, state):
    os.kill(os.getpid(), signal.SIGKILL)
m._clean = clean
sys.exit(main(["group", "merge", {group.id!r}]))
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=group.repo, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True)
    assert done.returncode == -signal.SIGKILL, done
    code, out, err = group.merge()
    assert code == 0 and "b.txt" in _in_branch(group), out + err


def test_uncommitted_work_in_the_group_worktree_and_a_checked_out_group_branch_are_refused(group) -> None:
    group.make()
    _finish(group, 0, a_txt="a")
    assert group.merge()[0] == 0
    (_group_tree(group) / "README.md").write_text("edit", encoding="utf-8")
    code, out, err = group.merge()
    assert code == 4 and "README.md" in out + err
    assert (_group_tree(group) / "README.md").read_text() == "edit"
    _git(_group_tree(group), "checkout", "-q", "--", "README.md")
    _git(_group_tree(group), "switch", "-q", "--detach")
    _git(group.repo, "switch", "-q", _branch(group))
    before = _checkout(group)
    code, out, err = group.merge()
    assert code == 4 and "checked out" in out + err and _checkout(group) == before, out + err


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
    assert "junk.txt" not in _in_branch(group) and _git(_group_tree(group), "status", "--porcelain") == ""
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
    _run_next(group, out.replace("Next  ", ""))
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
    assert _typed(group, line).returncode == 0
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
    assert code == 4 and branch in out and _group_tree(group).exists(), out + err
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
