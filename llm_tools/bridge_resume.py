"""``llm-bridge resume``: release a held or paused mission and make sure that a controller runs it."""

from __future__ import annotations

import argparse
import sys

from . import bridge_format as fmt
from .bridge_states import FINISHED_MISSION_STATUSES
from .bridge_store import MissionLock


def run_resume(args: argparse.Namespace) -> int:
    from . import bridge
    from .bridge_runtime import _LOCK_STARTUP_WAIT_SECONDS

    mission_id = str(args.mission)
    with bridge.open_store() as store:
        mission = store.get_mission(mission_id)
        config = mission["config"]
        probe = MissionLock(bridge.state_dir() / "locks", mission_id)
        try:
            # A liveness probe (console, `mission list`) holds the lock for a moment; wait it out
            # instead of taking a probe for a controller.
            probe.acquire(timeout=_LOCK_STARTUP_WAIT_SECONDS)
        except BlockingIOError:
            pass  # a controller already owns the mission; its rotation was checked when it started
        else:
            probe.release()
            bridge.require_launchable_rotation(config, config.get("providers"), config.get("routes"), explicit=False)
        result = bridge._apply_operator_command(store, mission_id, {"action": "resume"})
        if result.get("status") == "REJECTED":
            # A finished mission is not restarted; say why instead of launching a controller.
            return bridge._fail_rejected(result, "resume rejected", args.json)
    lock = MissionLock(bridge.state_dir() / "locks", mission_id)
    try:
        lock.acquire(timeout=_LOCK_STARTUP_WAIT_SECONDS)
    except BlockingIOError:
        if not config.get("headless") and config.get("native_tui") and sys.stdin.isatty() and sys.stdout.isatty():
            from .bridge_runtime import mission_socket_path
            from .terminal import TmuxTerminalBackend

            handle = TmuxTerminalBackend().open_existing(mission_socket_path(mission_id), f"mission-{mission_id}")
            return TmuxTerminalBackend().attach(handle)
    else:
        lock.release()
        # The controller that applied the command may have finished the mission and exited by now.
        with bridge.open_store() as store:
            finished = store.get_mission(mission_id)["status"] in FINISHED_MISSION_STATUSES
        if not finished:
            return bridge.start_mission(
                mission_id, headless=bool(config.get("headless", False)), native_tui=bool(config.get("native_tui", False)),
                providers=config.get("providers"), routes=config.get("routes"),
            )
    bridge._print_result(result, args.json, lambda value: fmt.format_command_receipt("resume", value, mission_id))
    return 0
