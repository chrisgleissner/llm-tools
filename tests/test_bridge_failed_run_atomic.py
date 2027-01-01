"""No reader sees a failed provider run as the operator's problem while Bridge itself continues the task.

Nothing here depends on timing: a trace callback on the controller's connection reads ``status``, ``wait`` and
``group status`` through their own connections before each of its statements, that is after every commit.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from llm_tools import bridge_groups, bridge_runtime, bridge_wait, common
from llm_tools.bridge import status_snapshot
from llm_tools.bridge_runtime import BridgeMissionHooks
from llm_tools.bridge_store import BridgeStore, MissionLock, default_state_dir, store_path

from .test_bridge_groups import _create, world  # noqa: F401  (fixture)


@pytest.fixture()
def run(world, capsys):  # noqa: F811
    """A running provider of a group member. ``end(status)`` ends it and returns every state that a reader could see."""
    group_id = _create(world, capsys, "--providers", "claude,codex", plan="## a\nx\n## b\ny\n")
    mission_id, group_id = group_id["members"][0]["mission"], group_id["group"]["id"]
    lock = MissionLock(default_state_dir() / "locks", mission_id)  # the controller is alive
    lock.acquire()
    store = BridgeStore(store_path())
    store.set_mission_status(mission_id, "RUNNING")
    hooks = BridgeMissionHooks(mission_id, handle=None, headless=True, controller_logs=world.tmp / "controller.log")
    hooks.bind(store)
    cwd = store.get_mission(mission_id)["cwd"]
    selection = {"provider": "claude"}

    def launch(output: str = "broken\n"):
        context = hooks.before_iteration()
        run_dir = world.tmp / f"run-{context['task_id']}-{len(store.events(mission_id))}"
        run_dir.mkdir()
        (run_dir / "attempt-1.out").write_text(output, encoding="utf-8")
        config = SimpleNamespace(
            provider="claude", cwd=cwd, run_dir=run_dir, model="", exec_mode="fresh", headless=True, native_tui=False, tmux_target="", tmux_socket="",
            tmux_pane="", env_overrides={}, prompt_text="x", max_output_bytes=0, max_output_rotations=0, log_dir=None, usage_limit=None)
        assert hooks.before_launch(context, selection, config, 1)
        return context, config

    def look(context) -> tuple:
        with BridgeStore(store_path(), readonly=True) as reader:
            state = (reader.get_operation(context["operation_id"])["status"], reader.get_task(context["task_id"])["status"])
        return (*state, bool(status_snapshot(mission_id)["needs_you"]), bridge_wait.observe(mission_id).needs_you, bridge_groups.report(group_id)["counts"]["needs_you"])

    def end(status: int, context, config) -> list[tuple]:
        seen: list[tuple] = []
        errors: list[Exception] = []
        versions = [0]

        def trace(_statement: str) -> None:
            try:
                version = int(commits.db.execute("PRAGMA data_version").fetchone()[0])  # changes with every commit of another connection
                if version == versions[-1]:
                    return
                versions.append(version)
                state = look(context)
                if not seen or seen[-1] != state:
                    seen.append(state)
            except Exception as exc:  # noqa: BLE001 - sqlite3 drops an exception of the callback
                errors.append(exc)

        commits = BridgeStore(store_path(), readonly=True)
        store.db.set_trace_callback(trace)
        try:
            hooks.after_iteration(context, selection, config, 1, status, 1.0)
        finally:
            store.db.set_trace_callback(None)
        trace("")
        commits.close()
        assert not errors
        return seen

    yield SimpleNamespace(store=store, hooks=hooks, mission_id=mission_id, launch=launch, end=end)
    store.close()
    lock.release()


RUNNING = ("RUNNING", "RUNNING", False, False, 0)
CONTINUED = ("EXITED", "READY", False, False, 0)


@pytest.mark.parametrize(("status", "amended"), [(1, False), (1, True), (137, False), (common.AUTONOMY_ABORT_STATUS, False)])
def test_a_run_that_bridge_continues_is_never_seen_as_failed(run, status, amended) -> None:
    context, config = run.launch()
    if amended:
        run.store.amend_task(context["task_id"], prompt="revised")
    # Only these two states exist, so a controller that is killed at any point leaves one of them: a run without a
    # recorded end, which recovery holds for the operator, or an ended run whose task is launched again once.
    assert run.end(status, context, config) == [RUNNING, CONTINUED]
    assert run.store.get_task(context["task_id"])["prompt"].endswith("revised") is amended
    kinds = [event["kind"] for event in run.store.events(run.mission_id)]
    order = ["operation-exited", "provider-result-diagnosed", "provider-handoff", "task-provider-continuation", "operation-progress"]
    assert [kind for kind in kinds if kind in order] == order


def test_a_continued_run_with_a_question_is_never_seen_as_failed(run) -> None:
    context, config = run.launch("llm-scheduler: autonomous abort: question\nShould I delete the old table?\n")
    seen = run.end(common.AUTONOMY_ABORT_STATUS, context, config)
    assert seen == [RUNNING, CONTINUED]


@pytest.mark.parametrize(("status", "task"), [(1, "FAILED"), (common.AUTONOMY_ABORT_STATUS, "BLOCKED"), (common.OPERATOR_DECLINED_STATUS, "BLOCKED"),
                                              (common.LAUNCH_REFUSED_STATUS, "FAILED")])
def test_a_run_that_ends_the_task_is_reported(run, status, task) -> None:
    run.hooks.max_provider_failures = 1
    if status in {1, common.AUTONOMY_ABORT_STATUS}:  # the first one is continued
        assert run.end(status, *run.launch())[-1] == CONTINUED
    assert run.end(status, *run.launch()) == [RUNNING, ("EXITED", task, True, True, 1)]


def test_an_error_while_the_end_is_recorded_does_not_lose_the_end(run, monkeypatch) -> None:
    context, config = run.launch()

    def broken(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(run.store, "continue_task_after_provider_failure", broken)
    with pytest.raises(OSError, match="disk"):
        run.end(1, context, config)
    assert run.store.get_operation(context["operation_id"])["exit_code"] == 1
    assert run.store.get_task(context["task_id"])["status"] == "FAILED"


def test_the_repository_is_read_outside_the_transaction(run, monkeypatch) -> None:
    context, config = run.launch()
    open_then: list[bool] = []
    for name in ("repository_checkpoint", "recorded_change"):
        real = getattr(bridge_runtime, name)
        monkeypatch.setattr(bridge_runtime, name, lambda *args, _real=real: (open_then.append(run.store.db.in_transaction), _real(*args))[1])
    run.end(1, context, config)
    assert open_then and not any(open_then)
