"""ORCH-001 worktree isolation and ORCH-002 several active missions per repository.

Every repository here is a throw-away one under ``tmp_path``; Bridge state and the runtime directory are private
temporary directories. Nothing touches the real repository or the operator's Bridge state.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from llm_tools import bridge_isolation
from llm_tools.bridge import main
from llm_tools.bridge_commands import OPERATIONS
from llm_tools.bridge_runtime import ralph_argv
from llm_tools.bridge_store import BridgeStore, TransitionError


@pytest.fixture()
def state(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "state"
    monkeypatch.setenv("LLM_BRIDGE_STATE_DIR", str(directory))
    return directory


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture()
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Tester")
    _git(path, "config", "user.email", "tester@example.invalid")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "first")
    return path


def _create(capsys, repo: Path, *extra: str, name: str = "Fix the tests") -> dict:
    assert main(["mission", "create", "--prompt", "Do it", "--name", name, "--cwd", str(repo), *extra, "--json"]) == 0
    return json.loads(capsys.readouterr().out)["mission"]


def _activate(mission_id: str) -> None:
    with BridgeStore(_path()) as store:
        store.set_mission_status(mission_id, "RUNNING")


def _path() -> Path:
    from llm_tools.bridge_store import store_path

    return store_path()


def test_create_isolated_makes_a_worktree_on_a_bridge_branch_from_the_current_commit(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    worktree = Path(mission["worktree_path"])
    assert mission["isolation"] == "worktree"
    assert worktree == state / "worktrees" / mission["id"]
    assert mission["cwd"] == str(worktree)
    assert mission["branch"].startswith("bridge/fix-the-tests-")
    assert (worktree / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert _git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == mission["branch"]
    assert _git(worktree, "rev-parse", "HEAD") == _git(repo, "rev-parse", "HEAD") == mission["base_commit"]
    assert mission["origin_cwd"] == str(repo)
    assert mission["branch"] in _git(repo, "branch", "--list")  # the operator gets the work back from this repository
    assert _git(repo, "status", "--porcelain") == ""  # the source checkout is untouched


def test_default_runs_in_place(repo, state, capsys) -> None:
    mission = _create(capsys, repo)
    assert mission["isolation"] == "none" and mission["cwd"] == str(repo)
    assert mission["branch"] is None and not (state / "worktrees").exists()


def test_the_launched_provider_works_in_the_worktree(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    with BridgeStore(_path(), readonly=True) as store:
        stored = store.get_mission(mission["id"])
    argv = ralph_argv(stored, state / "runtime", providers="codex", routes="")
    assert argv[argv.index("--cwd") + 1] == mission["worktree_path"] != str(repo)


def test_isolating_from_a_subfolder_keeps_the_subfolder(repo, state, capsys) -> None:
    (repo / "pkg").mkdir()
    (repo / "pkg" / "a.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "pkg")
    _git(repo, "commit", "-q", "-m", "pkg")
    mission = _create(capsys, repo / "pkg", "--isolate", "worktree")
    assert mission["cwd"] == str(Path(mission["worktree_path"]) / "pkg")


def test_refuses_a_dirty_tree_a_non_git_folder_and_an_empty_repository(repo, state, tmp_path, capsys) -> None:
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(repo), "--isolate", "worktree"]) != 0
    assert "uncommitted changes" in capsys.readouterr().err
    plain = tmp_path / "plain"
    plain.mkdir()
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(plain), "--isolate", "worktree"]) != 0
    assert "not inside a git repository" in capsys.readouterr().err
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q")
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(empty), "--isolate", "worktree"]) != 0
    assert "no commit yet" in capsys.readouterr().err
    assert "branch" not in _git(repo, "branch", "--list", "bridge/*")  # nothing was left behind
    assert not (state / "worktrees").exists() or not any((state / "worktrees").iterdir())


def test_a_failed_creation_removes_the_worktree_and_branch(repo, state, monkeypatch) -> None:
    def boom(self, *args, **kwargs):
        raise TransitionError("boom")

    monkeypatch.setattr(BridgeStore, "create_mission", boom)
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(repo), "--isolate", "worktree"]) != 0
    assert _git(repo, "branch", "--list", "bridge/*") == ""
    assert list((state / "worktrees").iterdir()) == []


def test_two_isolated_missions_on_one_repository_run_at_once(repo, state, capsys) -> None:
    first = _create(capsys, repo, "--isolate", "worktree", name="Same name")
    second = _create(capsys, repo, "--isolate", "worktree", name="Same name")
    assert first["cwd"] != second["cwd"] and first["branch"] != second["branch"]
    assert first["repo_identity"] != second["repo_identity"]  # the uniqueness rule sees two directories
    _activate(first["id"])
    _activate(second["id"])
    with BridgeStore(_path(), readonly=True) as store:
        assert {m["status"] for m in store.list_missions()} == {"RUNNING"}


def test_two_in_place_missions_still_conflict(repo, state, capsys) -> None:
    first = _create(capsys, repo)
    _activate(first["id"])
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(repo)]) != 0
    assert "an active mission already owns worktree" in capsys.readouterr().err


def test_an_isolated_and_an_in_place_mission_can_share_a_repository(repo, state, capsys) -> None:
    placed = _create(capsys, repo)
    _activate(placed["id"])
    isolated = _create(capsys, repo, "--isolate", "worktree")
    _activate(isolated["id"])


def test_the_uniqueness_index_uses_the_effective_directory(repo, state, capsys) -> None:
    """Two active missions cannot share one working directory, even when one of them is isolated."""
    isolated = _create(capsys, repo, "--isolate", "worktree")
    _activate(isolated["id"])
    with pytest.raises(TransitionError, match="already owns worktree"):
        with BridgeStore(_path()) as store:
            store.create_mission("again", "x", cwd=isolated["cwd"])
    with BridgeStore(_path()) as store:
        other = store.create_mission("elsewhere", "x", cwd=repo)  # the source repository is a different directory
        store.set_mission_status(other["id"], "RUNNING")


def test_delete_removes_a_worktree_without_unmerged_work(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["worktree"]["removed"] is True
    assert not Path(mission["worktree_path"]).exists()
    assert _git(repo, "branch", "--list", "bridge/*") == ""
    assert "removed worktree" in result["detail"]


def _commit_in(worktree: Path) -> None:
    (worktree / "new.txt").write_text("work\n", encoding="utf-8")
    _git(worktree, "add", "new.txt")
    _git(worktree, "commit", "-q", "-m", "work")


def _still_exists(mission_id: str) -> bool:
    with BridgeStore(_path(), readonly=True) as store:
        return any(m["id"] == mission_id for m in store.list_missions())


def test_delete_refuses_unmerged_commits_naming_worktree_branch_and_commands(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    worktree = Path(mission["worktree_path"])
    _commit_in(worktree)
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 4
    error = capsys.readouterr().err
    assert str(worktree) in error and mission["branch"] in error
    assert f"git -C {repo} merge {mission['branch']}" in error and "git worktree remove --force" in error and "--force" in error
    assert _still_exists(mission["id"]) and (worktree / "new.txt").exists()


def test_delete_refuses_uncommitted_changes(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    (Path(mission["worktree_path"]) / "scratch.txt").write_text("wip\n", encoding="utf-8")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 4
    assert "uncommitted" in capsys.readouterr().err
    assert _still_exists(mission["id"])


def test_delete_force_removes_the_mission_and_keeps_the_worktree_and_branch(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    worktree = Path(mission["worktree_path"])
    _commit_in(worktree)
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--force", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["worktree"]["removed"] is False and result["worktree"]["path"] == str(worktree)
    assert str(worktree) in result["detail"] and mission["branch"] in result["detail"]
    assert (worktree / "new.txt").exists() and mission["branch"] in _git(repo, "branch", "--list")
    assert not _still_exists(mission["id"])


def test_force_keeps_uncommitted_work_too(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    (Path(mission["worktree_path"]) / "scratch.txt").write_text("wip\n", encoding="utf-8")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--force", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worktree"]["removed"] is False
    assert (Path(mission["worktree_path"]) / "scratch.txt").exists()


def test_merged_means_merged_into_the_branch_the_mission_was_created_from(repo, state, capsys) -> None:
    _git(repo, "checkout", "-q", "-b", "dev")
    mission = _create(capsys, repo, "--isolate", "worktree")
    assert mission["origin_branch"] == "dev"
    worktree = Path(mission["worktree_path"])
    _commit_in(worktree)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", mission["branch"])  # merged into main, which is checked out now, but not into dev
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 4
    assert "not merged into dev" in capsys.readouterr().err
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "-q", "--ff-only", mission["branch"])
    _git(repo, "checkout", "-q", "main")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worktree"]["removed"] is True and not worktree.exists()


def test_git_ignored_untracked_files_do_not_block_isolation(repo, state, capsys) -> None:
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    (repo / "build.log").write_text("x\n", encoding="utf-8")
    assert _create(capsys, repo, "--isolate", "worktree")["isolation"] == "worktree"
    (repo / "stray.txt").write_text("x\n", encoding="utf-8")  # untracked and not ignored: refused
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(repo), "--isolate", "worktree"]) != 0


def test_delete_removes_a_worktree_whose_branch_was_merged(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    worktree = Path(mission["worktree_path"])
    (worktree / "new.txt").write_text("work\n", encoding="utf-8")
    _git(worktree, "add", "new.txt")
    _git(worktree, "commit", "-q", "-m", "work")
    _git(repo, "merge", "-q", "--ff-only", mission["branch"])
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worktree"]["removed"] is True
    assert (repo / "new.txt").exists() and not worktree.exists()


def test_status_and_list_show_the_isolation(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    assert main(["status", "--mission", mission["id"]]) == 0
    text = capsys.readouterr().out
    assert f"Isolation   worktree on branch {mission['branch']}" in text and f"git -C {repo} merge {mission['branch']}" in text
    assert main(["mission", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["missions"][0]
    assert listed["isolation"] == "worktree" and listed["branch"] == mission["branch"]


def test_typed_command_accepts_isolate_and_the_remote_cli_still_names_it_unsupported() -> None:
    from llm_tools import bridge_remote
    from llm_tools.bridge import _build_parser

    assert "isolate" in OPERATIONS["mission.create"].params
    parsed = _build_parser().parse_args(["mission", "create", "--prompt", "x", "--cwd", ".", "--isolate", "worktree"])
    request, _ = bridge_remote.request_for(parsed, "ws")
    assert request.params["unsupported_options"] == ["--isolate"]  # remote acceptance is ORCH-008


def test_slug_and_branch_names() -> None:
    assert bridge_isolation.mission_slug("  Fix: the/Tests!! ") == "fix-the-tests"
    assert bridge_isolation.mission_slug("???") == "mission"
    assert bridge_isolation.branch_name("A b", "0123456789abcdef") == "bridge/a-b-01234567"


def test_delete_refuses_a_commit_made_on_a_detached_head_in_the_worktree(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    worktree = Path(mission["worktree_path"])
    _git(worktree, "checkout", "-q", "--detach")
    _commit_in(worktree)
    assert _git(repo, "rev-parse", mission["branch"]) == mission["base_commit"]  # the mission branch itself holds nothing new
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 4
    assert "HEAD" in capsys.readouterr().err
    assert _still_exists(mission["id"]) and (worktree / "new.txt").exists()


def test_delete_refuses_git_ignored_files_and_names_them(repo, state, capsys) -> None:
    (repo / ".gitignore").write_text(".env\n*.db\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    mission = _create(capsys, repo, "--isolate", "worktree")
    worktree = Path(mission["worktree_path"])
    (worktree / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (worktree / "local.db").write_text("x\n", encoding="utf-8")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 4
    error = capsys.readouterr().err
    assert ".env" in error and "local.db" in error and "git-ignored" in error
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--force", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worktree"]["removed"] is False
    assert (worktree / ".env").exists()


def test_a_failing_post_checkout_hook_leaves_no_worktree_or_branch(repo, state, capsys) -> None:
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    assert main(["mission", "create", "--prompt", "Do it", "--cwd", str(repo), "--isolate", "worktree"]) != 0
    capsys.readouterr()
    assert _git(repo, "branch", "--list", "bridge/*") == ""
    assert not (state / "worktrees").exists() or list((state / "worktrees").iterdir()) == []
    assert str(state) not in _git(repo, "worktree", "list")


def test_the_typed_command_refuses_isolation_requested_by_a_coordinator(tmp_path, state) -> None:
    from llm_tools.bridge_commands import CommandFailure, CommandRequest, _mission_create

    params = {"prompt": "x", "cwd": str(tmp_path), "name": "", "acceptance": [], "providers": None, "routes": None, "headless": False,
              "native_tui": False, "teams": None, "token_spend": None, "trust_folder": False, "unsupported_options": [], "isolate": "worktree"}
    with pytest.raises(CommandFailure) as caught:
        _mission_create(None, CommandRequest("mission.create", params), params)
    assert caught.value.code == "unsupported-remote-option"


def test_verifier_fingerprints_are_taken_in_the_worktree(repo, state, capsys) -> None:
    from llm_tools.bridge_verifier_guard import changed_verifier_files

    (repo / ".gitignore").write_text("check.sh\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    (repo / "check.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")  # ignored: exists in the source folder only
    mission = _create(capsys, repo, "--isolate", "worktree", "--verifier-arg", "./check.sh")
    with BridgeStore(_path(), readonly=True) as store:
        stored = store.get_mission(mission["id"])
    assert changed_verifier_files(stored["config"]["verifier"], stored["cwd"]) == []


def _run_printed(text: str, folder: Path) -> None:
    """Run the merge line of ``text`` exactly as it is printed, in a shell that starts in another folder."""
    line = next(row for row in text.splitlines() if re.search(r"merge it (back )?with: ", row, re.I))
    command = line.split(" with: ", 1)[1].split("; discard it")[0]
    env = {**os.environ, **{f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}}
    done = subprocess.run(["bash", "-c", command], cwd=folder, env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr + done.stdout


@pytest.mark.parametrize("status", ["COMPLETED", "STOPPED"])
def test_the_printed_command_brings_uncommitted_work_over(tmp_path, repo, state, capsys, status) -> None:
    spaced = tmp_path / "my repo"
    repo.rename(spaced)
    mission = _create(capsys, spaced, "--isolate", "worktree", name="It's the \"first\" fix")
    (Path(mission["worktree_path"]) / "hello.txt").write_text("work\n", encoding="utf-8")
    with BridgeStore(_path()) as store:
        store.db.execute("UPDATE missions SET status=? WHERE id=?", (status, mission["id"]))
        store.db.execute("UPDATE tasks SET status='COMPLETED' WHERE mission_id=?", (mission["id"],))
    assert main(["status", "--mission", mission["id"]]) == 0
    out = capsys.readouterr().out
    assert "the work is uncommitted in the worktree; " in next(row for row in out.splitlines() if row.startswith("Isolation"))
    if status == "COMPLETED":
        assert "Next        Done · the work is uncommitted in the worktree" in out
    _run_printed(out, tmp_path)
    assert (spaced / "hello.txt").read_text(encoding="utf-8") == "work\n"
    if status == "COMPLETED":
        assert main(["status", "--mission", mission["id"]]) == 0
        assert "uncommitted" not in capsys.readouterr().out  # nothing is left to commit
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 0  # nothing is left to lose


def test_the_delete_refusal_prints_a_command_that_brings_uncommitted_work_over(tmp_path, repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    (Path(mission["worktree_path"]) / "hello.txt").write_text("work\n", encoding="utf-8")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes"]) == 4
    err = capsys.readouterr().err
    assert "the worktree has uncommitted changes. Commit and merge it with: " in err
    _run_printed(err, tmp_path)
    assert (repo / "hello.txt").exists()


def test_a_forced_delete_says_that_the_kept_work_is_uncommitted(tmp_path, repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    (Path(mission["worktree_path"]) / "hello.txt").write_text("work\n", encoding="utf-8")
    assert main(["mission", "delete", "--mission", mission["id"], "--yes", "--force"]) == 0
    out = capsys.readouterr().out
    assert "the worktree has uncommitted changes; commit and merge it with: " in out
    _run_printed(out, tmp_path)
    assert (repo / "hello.txt").exists()


def test_the_finished_line_gives_the_command_that_brings_uncommitted_work_over(tmp_path, repo, state, capsys) -> None:
    from llm_tools import bridge_wait

    mission = _create(capsys, repo, "--isolate", "worktree")
    (Path(mission["worktree_path"]) / "hello.txt").write_text("work\n", encoding="utf-8")
    with BridgeStore(_path()) as store:
        store.db.execute("UPDATE missions SET status='COMPLETED' WHERE id=?", (mission["id"],))

    def line() -> str:
        return str(bridge_wait.observe(mission["id"]).next_step)

    assert line().startswith("Done · the work is uncommitted in the worktree; commit and merge it with: git -C ")
    _run_printed(line(), tmp_path)
    assert (repo / "hello.txt").exists() and "uncommitted" not in line()


def test_the_console_overview_of_a_finished_mission_says_that_the_work_is_uncommitted(repo, state, capsys) -> None:
    from llm_tools import bridge, bridge_console_snapshot, bridge_tui

    mission = _create(capsys, repo, "--isolate", "worktree")

    def overview(status: str) -> list[str]:
        with BridgeStore(_path()) as store:
            store.db.execute("UPDATE missions SET status=? WHERE id=?", (status, mission["id"]))
        data = bridge_console_snapshot._bounded_snapshot(bridge.console_snapshot(mission["id"]))
        return [str(row) for row in bridge_tui._ConsoleState(mission["id"], lambda *_: "", lambda *_: {}, full=True, snapshot=data)._bridge_rows()]

    assert not [row for row in overview("COMPLETED") if "uncommitted" in row]
    (Path(mission["worktree_path"]) / "hello.txt").write_text("work\n", encoding="utf-8")
    assert not [row for row in overview("RUNNING") if "uncommitted" in row]
    rows = overview("COMPLETED")
    at = next(index for index, row in enumerate(rows) if "the work is uncommitted in the worktree; " in row)
    assert rows[at + 1].strip() == f"llm-bridge status --mission {mission['id'][:8]}" and max(map(len, rows[at:at + 2])) <= 80


def _status_line(capsys, mission: dict, label: str) -> str:
    assert main(["status", "--mission", mission["id"]]) == 0
    return next(row for row in capsys.readouterr().out.splitlines() if row.startswith(label))


def test_while_it_runs_status_says_that_the_work_stays_uncommitted(tmp_path, repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree")
    _activate(mission["id"])
    line = _status_line(capsys, mission, "Isolation")
    assert "Bridge leaves the work uncommitted in the worktree; when it is done, commit and merge it with: " in line
    (Path(mission["worktree_path"]) / "hello.txt").write_text("done\n", encoding="utf-8")
    _run_printed(line, tmp_path)
    assert (repo / "hello.txt").exists()


def test_a_running_mission_that_commits_is_only_told_to_merge(repo, state, capsys) -> None:
    mission = _create(capsys, repo, "--isolate", "worktree", "--verifier", "true", "--commit", "per-task")
    (Path(mission["worktree_path"]) / "hello.txt").write_text("half done\n", encoding="utf-8")
    _activate(mission["id"])
    line = _status_line(capsys, mission, "Isolation")
    assert "when it is done, merge it back with: git -C " in line and "commit" not in line


@pytest.mark.parametrize(("options", "commit"), [
    (["--isolate", "worktree", "--verifier", "true"], None),
    (["--isolate", "worktree", "--verifier", "true", "--commit", "none"], "none"),
    (["--isolate", "worktree", "--verifier", "true", "--commit", "per-task"], "per-task"),
    (["--isolate", "worktree"], None),
    (["--verifier", "true"], None),
])
def test_bridge_commits_only_when_asked_to(repo, state, capsys, options, commit) -> None:
    mission = _create(capsys, repo, *options)
    with BridgeStore(_path(), readonly=True) as store:
        config = store.get_mission(mission["id"])["config"]
    assert config.get("commit") == commit and not {"commit_by_default", "uncommitted_reason"} & set(config)


@pytest.mark.parametrize("options", [[], ["--verifier", "true"]])
def test_the_create_receipt_says_that_the_work_stays_uncommitted(tmp_path, repo, state, capsys, options) -> None:
    assert main(["mission", "create", "--prompt", "work", "--cwd", str(repo), "--isolate", "worktree", *options]) == 0
    created = capsys.readouterr()
    assert "Bridge leaves the work uncommitted in the worktree; when it is done, commit and merge it with: " in created.out
    assert (created.out + created.err).count("--commit per-task") == 1 and "user.name" not in created.err
    with BridgeStore(_path(), readonly=True) as store:
        (mission,) = store.list_missions()
    (Path(mission["worktree_path"]) / "hello.txt").write_text("done\n", encoding="utf-8")
    _run_printed(created.out, tmp_path)
    assert (repo / "hello.txt").exists()


@pytest.mark.parametrize("options", [[], ["--isolate", "worktree", "--verifier", "true", "--commit", "per-task"]])
def test_the_create_receipt_is_silent_when_nothing_stays_uncommitted(repo, state, capsys, options) -> None:
    assert main(["mission", "create", "--prompt", "work", "--cwd", str(repo), *options]) == 0
    assert "uncommitted" not in capsys.readouterr().out
