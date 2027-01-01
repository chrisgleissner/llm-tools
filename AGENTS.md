# AGENTS.md

## Decisions that bind every change

Read all records in [`docs/adr/`](docs/adr/README.md) before you propose, write or review a change. This applies to every language model, subagents included; whoever starts a subagent passes this rule on.

* If a change conflicts with a record, stop, name the record and ask the maintainer. Do not work around it, and do not change a record to fit the change.
* Proposed records are treated the same way until the maintainer decides. Only the maintainer accepts, rejects or supersedes a record.
* Answer the questions in ["Check a change"](docs/adr/README.md#check-a-change) for every change.
* A change that touches a record needs an independent review with PASS or BLOCK before it is merged or reported as done.
* If this file and an accepted record disagree, the record applies. Report the difference.

## Scope

This repo contains small Linux Python CLIs for Codex, Claude Code, GitHub Copilot, and Kilo Code CLI:

* `llm-usage` — show local usage/quota for each provider, optionally through a local Unix-socket sampler service.
* `llm-scheduler` — submit a prompt to a provider CLI once usage data says it is usable (optionally waking/suspending around a scope reset).
* `ralph-robin` — keep using one configured provider until it is exhausted, then rotate to the next provider and delegate launch/suspend behavior to `llm-scheduler`. Holds an OS idle inhibitor for the whole run so a desktop idle timer cannot suspend the machine mid-work, and when every provider is rate-limited it sleeps the machine itself via a verified RTC wake (see Suspend/wake reliability below).
* `llm-sleep-soak` — repeatedly suspend and wake the machine using the exact production suspend path to prove sleep/resume is reliable on this hardware. Real-hardware test; cannot run in CI.
* `llm-bridge` — create durable local engineering missions, order tasks, inspect verification evidence, and supervise provider work through a terminal control station.
* `llm_tools/common.py` — shared helpers (provider readers, normalization, time/reset formatting, subprocess execution, usage decisions, PTY capture, wake diagnostics, and common CLI plumbing: argument validation, run-dir logging, prompt loading, argv/JSON conversion).
* `llm_tools/bridge.py`, `bridge_store.py`, `bridge_runtime.py`, `bridge_monitor.py`, `bridge_sessions.py`, `bridge_logs.py`, `bridge_log_sink.py`, `bridge_refresh.py`, `bridge_format.py`, `bridge_launcher.py`, `bridge_tui.py`, `terminal.py`, the modules split out of `bridge.py` and `bridge_tui.py` (`bridge_cli_parser.py`, `bridge_cli_worker.py`, `bridge_cli_print.py`, `bridge_composer.py`, `bridge_console_commands.py`, `bridge_console_snapshot.py`, `bridge_console_style.py`, `bridge_console_text.py`, `bridge_console_rows.py`, `bridge_console_draw.py`), and the helper modules `bridge_actions.py`, `bridge_doctor.py`, `bridge_documents.py`, `bridge_finish.py`, `bridge_glyphs.py`, `bridge_help.py`, `bridge_input.py`, `bridge_mouse.py`, `bridge_progress.py`, `bridge_rotation.py`, `bridge_switcher.py`, `bridge_theme.py`, `bridge_usage.py`, `bridge_viewer.py` — Bridge CLI, human-readable CLI output, home screen launcher, private SQLite mission state, controller, bounded status projection, typed provider-session identity, bounded operation logs, asynchronous capacity observer, terminal UI, and isolated tmux station. See the implementation map for the helper modules.
* `llm_tools/bridge_commands.py` (typed command layer shared by CLI and remote transports: operation registry, request/result envelopes, error codes), `llm_tools/bridge_protocol.py` (worker–coordinator protocol v1 parser), `llm_tools/bridge_ws.py` (standard-library WebSocket client), `llm_tools/bridge_worker.py` (optional worker service: `llm-bridge worker enroll|status|run|unenroll`; enrolment in `<state dir>/worker/`, 0600). Distributed design and tracking: `docs/distributed/` (`protocol.md`, `coordinator.md`, `SPEC_STATUS.md`, `WORKLOG.md`, `DECISIONS.md`). Rust coordinator: `coordinator/`.
* `llm_tools/usage_service.py` — local-only `llm-usage` sampler service (Unix socket, latest snapshot, append-only history; systemd user service / launchd LaunchAgent install helpers).
* `llm_tools/capacity.py` — generic `ProviderId`, `CapacityKind`, `CapacityScope`, `ProviderSnapshot`, and `UsageDecision` dataclasses plus the `decide`/`validate_scope`/`scope_pace` helpers. All provider-specific reader code lives outside this module.
* `llm_tools/local_blocks.py` — reads the per-provider and per-route block files that `routes.py` writes; standard library only so `llm-bridge status` stays light.
* `llm_tools/providers/kilo.py` — Kilo Code CLI adapter (parser for `kilo stats --days <MTD>` output, env-var fallback, command construction).
* `llm_tools/providers/minimax.py` — MiniMax adapter (parser for `mmx quota show --output json` output, env-var fallback, command construction).
* Python modules: `llm_tools/usage.py`, `llm_tools/scheduler.py`, `llm_tools/ralph_robin.py`, `llm_tools/sleep_soak.py`, `llm_tools/copilot_refresh.py`, and package marker `llm_tools/__init__.py`.
* Public direct-run command files: `llm-usage`, `llm-scheduler`, `ralph-robin`, `llm-sleep-soak`, `llm-bridge`.
* Regression tests: `tests/` with pytest and fake provider commands.
* Test helpers: `tests/conftest.py`, `tests/fakes.py` (shared recording curses window), `tests/golden_screens.py` (golden-screen storage and diff); main suites: `tests/test_contracts.py`, `tests/test_additional_paths.py`, `tests/test_capacity.py`, `tests/test_kilo.py`, `tests/test_minimax.py`, `tests/test_ralph_kilo.py`, `tests/test_zai.py`, `tests/test_enabled_providers.py`.
* Project/package config: `pyproject.toml`.
* Import/test bootstrap: `sitecustomize.py`.
* CI: `.github/workflows/test.yml`.
* User docs: `README.md`.
* Local planning/work logs: `docs/archive/` (historical; see `docs/archive/README.md`).
* Runtime data root: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools`, one subdirectory per tool. Legacy `~/.cache/llm-usage`, `~/.cache/llm-scheduler`, and `~/.cache/ralph-robin` dirs are auto-migrated by `migrate_legacy_cache_dirs` in `llm_tools/common.py`.
* Usage cache and samples log: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/llm-usage` (`claude-status.json`, `claude-usage-api.json`, `llm-usage.log`)
* Usage service history/logs: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/llm-usage/service` (`latest.json`, `history.jsonl`, service logs)
* Usage service socket/pid: `${XDG_RUNTIME_DIR:-/tmp/llm-tools-$UID}` (`llm-usage.sock`, `llm-usage.pid`) so Unix socket paths stay below platform length limits.
* Copilot background refresh helper: `llm_tools/copilot_refresh.py`, launched by `read_copilot` for detached cache refreshes.
* Bridge durable state: `${XDG_STATE_HOME:-$HOME/.local/state}/llm-tools/llm-bridge` (override `LLM_BRIDGE_STATE_DIR`); SQLite mission/task/event/operation state, controller runtime files, verifier artifacts, and controller logs are stored below this private state directory. Provider-run logs are bounded by per-mission settings (default 4 MiB per file, three rotations, latest 20 run directories); pruned operation logs retain size and SHA-256 audit metadata. The schema version (`bridge_store.SCHEMA_VERSION`, now 11) is migrated only when `PRAGMA user_version` is behind, so a current-version open writes nothing; read paths use `BridgeStore(path, readonly=True)`. Task totals are kept in `mission_task_counts` by triggers on `tasks`. The controller prunes `controller-heartbeat` events older than an hour, thins `capacity-refresh`, `provider-wait` and `provider-selection` events older than an hour to one per 10 minutes, deletes finished commands older than 30 days, and records an `events-pruned` audit event.
* Bridge tmux socket: `${XDG_RUNTIME_DIR}/llm-bridge/m-<mission-hash>.sock` when a suitable private runtime directory is available, otherwise `/tmp/lb-$UID/m-<mission-hash>.sock`. This short private path avoids Unix socket length limits. No network listener is used. tmux never unlinks its socket when a server exits, and `attach-session` (unlike `has-session`) starts a server on a socket with no listener, so a late attach after teardown leaves a dead socket without its `.conf`. `TmuxTerminalBackend.reclaim_dead_station` removes such a socket (and a marker-proven `.conf`) from the private directory before start, recovery or stop; it never touches a socket that accepts connections. Attach commands that run after a station may have stopped use `_attach_if_present`.
* Scheduler run logs: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/llm-scheduler/logs`
* Ralph Robin run logs: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/ralph-robin/logs`
* Ralph Robin state: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/ralph-robin/state.json`
* Suspend cycle ledger (durable, fsync'd; shared by ralph-robin and the soak): `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/ralph-robin/suspend-ledger.jsonl`
* Sleep-soak run logs: `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/llm-sleep-soak/logs`

Keep these as dependency-light Python CLIs sharing helper modules. The `llm-usage` sampler is the only local service; it remains Unix-socket based, user-scoped, dependency-free, and optional. Bridge uses a local SQLite database for durable mission state and an isolated, user-owned tmux server for interactive terminals; it does not add a network listener. Do not add telemetry or a broad provider SDK design unless explicitly requested. Shared usage logic belongs in `llm_tools/common.py` and `llm_tools/capacity.py`, not duplicated across CLIs or provider adapters.

## Fast checks

```bash
chmod +x llm-usage llm-scheduler ralph-robin llm-sleep-soak llm-bridge
./llm-bridge --help
./llm-bridge mission create --help
./llm-bridge task --help
./llm-bridge steer --help
./llm-usage
./llm-usage --json
./llm-usage --show-source --show-remaining-time
./llm-usage --hide-remaining-time --show-source
./llm-usage --show-copilot-credits --show-source
./llm-usage --hide-codex-spark
./llm-usage --no-service --json
./llm-usage --service-status
./llm-scheduler --provider codex --prompt x --dry-run --command-template true
./llm-scheduler --wake-test
./ralph-robin --prompt x --dry-run --command-template true
LLM_SCHEDULER_NO_ACTUAL_SUSPEND=1 ./llm-sleep-soak --cycles 2 --period 5s --gap 0   # simulated; real runs actually suspend
python -m mypy   # dev-only type check of llm_tools/bridge*.py and terminal.py ([tool.mypy] in pyproject.toml; CI job `typecheck`)
python -m pytest -q
python -m coverage run -m pytest && python -m coverage combine && python -m coverage report --fail-under=85
```

Statusline mode reads Claude statusline JSON from stdin:

```bash
printf '%s\n' '{"rate_limits":{"five_hour":{"used_percentage":10}}}' | ./llm-usage --statusline
```

## Implementation map

* CLI/setup: module `main` functions, argument parsing, `render_once`, watch dispatch
* Provider readers: `read_codex`, `read_claude_api`, `read_claude`, `read_copilot`
* Normalization: `normalize_codex_obj`, `normalize_claude_obj`, Copilot parse helpers
* JSON: `json_for_provider`, `json_for_copilot`, JSON branch in `render_once`
* Table rendering: `print_cell`, `print_value_row`, `print_row`, `print_unavailable_rows`, `print_codex_rows`, `print_copilot_rows`
* Remaining-time logic: `log_usage_sample`, `estimate_remaining_time_from_log`
* Time/reset formatting: `now_epoch`, `parse_epoch`, `fmt_reset`, `fmt_duration`, `time_until`
* Scheduler gates and launch: `usage_decision_for_tool`, `wait_until_usable`, `schedule_resume_and_suspend`, `command_argv`, `submit_once`, `run_fresh_headless`, `run_fresh_exact_stdout`, `run_tmux`
* Ralph Robin rotation: `select_tool`, `scheduler_config_for`, `run_scheduler_inline`, state helpers, status/highlight helpers
* Suspend/wake reliability (`common.py`): `power_backend`, `IdleSuspendInhibitor`, `arm_rtc_wake`, `read_rtc_wakealarm`, `Watchdog`, `suspend_with_wake`, `wall_clock_wait_until`, ledger helpers (`ledger_record_start`/`ledger_record_done`/`incomplete_suspend_cycles`/`reconcile_suspend_ledger`/`suspend_ledger_messages`, `read_boot_id`, `wake_source_report`); ralph wiring: `guard_against_auto_suspend`, `report_prior_suspend_failures`, `SuspendState`, `suspend_block_reason`, `suspend_machine_until`
* Sleep soak: `llm_tools/sleep_soak.py` (`run_cycle`, `summarize`, `scrape_resume_errors`, `main`)
* LLM Bridge: `llm_tools/bridge.py` (mission/task CLI and shared command dispatch), `llm_tools/bridge_github.py` (`mission create --issue/--pr/--pr-feedback` and `mission pr`: all `gh` calls, the delimiting of third-party text, pull request creation after the last task, and the controller's off-thread feedback watch; a watching mission stays `RUNNING`; docs/llm-bridge/github.md), `llm_tools/bridge_vocab.py` (`StrEnum` names for mission, task and operation status, event kinds, console views and colour roles; imports only `enum`), `llm_tools/bridge_events.py` (registry of event kinds: plumbing, collapsed and recent-hidden flags; `bridge_tui._HUMANIZERS` holds the phrase for each kind and `tests/test_bridge_events.py` checks both cover every kind the Bridge modules write), `llm_tools/bridge_projection.py` (`ProjectionParams` for the paging/search/size arguments of the projection and the `Snapshot` TypedDict for its top-level keys; standard library only), `llm_tools/bridge_missions.py` (mission reference resolution, the shared mission order and controller/station liveness; no SQL, reads go through `BridgeStore.mission_id_if_exists`, `missions_with_id_prefix` and `missions_newest_first`; `bridge` re-exports the names, and tests that stub liveness patch `bridge_missions.station_live`), `llm_tools/bridge_sockets.py` (`mission_socket_path` and the socket-directory helpers, standard library only so `mission list` can probe stations without loading `bridge_runtime`; `bridge_runtime` re-exports the names, and tests that move `_TMP_ROOT`/`_RUN_USER_ROOT` or stub `_private_owned_directory` patch `bridge_sockets`), `llm_tools/bridge_states.py` (named status sets and transition tables built from `bridge_vocab`), `llm_tools/bridge_store.py` (SQLite schema, transitions, events and evidence), `llm_tools/bridge_runtime.py` (controller, Ralph hooks, verifier execution, and recovery), `llm_tools/bridge_monitor.py` (bounded mission/task/status projection), `llm_tools/bridge_refresh.py` (background read-only capacity observation worker; its prune pass also runs the data-retention pass), `llm_tools/bridge_retention.py` (`[bridge.retention]` policy and validation, `run_pass`: pruning of finished missions' events, operations, run logs and verifier files and of migration backups; event classes are `bridge_events.AUDIT_SUMMARY_KINDS`/`AUDIT_RECORD_KINDS`/`DIAGNOSTIC_KINDS`; measurement script `scripts/bridge_retention_budget.py`), `llm_tools/bridge_notify.py` (`[bridge.notify]` validation and stripping, desktop/command/webhook delivery, and the controller's notifier thread, which derives occurrences from the status projection and its `needs_you` rule), `llm_tools/bridge_groups.py` (`llm-bridge group`: several isolated missions as one group; no group process), `llm_tools/bridge_group_merge.py` (`group merge`: merges the finished members in a worktree that exists only during the call, verifies each merge, and moves the group branch only after a pass), `llm_tools/bridge_group_store.py` (the two group tables, part of schema 11; `GroupWrites`, the mixin of `BridgeStore` with every write of group state, each with its event in the same transaction; the place limit checked inside the `begin_operation` transaction; which holders and waiters are still alive), `llm_tools/bridge_resume.py` (the `resume` command), `llm_tools/bridge_setup.py` (`--setup`: one command per new worktree before the first provider run; a failure holds the mission), `llm_tools/bridge_verifier_guard.py` (verifier file hashes recorded at mission creation; a changed verifier needs operator approval), `llm_tools/bridge_sessions.py` (typed provider IDs and exact resume capability checks), `llm_tools/bridge_logs.py` and `bridge_log_sink.py` (bounded private provider logs and pruning metadata), `llm_tools/bridge_format.py` (human-readable CLI output for mission, task, status, event and doctor commands, and the `needs_you` hint; `llm_tools/bridge_doctor.py` (offline install and sign-in checks of rotation providers, the `Next` steps, Claude Code folder-trust lookup, and the signed-in default provider for the home form); `--json` bypasses it), `llm_tools/bridge_launcher.py` (home screen: provider and route picker, mission list, creation form, and post-start flow), `llm_tools/bridge_hangup.py` (every curses input loop reads keys through `read_wch`/`set_timeout` and runs under `run_curses`: consecutive `ERR` results that return well before the armed timeout trigger a non-consuming terminal probe, and a gone terminal, or SIGHUP, raises `TerminalGone` (a `BaseException`) so the program restores what it can, points fds 0-2 at `/dev/null` and exits 129; a real timeout is never a hangup), `llm_tools/bridge_glyphs.py` (every non-ASCII UI glyph with its ASCII form, the shared state/provider vocabulary and `localize`), `llm_tools/bridge_redraw.py` (redraw planner, timed-element deadlines, the read-only data-version probe, and `BackgroundReload`, which re-reads the snapshot off the input thread, so the console repaints and re-reads only on change), `llm_tools/bridge_tui.py` (asynchronous snapshot refresh, compact console with slash commands, eight control views (Overview, Tasks, Providers, Activity, Sessions, Health, Actions, Usage on F1–F8), and task editor), `llm_tools/bridge_draw.py` (draw primitives, the colour-role table and `initialize_colors`, `ControlViewAction` and the view-name table; tests that replace the role table patch this module), `llm_tools/terminal.py` (owned tmux server, PTY input/resize handling, and the station policy: which tmux a console may act on, terminal actions, activity reads and status publication), `llm_tools/bridge_actions.py` (the operator action registry behind the Actions view), `llm_tools/bridge_documents.py` and `bridge_viewer.py` (full-source and Markdown document navigation; standalone `llm-bridge view`), `llm_tools/bridge_finish.py` (`finish`: asks a native provider to exit through its own exit command), `llm_tools/bridge_isolation.py` (`mission create --isolate worktree`: git worktree under `<state dir>/worktrees/<mission id>` on branch `bridge/<slug>-<id8>`, refusal of dirty or non-git folders, `release` for `mission delete`), `llm_tools/bridge_delete.py` (`mission delete`: refuses a live mission, removes the database rows through `BridgeStore.delete_mission`, which leaves a `mission_tombstones` row that the worker replicates to the coordinator, then the runtime directory, lock files and dead station socket), `llm_tools/bridge_help.py` (offline help topics and command descriptions), `llm_tools/bridge_input.py` (lossless input primitives for forms and the composer), `llm_tools/bridge_mouse.py` (mouse-wheel decoding), `llm_tools/bridge_progress.py` (bounded activity evidence), `llm_tools/bridge_rotation.py` (checks a rotation against `[usage].providers`), `llm_tools/bridge_switcher.py` (mission picker and station switching), `llm_tools/bridge_theme.py` (colour roles, themes, background detection, mission identity hues), `llm_tools/bridge_usage.py` (embedded non-blocking `llm-usage` dashboard), `llm_tools/bridge_wait.py` (`llm-bridge wait`: block until missions match a status, `finished` or `needs-you`, reading only; docs/llm-bridge/agent-api.md), `llm_tools/bridge_mcp.py` (`llm-bridge mcp`: MCP server on stdio whose tools come from `bridge_commands.OPERATIONS`; read-only without `--allow-control`, approvals only with `--allow-approval`; `EXCLUDED_OPERATIONS` and `EXCLUDED_PARAMS` are never offered), `llm_tools/bridge_skill.py` (`llm-bridge skill`: print or install `llm_tools/skill/SKILL.md`; every command in that file is parsed by `tests/test_bridge_skill.py`), `llm_tools/bridge_managed.py` (finds the managed-provider marker on parent processes), `llm_tools/bridge_agents.py` (bounded read-only observation of provider operations and native agents), `llm_tools/bridge_backup.py` (consistent database backup and restore), `llm_tools/bridge_bundle.py` (redacted diagnostic bundle for bug reports), `llm_tools/bridge_event_text.py` (operator wording for durable events, shared by console and CLI), `llm_tools/bridge_limit_notice.py` (usage-limit notice detection in a station screen), `llm_tools/bridge_shared_capacity.py` (`CapacityHooks`, a mixin of `bridge_runtime.BridgeMissionHooks`: waiting for a group place, the low-provider rule of groups and joining the shared wake plan), `llm_tools/bridge_limit_watch.py` (`LimitHooks`, the mixin with the usage-limit watch, the limit events and blocks and the start with unknown usage; `LimitWatch`: decides when a notice on a native screen ends the run; reads the usage in its own thread), `llm_tools/bridge_providers.py` (the provider registry: one frozen `ProviderSpec` per provider with launch argv templates, session identity and resume form, exit command, input prompt, limit-notice pattern, question detector, notice delivery and prompt channel; `scheduler`, `bridge_sessions`, `bridge_finish`, `bridge_limit_notice`, `bridge_task_notice` and `terminal` read it at call time; standard library only), `llm_tools/bridge_capabilities.py` (capability matrix generated from the registry and the evidence files in `llm_tools/provider_evidence/`, `doctor --capabilities`, provider CLI version drift, and the generator of `docs/llm-bridge/provider-capabilities.md`), `llm_tools/bridge_templates.py` (mission templates: `mission create --template NAME|PATH` reads a TOML file, `mission export ID --template PATH|-` writes one; applies the template only to options the command line left unset, so verifier hashing and rotation checks are the normal create path; docs/llm-bridge/templates.md), `llm_tools/bridge_budget.py` (ORCH-005: mission budgets on provider runs, wall-clock time, provider changes and spend; reaching a limit holds the mission as `budget-exhausted`), `llm_tools/bridge_publish.py` (ORCH-003: the mission `commit`/`push` settings, Bridge's own commit after a verifier pass and push to the configured upstream, never forced, never to the default branch without `--push-default-branch`; a failure holds the mission), `llm_tools/bridge_policy.py` (provider-neutral execution guidance for missions), `llm_tools/bridge_power.py` (capacity wake planning and explicit suspend control), `llm_tools/bridge_remote.py` (remote CLI through the coordinator), `llm_tools/bridge_review.py` (read-only evidence of a task's last run: log and workspace change), `llm_tools/bridge_status_bound.py` (bounded status projection for the worker link), `llm_tools/bridge_task_notice.py` (tell a running native provider about added or amended tasks), `llm_tools/bridge_terminal_stream.py` (remote terminal sessions for the worker service), `llm_tools/bridge_wording.py` (next-step sentences for the CLI and console), `llm_tools/bridge_verifier_result.py` (the failed verifier of a task in review: store lookup, wording and `task output --verifier`), and the modules split out of `bridge.py` and `bridge_tui.py` (LB-004: no `bridge*.py` file exceeds 3000 lines; `tests/test_module_size.py` holds the ceiling): `llm_tools/bridge_cli_parser.py` (argparse construction for the CLI and the console; loaded on first use through `bridge._LAZY_ATTRIBUTES`), `llm_tools/bridge_cli_worker.py` (worker, remote-target and Windows-support commands), `llm_tools/bridge_cli_print.py` (human-readable printing of missions, events, tasks and results), `llm_tools/bridge_composer.py` (full-screen composer and `LAST_RECOVERY_DRAFT`, which `bridge_tui` and the launcher read there), `llm_tools/bridge_console_commands.py` (console command parsing, completion, feedback and the console limits), `llm_tools/bridge_console_snapshot.py` (bounded projection of the status snapshot), `llm_tools/bridge_console_style.py` (state words, colour roles and inline styling), `llm_tools/bridge_console_text.py` (text and segment builders: status strip, navigation, orders, activity), `llm_tools/bridge_console_rows.py` (`_ViewRows` mixin: rows and tables of each control view), `llm_tools/bridge_console_draw.py` (curses drawing of header, rows, overlays and documents). Tests that patch a moved name patch it on the module that now holds the code

Prefer changing the smallest relevant function surface. Preserve existing function boundaries unless a helper clearly reduces duplication or risk.

## Adding a provider

`llm-tools` uses a small provider-adapter contract. To add a new CLI, for example `acme-cli`:

1. Add `llm_tools/providers/acme.py` exposing `read(env) -> ProviderSnapshot`. The snapshot carries zero or more `CapacityScope` objects.
2. Use one of the supported capacity scope kinds: `reset_window`, `balance`, `budget`, `ungated`, `unknown`.
3. Re-export the module from `llm_tools/providers/__init__.py`.
4. Register supported scopes in `capacity.PROVIDER_SCOPES`, e.g. `PROVIDER_SCOPES["acme"] = {SCOPE_AUTO, ...}`.
5. Add default launch commands under `llm_tools.scheduler.provider_default_argv` (both attached and headless paths where applicable).
6. Optionally add a highlighting pattern in `scheduler.highlight_provider_text`.
7. Add `--provider` / `--providers` membership in the validators in `scheduler.py` and `ralph_robin.py`.

After that, the generic `llm_tools/capacity.decide` logic handles the provider's scopes, and all three tools can use it through the same model as the existing providers.

## Hard invariants

* Keep Python code typed, explicit, and standard-library-first.
* Rich is the only runtime dependency (`dependencies` in `pyproject.toml`). It is used only to render Markdown in the Bridge document viewer, it is imported lazily inside the rendering functions in `llm_tools/bridge_documents.py` and never at module top level, and Bridge degrades to plain source when it is missing or fails. Adding another runtime dependency needs a recorded decision (D49). `tests/test_release_hygiene.py` enforces this.
* Missing data must degrade gracefully as `-`, `unknown`, or `unavailable`, never as empty cells or script failure.
* One provider failing must not block other provider rows.
* Table and JSON must agree on provider availability and values.
* Keep at least three visible spaces between table columns.
* Keep color disabled for non-TTY output, `TERM=dumb`, `NO_COLOR`, or `LLM_USAGE_NO_COLOR`.
* Ralph/scheduler highlighting should default to a readable green/blue/teal palette that works on typical dark and light terminals. Keep colors centralized in `common.ANSI_COLOR_ROLES` and configurable through `LLM_TOOLS_COLOR_<ROLE>` rather than hard-coding ANSI codes at call sites.
* Ralph/scheduler live output may use compact UTF-8 symbols to distinguish status, command, tool-call, stderr, diff hunk, and error blocks. Keep symbols centralized in `common.UTF_SYMBOL_ROLES`, configurable through `LLM_TOOLS_SYMBOL_<ROLE>`, and suppressible with `LLM_TOOLS_NO_SYMBOLS=1`.
* Keep JSON top-level keys stable: `generated_at`, `codex`, `claude`, `copilot`, `kilo`, `opencode`, `minimax`, `zai`. A provider hidden by `[usage].providers` / `LLM_USAGE_PROVIDERS` keeps its key with `{"provider": ..., "available": false, "reason": "hidden"}`. A top-level `routes` key is added when at least one `[routes.<id>]` is configured; the existing provider keys remain unchanged.
* Keep Copilot unavailable shape explicit: `available:false`, with `reason` when known.
* Keep option semantics stable: `--show-source`, `--hide-source`, `--show-remaining-time`, `--hide-remaining-time`, `--show-codex-spark`, `--hide-codex-spark`, `--show-copilot-credits`.
* The `--scope` flag replaces the legacy `--window` flag. `--window` is accepted as a deprecated alias and should not appear as the primary documented interface.
* Scope names (current): `auto`, `5h`, `weekly`, `monthly`, `balance`, `budget`, `byok`, `ungated`, `subscription`. Provider-specific allow-lists live in `capacity.PROVIDER_SCOPES`. The `subscription` scope is a route-only display name; it does not appear in the per-provider allow-lists.
* Capacity kinds (generic, in `llm_tools/capacity.py`): `reset_window`, `balance`, `budget`, `ungated`, `unknown`, `opaque`. Generic scheduler/rotation code must reason about kinds, not provider-specific window names. The `opaque` kind describes capacity that exists but cannot be measured before launch; the readiness gate is "CLI present + no local runtime block", never a percent threshold.
* Do not model Kilo as opaque globally. Only specific Kilo routes may be opaque.
* Route-level capacity policies (`llm_tools/routes.py`): `provider`, `provider_model`, `delegate`, `opaque`, `ungated`, `balance`, `budget`. Cost policy never affects readiness.
* Keep Codex Spark matching by key `codex-spark` or name containing `spark`.
* Remaining-time estimation must return `-` when confidence is insufficient.
* Do not log secrets, tokens, credential files, or raw sensitive provider payloads.

## Provider notes

### Codex

Read local JSONL under `~/.codex/sessions`. Keep selectors tolerant of `rate_limits`, `rateLimits`, `msg`, and `payload` shapes. Keep bounded scans through `LLM_USAGE_MAX_FILES` and `LLM_USAGE_TAIL_LINES`.

The app-server `account/rateLimits/read` payload historically carried a 5h window as `primary` (`windowDurationMins: 300`) and a weekly window as `secondary` (`windowDurationMins: 10080`). Newer payloads collapse to a single weekly window surfaced as `primary` with `secondary` null, so `normalize_codex_obj` classifies each candidate window by its actual `windowDurationMins` / `window_minutes` (≤ 600 min → 5h, ≥ 4320 min → weekly) and only falls back to the `primary`→5h / `secondary`→weekly naming convention when the duration is absent (legacy local files, the `rateLimitsByLimitId` view). `codex_rows` only emits a row for a scope whose window dict exists, so a plan with only a weekly window does not produce a phantom 5h row that would gate readiness to `no`.

### Claude Code

Preserve fallback order: API/cache/statusline/local project data. `--statusline` must keep caching stdin JSON for later use. API failure must fall back cleanly.

### GitHub Copilot

Tests should use `LLM_USAGE_COPILOT_CAPTURE_TEXT` or bounded timeout paths, not live Copilot state. Keep `LLM_USAGE_DISABLE_COPILOT=1` reliable. If footer parsing fails, report unavailable with a reason rather than inventing values.

For the real CLI (no `LLM_USAGE_COPILOT_CAPTURE_TEXT` / `LLM_USAGE_COPILOT_CAPTURE_CMD` fixture, not disabled), `read_copilot_live` asks the quota and billing REST sources first (about 1 s) and drives the PTY only when they have no answer, because the CLI no longer prints the monthly figure and the capture would always wait out its timeout. Fixtures keep the footer first.

The PTY capture is slow (up to `LLM_USAGE_COPILOT_TIMEOUT` seconds), so `read_copilot` serves a cached snapshot (`copilot-usage.json`, TTL `LLM_USAGE_COPILOT_CACHE_TTL`, default 300s) and revalidates it with a detached background capture. The fixture/override knobs above and `LLM_USAGE_COPILOT_CACHE_TTL=0` force the original synchronous capture; keep that bypass intact so tests stay deterministic.

The live CLI footer has changed shape over time: pre-1.0.57 printed ``Plan: N% used`` / ``Monthly: N% used`` (the *used* percentage); 1.0.57+ render ``Remaining reqs.: N%`` (the *remaining* percentage). 1.0.63+ also dropped the colon on the ``AI Credits`` line. The parsers must accept every shape; whichever figure is present gets converted to *used* percent so the dashboard's quota bar draws the right way.

The new CLI (>1.0.57) no longer surfaces a *monthly* figure at all — the only monthly signal is the per-session ``AI Credits`` counter and the token summary, neither of which represents the user's remaining monthly allowance. When the live footer is missing the monthly figure, `read_copilot_live` falls back to the GitHub ``premium_request/usage`` REST endpoint (``/users/{login}/settings/billing/premium_request/usage``), which always reports the current month's per-model premium request count and lets us draw a real quota bar instead of collapsing to ``unavailable``. The same GitHub-token precedence the Copilot CLI itself documents (``COPILOT_GITHUB_TOKEN`` > ``GH_TOKEN`` > ``GITHUB_TOKEN`` > ``gh auth token``) drives the request; no Copilot-specific credential is ever required. Override the plan with ``LLM_USAGE_COPILOT_PLAN`` (``pro`` / ``pro_plus`` / ``pro+`` / ``business`` / ``enterprise``) or the allowance directly with ``LLM_USAGE_COPILOT_MONTHLY_ALLOWANCE``.

### Kilo Code CLI

Tests should use the env-var fallback path (`LLM_USAGE_KILO_*`) and `LLM_USAGE_COPILOT_CAPTURE_TEXT`-style fixture overrides rather than live `kilo stats` capture. The reader tries `kilo stats` first (JSON or human-readable) — bound to the current calendar month via `kilo stats --days <days_since_month_start>` so the surfaced cost is month-to-date, not the all-time cumulative total — and falls back to:

* `LLM_USAGE_KILO_MODE` — `gateway` (default), `budget`, `byok`, `local`, `ungated`.
* `LLM_USAGE_KILO_BALANCE` — remaining credits/balance.
* `LLM_USAGE_KILO_CURRENCY` — currency or unit label.
* `LLM_USAGE_KILO_MIN_BALANCE` — minimum balance to consider usable (default 1).
* `LLM_USAGE_KILO_MONTHLY_BUDGET` / `LLM_USAGE_KILO_MONTHLY_SPENT` — budget pacing.
* `LLM_USAGE_KILO_MONTHLY_RESET_DAY` — day of month the budget resets (default 1).

When the row is a plain month-to-date spend row (gateway mode, no configured balance or budget) and Kilo's local database yields the exact cost, `kilo stats` is not run (it takes several seconds to start); the source reads `kilo db` and the currency defaults to `$` as the CLI prints it. A configured balance or budget, or no readable database, still runs the CLI.

Missing CLI in BYOK/local/ungated mode is `reason="missing-cli"`. Missing data in gateway mode is `reason="inconclusive-usage"`. Kilo is not forced into a fake session window; its only scope is `balance`, `budget`, or `ungated`.

### Route model

When the same provider can serve several underlying models with different capacity and cost semantics (e.g. Kilo selling `minimax-m3` as a prepaid gateway subscription, or Kilo/OpenCode running z.ai's `zai/glm-4.7` / `zai/glm-5.2`), use a route (`[routes.<id>]` in the config) instead of a plain provider. Routes are resolved by `llm_tools/routes.resolve_routes`. An explicit `[ralph].routes` list puts `ralph-robin` into route mode; in its absence the legacy provider rotation is used.

* `capacity.policy = "opaque"` → `name="subscription"`, `kind="opaque"`, no percent / reset. The route is ready when the launch CLI is on `PATH` and there is no local block; the table reads `Remaining = prepaid $20/mo`, `Guidance = ✓ usable`, `Resets in = -`.
* `capacity.policy = "delegate"` is the route-level successor to the legacy `providers.<x>.capacity_provider` setting. The provider-level setting still works (it is mapped to an implicit route with `capacity.policy = "delegate"`). This is the right policy for z.ai: the route launches Kilo (or OpenCode) with `--model zai/<model>` and gates, ranks, and suspends on the z.ai API's real `5h` / `weekly` windows.
* Cost policy is display metadata only: `included`, `fixed_subscription`, `metered_balance`, `metered_budget`, `free`, `external`, `unknown`. It never affects readiness.
* Local blocks for opaque routes live under `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/routes/blocks/<route_id>.json` (override with `LLM_TOOLS_LOCAL_BLOCK_DIR`). One corrupt or missing file is treated as "no block" so a one-off bad write cannot break the orchestrator.
* `llm-usage` renders route rows using the launch CLI in the Provider column and the route's pinned model in the Model column; the route id remains internal/JSON metadata. No progress bar is rendered for opaque / fixed-subscription rows.
* For Kilo routes only, the Model column strips a `<vendor>-coding-plan/` prefix down to `coding-plan/` (e.g. `minimax-coding-plan/MiniMax-M3` → `coding-plan/MiniMax-M3`, via `usage._shorten_kilo_model_label`). Kilo sells these gateway models simply as "Coding Plan"; the vendor prefix is Kilo's internal namespacing, not a user-facing name, and only eats into the narrow column. Other providers' model ids are untouched.
* A route's `model` is the launch model ralph-robin pins via `--model`. `ralph_robin.effective_model_for` reads the route's model in route mode (`route_id` resolved in `cfg.route_policies`); it does **not** read `cfg.policies` there (which is empty in route mode). This is what lets two routes sharing the `kilo` launch CLI select `minimax-m3` vs `zai/glm-5.2` — without it kilo would launch with no `--model` flag and fall back to its configured default model.
* `--routes` (and `[ralph].routes`) accept a mix of declared route ids **and** bare provider names. A bare provider resolves to an implicit route on its own CLI via `routes.route_or_implicit_provider` (declared route wins on id collision). This lets a rotation mix plain CLI launches with model-pinned routes — e.g. `--routes codex,claude,kilo-minimax-m3,kilo-zai-glm-52` burns down four independent capacity pools where the two kilo routes share one launch CLI. An id that is neither a declared route nor a known provider is a hard configuration error.

### z.ai (GLM 4.7 / GLM 5.2 via Kilo or OpenCode)

z.ai is a capacity-only provider. There is no `zai` CLI; the user-facing CLI is Kilo (or OpenCode) configured with the `zai/<model>` model id, and the truth source for capacity is `GET https://api.z.ai/api/monitor/usage/quota/limit`. Configure `ZAI_API_KEY` (or `LLM_USAGE_ZAI_API_KEY` for tests) and use a route with `provider = "kilo"` (or `opencode`), `model = "zai/glm-4.7"` (or `5.2`), and `capacity.policy = "delegate"` / `provider = "zai"` so `llm-scheduler` and `ralph-robin` can even-burn across the two GLM models while each one's 5h and weekly windows gate the rotation. The reader accepts an injected payload via `LLM_USAGE_ZAI_QUOTA_LIMIT_JSON` for hermetic tests; when the live API returns HTTP 401/403 it surfaces `not-authenticated` (and similarly for `rate-limited`, `subscription-required`, `network-error`) instead of the generic `inconclusive-usage`.

### MiniMax

The MiniMax provider is sourced from the `mmx` CLI (run `mmx quota show --output json`). The reader tries that first and falls back to a deterministic env-var schema for tests. It picks the `general` row from the `model_remains` array (other model rows are ignored) and exposes the same 5h/weekly reset-window shape as Claude Code and Codex, so the row renders and gates identically to the other two reset-window providers. The provider is hidden entirely from the table and `--json` output when the `mmx` binary is not on PATH and no env-var fallback is present.

The mmx CLI writes the JSON ``model_remains`` payload to **stdout** on success, but writes the error envelope ``{"error": {"code": N, "message": "..."}}`` to **stderr** (and exits non-zero) when the underlying API rejects the request. The reader parses stdout and stderr independently (stdout first, then stderr) so stderr warnings cannot corrupt valid quota JSON while stderr error envelopes are still recognised; the error message is classified into a stable reason (``subscription-required`` for "no active plan", ``not-authenticated`` for auth failures, ``rate-limited`` for 429, ``network-error`` for connection failures, ``quota-error`` otherwise) and surfaced in the table instead of the generic ``inconclusive-usage``.

Tests should use the env-var fallback path (`LLM_USAGE_MINIMAX_*`) and `LLM_USAGE_COPILOT_CAPTURE_TEXT`-style fixture overrides rather than live `mmx` capture. The reader tries `mmx quota show --output json` first and falls back to:

* `LLM_USAGE_MINIMAX_5H_PERCENT` — remaining percent for the 5h session window (0..100).
* `LLM_USAGE_MINIMAX_5H_RESET_EPOCH` — epoch seconds (or milliseconds) when the 5h window resets.
* `LLM_USAGE_MINIMAX_WEEKLY_PERCENT` — remaining percent for the weekly window.
* `LLM_USAGE_MINIMAX_WEEKLY_RESET_EPOCH` — epoch seconds (or milliseconds) when the weekly window resets.
* `LLM_USAGE_MINIMAX_MODEL` — which `model_remains` row to read (default `general`).
* `LLM_USAGE_MINIMAX_TIMEOUT` — `mmx quota show` timeout in seconds (default 10).

Missing CLI with no env-var fallback is `reason="missing-cli"`. The provider is allowed only when at least one of the two scopes (5h, weekly) has data; the reader does not invent a fake window.

## Scheduler invariants

* `llm-scheduler` gates on the same `llm_tools.common` provider readers as `llm-usage`; tests inject usage via `LLM_SCHEDULER_USAGE_JSON` and the command via `--command-template`, never live providers.
* A `rate-limited` decision (a known window with a real reset epoch) must wait for that reset, not proceed early.
* An *undeterminable* decision (`unavailable`, `inconclusive-usage`, `unsupported-window`) must never block forever: bound the wait with `--max-unavailable-wait`, then launch optimistically. See `is_undetermined_reason`.
* `--window` must be valid for the provider (copilot: auto/monthly; codex/claude: auto/5h/weekly). Reject other combinations in `validate_args`.
* Treat a provider launch as needing retry on non-zero exit, or on a clean exit whose output clearly signals a provider rate-limit/overload. Under Ralph and Bridge one non-zero exit is not retried: when the last lines of the output are the provider's usage-limit notice (`bridge_limit_notice.detect_limit_at_exit`), `submit_once` checks it before status 75 is applied, `judge_usage_limit` compares it with the provider's usage, read again, and sets `cfg.usage_limit`; Ralph then rotates at once. Usage near its limit confirms the notice (`rate-limited` block until the window's reset, no failure); capacity left contradicts it (no block, a failure); unknown usage (no answer in `USAGE_CHECK_SECONDS`, or only a sample from before the notice, which `LLM_USAGE_SAMPLES_SINCE` excludes) blocks for `routes.next_backoff_seconds` (doubled on a repeat, at most an hour) and is no failure, but `ralph_robin.UNKNOWN_LIMIT_SECONDS` (24 h awake, kept in the mission config key `unknown_limit_seconds`) of such launches without one that got further hold a Bridge mission and end a plain run. A notice about one model (`ReachedLimit.model`) is a failure without a block unless the run is pinned to that model. Text alone must never block a provider for longer. A native session is ended only by `bridge_limit_watch.LimitWatch`: the provider waits at its prompt, the notice is the newest content, and usage confirms the limit, or is unknown on two reads with the screen unchanged for 60 s and no typed draft; after contradicting usage only a confirmed re-read ends it. Keep `output_is_retryable` patterns specific so ordinary successful agent output is not re-submitted. The synthetic autonomy-abort status `75` is different: do not retry the same provider session inside `llm-scheduler`. When status `75` lands on a route (idle timeout, blocked prompt, hung tool call, or an opaque provider whose backend silently 429s), `submit_once` persists a route runtime block with `reason="autonomy-abort"` and the standard `LLM_TOOLS_LOCAL_BLOCK_BACKOFF` window so ralph-robin rotates away from the failing route instead of burning another full idle window on it. The block is honoured by the opaque-route decision path (`routes.is_locally_blocked`) and a successful subsequent run clears it.
* Under `--wake`, arm at most one OS wake timer per distinct, far-enough target (`log_wake_plan` lead guard + `WAKE_ARMED_TARGET`); never one per poll iteration.
* Never log secrets; prompt copies live under the run dir with `600`/`700` perms.
* Fresh mode on an interactive terminal runs the provider CLI in its normal interactive form on a PTY wired directly to that terminal via `script(1)` (`resolve_attach_mode`, `ATTACHED=1`): output, stdin, resizes, and Ctrl-C must behave exactly as a direct CLI launch. Headless fresh mode (no TTY, `--headless`, `LLM_SCHEDULER_HEADLESS=1`, or `LLM_SCHEDULER_NO_STREAM=1`) keeps the non-interactive provider commands and streams the child output live to the scheduler's stdout (and through `ralph-robin` to the invoking terminal) unless `LLM_SCHEDULER_NO_STREAM=1`. Both paths write the ANSI-cleaned copy to `attempt-N.out`. Attached runs never retry on a clean exit or user cancel (130/143) and skip the rate-limit phrase grep, since interactive screen content can legitimately mention rate limits. Headless runs must abort with status `75` when a blocking prompt UI is detected, when question-like output stalls, or when there is no output progress past `LLM_SCHEDULER_IDLE_TIMEOUT`; `ralph-robin` must treat status `75` as a reason to re-evaluate rotation, not as a final failure after the first provider. Tests extract the run dir from the `logs written to` stdout line, never via `awk '{print $NF}'` over all lines.
* Ralph must prepend provider-aware runtime context before launching a selected provider. That context must identify the selected provider, list latest usage decisions, and override stale provider-specific handoff/scheduler instructions in the original prompt so Codex does not hand off merely because Claude is exhausted, and vice versa.
* `llm-usage` reads providers concurrently (`ProviderReads`). An interactive one-shot draws the table after `LLM_USAGE_FIRST_TABLE_WAIT` seconds with unfinished providers as `reading…` (no Ready, Guidance, Resets or `Total` row) and redraws in place when they finish; it never shows a stale snapshot as fresh. JSON, pipes and `--watch` wait for every provider. A terminal one-shot reads in-process rather than starting an ephemeral sampler; piped and JSON runs still use it.
* A Claude Code folder-trust prompt that the operator declined (non-zero exit within 15 minutes, output ends with the prompt and `No, exit`) makes `submit_once` return `common.OPERATOR_DECLINED_STATUS` (76). Callers do not retry it. In Bridge the task is held BLOCKED with a `provider-declined` event until `/start` releases it; outside Bridge `ralph-robin` stops.
* Every provider is actively refreshed on read; `stale-usage` is a bug to display except for a known authentication or CLI-startup problem. Caches are bounded by a freshness window (TTL); never display a snapshot past its TTL — refresh it first (the Copilot reader waits for the in-flight capture rather than serving a stale snapshot and refreshing "for next time"). Active network refreshes retry a bounded number of times (`LLM_USAGE_LIVE_FETCH_RETRIES`) so a transient blip (e.g. a network stack still settling right after resume) does not degrade to `stale-usage`. Both legs of the Claude OAuth read — the usage fetch *and* the token refresh — carry that retry budget; the refresh is the leg that matters after a long suspend, because the access token has usually expired by the time the machine wakes.
* Stale-usage recovery is the backstop that makes the above guarantee hold: when a read still resolves to `stale-usage` *and* a live acquisition path exists (Claude OAuth credentials present, or the Codex app-server reachable: CLI installed + authenticated), `common.recover_stale_with_live_retry` re-drives the whole live read with bounded exponential backoff (`stale_recovery_schedule`) before ever surfacing stale numbers. This is what prevents the tool from passively waiting for the underlying CLI to refresh its own artifacts — it proactively re-acquires. The retry budget is empty when `LLM_USAGE_LIVE_FETCH_RETRIES=0` (tests) and when no live path exists (genuinely offline / unauthenticated), so a truly unreachable provider still returns promptly and `stale-usage` reaches the user only under genuinely exceptional circumstances. Mirror this for any new provider with a live query: gate recovery on a "live path available" predicate and reuse the shared helper.
* Copilot surfaces a `monthly` row for the included credit allowance (parsed from the CLI footer `Plan: N% used` / `Remaining reqs.: N%` / `Monthly: N% used`, depending on CLI release) and a `spend` row showing additional ("add-on") usage — the dollar amount billed beyond the allowance, rendered as a left-aligned amount. The new Copilot CLI (>1.0.57) no longer surfaces the monthly figure in its footer; the live reader falls back to GitHub's `premium_request/usage` REST endpoint (`/users/{login}/settings/billing/premium_request/usage`), which always reports the current month's per-model premium request count, summed against the plan's monthly allowance (300 for Pro, 1500 for Pro+, etc.) to draw a real quota bar. The primary monthly source is now the Copilot service's own quota snapshot (`GET /copilot_internal/user` → `quota_snapshots.premium_interactions`), which reports the exact `percent_remaining` and the real per-plan `entitlement` (e.g. 1500 for Pro+) — this avoids the denominator guess that the per-credit billing sum forced once GitHub switched the `premium_request/usage` metric from integer `requests` to fractional `ai-credits`. The `premium_request/usage` sum remains the fallback when the quota endpoint is unavailable. The add-on figure comes from the GitHub billing REST API (`/users/{login}/settings/billing/usage`, summing the current month's `netAmount` for `product == "copilot"`). Both readers reuse an already-present GitHub token (`COPILOT_GITHUB_TOKEN` > `GH_TOKEN` > `GITHUB_TOKEN`, then `gh auth token`) so no Copilot-specific credential is ever required; with no token the rows fall back to whatever the live CLI footer / cache reported, never fabricated. Both reads are isolated and cached (`LLM_USAGE_COPILOT_ADDON_TTL` / `LLM_USAGE_COPILOT_MONTHLY_TTL`): they ride in `model_scopes` (display-only) so they never gate provider readiness, and a transient billing-API failure degrades to the last cached figure. The `$5` budget *limit* is web-UI-only (no REST API exposes it), so only the spent amount is shown. The plan allowance can be overridden with `LLM_USAGE_COPILOT_PLAN` (one of `pro` / `pro_plus` / `pro+` / `business` / `enterprise` / `free`) or pinned directly with `LLM_USAGE_COPILOT_MONTHLY_ALLOWANCE`.
* Burn-rate / remaining-time estimation despikes isolated single-sample outliers before anchoring to the current window. A lone bad reading and its recovery must not be mistaken for a window reset (which would discard real history and surface a spurious "no rate data"). Internally the guidance classifier still emits the `unknown` severity when there is genuinely no consumption to forecast (a window at 100%) or the scope has no time-based pace (balance/ungated); the renderer shows that as a blank cell (see calm-placeholder policy below).
* Calm-placeholder policy for the usage table: a cell with nothing to report is left blank, never filled with a dash or a "no rate data" placeholder. This applies to Guidance with `unknown` severity (`render_guidance_info`), `Resets in` for non-resetting scopes (`format_reset`), and `Remaining Time` when N/A (`row_values`). The one deliberate exception is a genuine "could not measure" state, which is surfaced as the single word `unavailable` in the Remaining column — that is information the user must see, not an empty cell. Keep that distinction: blank means "not applicable", `unavailable` means "we tried and failed".
* Monetary spend rows render consistently with quota rows — the amount sits on the left (never a right-aligned `spent $X`), under the `spend` scope label so they read as cost and stay visually distinct from a funded `balance` row. With an overall `[budget]` configured (or `LLM_USAGE_MONTHLY_BUDGET`), a bar follows showing each provider's spend as a share of that single budget (`█` spent · `░` budget left, the opposite fill of quota bars, coloured green→red by `spend_color_code`, the bar capped full while the `% of $B` guidance shows any overage). `budget_total_row` appends a bottom row summing all same-currency spend whenever there is any — labelled `Budget` (with the bar + month-end reset) when a budget exists, else `Total`. Spend rows carry `remaining=1.0` so an available provider stays `Ready` without the cost figure gating rotation. `budget_total_row` only sums rows that carry a known future `reset_epoch` (a bounded cycle); lifetime/cumulative spend rows whose window cannot be bounded are intentionally excluded so a long-running CLI install does not inflate the cross-provider monthly total. Conservative beats fabricated when reporting money.

## Suspend/wake reliability

`ralph-robin` and `llm-sleep-soak` share one hardened suspend path, `common.suspend_with_wake`, behind a feature-detected backend seam (`common.power_backend`; `systemd` today). Keep this portable: detect capabilities with `have_cmd`, never branch on distro strings, and degrade to an in-process wall-clock wait (machine stays awake) when a capability is missing. A future macOS backend should implement the same primitives (`caffeinate`, `pmset schedule wake`) without touching callers.

* Hold a logind `idle` inhibitor (`common.IdleSuspendInhibitor`, via `systemd-inhibit --what=idle`) for the whole run so a desktop idle timer (KDE PowerDevil, GNOME, logind `IdleAction`) cannot suspend the machine mid-work with no wake armed. An `idle` inhibitor must NOT block an explicit `systemctl suspend`, so the orchestrator keeps control of its own deliberate suspends. The lock is pipe-backed so it releases on process exit/crash; `LLM_TOOLS_NO_INHIBIT=1` disables it (tests set this).
* Never suspend without a wake armed. Arm via `rtcwake -m no` when privileged (verifiable by reading back `/sys/class/rtc/rtc0/wakealarm`), else a `systemd-run --user` `WakeSystem=true` timer. If arming fails, do not suspend — fall back to an awake wait.
* Verify wakes by behaviour: after resume, compare the wall clock to the target (`LLM_TOOLS_SUSPEND_DRIFT_TOLERANCE`). A wake that lands far from target is unreliable; ralph latches to awake-only for the rest of the run rather than risk repeating it.
* Cap churn: a minimum awake interval between suspends (`LLM_RALPH_MIN_AWAKE_SECONDS`) and an optional per-run cap (`LLM_RALPH_MAX_SUSPENDS`) keep flaky hardware from being cycled repeatedly while unattended. The interval counts from the last resume in the ledger, whichever process suspended.
* Several controllers: `common.wake_planner_lock` is held until the resume is observed; everyone else gives up after 2 s with `WakePlannerBusy` and waits awake. `bridge_power.other_waits` keeps the machine awake while another live controller does more than wait for a known reset.
* Durable ledger: write a fsync'd `suspend_start` (with the kernel boot ID and `/sys/power/suspend_stats/success`) before `systemctl suspend` and a `suspend_done` after resume. The done record is written as soon as the resume is observed, so an early wake (USB keyboard, lid; `early_by_seconds`, wake source from `pm_wakeup_irq` and `/sys/class/wakeup`) and a process that is stopped after resume both leave one; only a wake later than the drift tolerance is `reliable: false`. On startup both tools call `common.reconcile_suspend_ledger`: a start with no done and the same boot ID is closed (`process-ended-after-resume`, no warning); a different boot ID is the wedge fingerprint and warns on every start, naming the cycle, until its lines are deleted; an older entry without a boot ID is treated as same-boot when it is after this boot's start and otherwise reported once and closed as `legacy-unverified`. A cycle is left alone while the planner lock is held (in flight).
* `--watchdog` is opt-in recovery for a wedged resume (arm a hardware watchdog across suspend so a hang reboots the box). It needs a usable `/dev/watchdog` and a watchdog that keeps counting across S3; absent that it is a logged no-op. Document the limitation, never hard-fail.
* `LLM_SCHEDULER_NO_ACTUAL_SUSPEND=1` simulates a perfect cycle (no real sleep) so the orchestration is testable; tests must never actually suspend the host. Codex refreshes via the `codex app-server` JSON-RPC `account/rateLimits/read` method (live, turn-free), then a cached payload, then the local `~/.codex/sessions` JSONL. A missing `codex` binary reports `missing-cli`; absent `~/.codex/auth.json` credentials report `not-authenticated`. Mirror this contract for any new provider: prefer a live query, fall back to cache/local, and surface an auth/startup reason rather than old numbers.

## Environment knobs

Important knobs that tests or users may rely on:

* `CLAUDE_CODE_OAUTH_TOKEN` (long-lived OAuth token from `claude setup-token`; when set, the Claude usage reader uses it directly and skips the file-based OAuth refresh path — useful when `~/.claude/.credentials.json` is missing the refresh token)

The Claude usage reader is strictly non-interactive: it never prompts and never drives `claude auth login`. When the OAuth access token is rejected and there is no usable refresh token (the one state the in-process refresh cannot recover), it does **not** ask the user to re-auth; it degrades to the most recent cached API usage, then the local `~/.claude/projects` snapshot. Re-authentication is owned by Claude Code itself — it rewrites `~/.claude/.credentials.json` whenever it is used, so a later read picks up the fresh credentials with no action from the dashboard.

Copilot readiness accounts for pay-as-you-go: once the included monthly allowance is spent, Copilot is still "ready" while overage is funded. GitHub does not expose the premium-request spending limit via API, so "funded" is established either from a declared limit (`[copilot] monthly_spend_limit`, with `LLM_USAGE_COPILOT_SPEND_LIMIT` headroom checked against the month's billed `netAmount`) or auto-detected when GitHub billing already shows overage being charged this month. With neither signal, Copilot stays gated by the allowance (Ready=no). The exhausted-but-funded allowance row shows `pay-as-you-go` (or `pay-as-you-go $spent/$limit`) in the Guidance column instead of a misleading runout/pace hint.

* `LLM_USAGE_COPILOT_SPEND_LIMIT` / `LLM_USAGE_COPILOT_SPEND_CURRENCY` (Copilot pay-as-you-go monthly spend limit + its symbol; env overrides the `[copilot]` config table; a positive limit keeps Copilot ready while billed overage stays under it)
* `LLM_USAGE_NO_COLOR`
* `LLM_USAGE_SHOW_SOURCE`
* `LLM_USAGE_SHOW_REMAINING_TIME`
* `LLM_USAGE_SHOW_CODEX_SPARK`
* `LLM_USAGE_NOW_EPOCH`
* `LLM_USAGE_MAX_FILES`
* `LLM_USAGE_TAIL_LINES`
* `LLM_USAGE_LOCAL_SNAPSHOT_MAX_AGE` (seconds before active/unknown Codex/Claude local snapshots are reported as stale; capped at 60; non-positive/invalid values fall back to 60)
* `LLM_USAGE_SAMPLES_SINCE` (internal: epoch seconds; a reader ignores cached or local Claude and Codex samples from before it; set in the environment of the usage check after a usage-limit notice, unset otherwise)
* `LLM_USAGE_LIVE_FETCH_RETRIES` (extra attempts for active-refresh network reads before falling back; default 2; tests pin 0; also gates stale-usage recovery off entirely when 0)
* `LLM_USAGE_LIVE_FETCH_RETRY_DELAY` (seconds between live-fetch retries; default 0.5)
* `LLM_USAGE_LIVE_FETCH_RETRY_MAX_DELAY` (maximum in-process wait before retrying a Claude usage HTTP 429; default 10s; longer Retry-After delays are persisted instead of shortened)
* `LLM_USAGE_CLAUDE_RATE_LIMIT_CACHE_MAX_AGE` (maximum age of a Claude API sample served during usage-endpoint HTTP 429 cooldown; default 300s)
* `LLM_USAGE_STALE_RECOVERY_ATTEMPTS` (max full-read re-drives when a result would otherwise be `stale-usage` and a live path exists; default 4)
* `LLM_USAGE_STALE_RECOVERY_DELAY` (initial backoff seconds between stale-recovery re-drives; default 0.5; doubles each attempt)
* `LLM_USAGE_STALE_RECOVERY_MAX_DELAY` (cap for the stale-recovery backoff; default 4.0)
* `LLM_USAGE_STALE_RECOVERY_MAX_WAIT` (wall-clock cap on total stale-recovery time, since each re-drive carries its own network timeout; default 20.0s)
* `LLM_TEST_STRICT_RUNTIME_GUARD` (test-only: set to `1` to make the pytest session guard fail on any new non-listening entry in the real `$XDG_RUNTIME_DIR/llm-bridge` or `/tmp/lb-<uid>`; by default only attributable escapes and leaked `_controller` processes fail, because other suites may run concurrently. Every test already gets a private short `XDG_RUNTIME_DIR` under `/tmp/lbt-*`)
* `LLM_BRIDGE_STATE_DIR` (Bridge state directory; default `${XDG_STATE_HOME:-$HOME/.local/state}/llm-tools/llm-bridge`)
* `LLM_BRIDGE_CODEX_APP_SERVER_CMD` (test/local override for the bounded read-only native agent observer; defaults to the installed `codex app-server`)
* `LLM_BRIDGE_OPERATOR_CONFIG` (internal: the operator's config path, set by a controller before it points `LLM_TOOLS_CONFIG` at the mission's saved copy; notification settings are read from it)
* `LLM_BRIDGE_THEME` (`dark`, `light`, `high-contrast`, `neutral` or `mono`; `dark`/`light` also fix the background; wins over `[bridge.theme] name`)
* `LLM_BRIDGE_BACKGROUND` (`dark` or `light`; the terminal background when the theme name does not fix it; Bridge exports the detected value so a tmux station inherits it)
* `LLM_BRIDGE_COLOR_<ROLE>` (override one Bridge colour role with an SGR string, hex colour or colour name; applied after `[bridge.theme.roles]` and `LLM_TOOLS_COLOR_<ROLE>`)
* `LLM_BRIDGE_ASCII` (any value but empty, `0`, `false`, `no` or `off` forces the ASCII glyph set; without it Bridge also uses ASCII when `LC_ALL`, `LC_CTYPE` or `LANG` is `C` or `POSIX` as the user set it, even though Python coerces that locale to UTF-8 (PEP 538); `llm-bridge theme` shows the active set)
* `LLM_BRIDGE_NO_OSC` (any value but empty, `0`, `false` or `no` skips the OSC 11 terminal-background query)
* `LLM_BRIDGE_NO_SIGNIN_CHECK` (any value but empty, `0`, `false` or `no` skips the offline "installed but not signed in" warning `mission create` and `start --providers/--routes` print on stderr; the test suite sets it so results do not depend on the developer's home)
* `LLM_BRIDGE_OSC_TIMEOUT_MS` (how long to wait for the OSC 11 answer, in milliseconds; clamped to 10–1000)
* `LLM_BRIDGE_FINISH_<PROVIDER>` (replace the exit command `llm-bridge finish` types into a native provider, e.g. `LLM_BRIDGE_FINISH_CODEX=/exit`; defaults `/exit` for Claude Code and Copilot, `/quit` for Codex)
* `TEST_TIMEOUT_SCALE` (test-only: multiplier for test polling deadlines, subprocess timeouts and fixed fake-CLI delays; default 1.0)
* `LLM_TOOLS_NO_INHIBIT` (set to `1` to skip the logind idle inhibitor `ralph-robin`/soak hold during a run; tests set this)
* `LLM_TOOLS_LOCAL_BLOCK_DIR` (override the per-route local block directory; default `${XDG_CACHE_HOME:-$HOME/.cache}/llm-tools/routes/blocks`)
* `LLM_TOOLS_LOCAL_BLOCK_BACKOFF` (default backoff in seconds for an opaque route runtime block when no `retry-after` hint is present, and for a usage-limit notice that the usage data cannot confirm; default 300)
* `LLM_TOOLS_RTC_WAKEALARM` (override the RTC wakealarm sysfs path; default `/sys/class/rtc/rtc0/wakealarm`; mainly tests)
* `LLM_TOOLS_BOOT_ID_FILE` (override `/proc/sys/kernel/random/boot_id`, the boot ID recorded in the suspend ledger; tests)
* `LLM_TOOLS_SYS_ROOT` (override `/sys` for the wake-source and `suspend_stats` reads in the suspend ledger; tests)
* `LLM_TOOLS_WATCHDOG_DEVICE` (watchdog device path for `--watchdog`; default `/dev/watchdog`)
* `LLM_TOOLS_NO_WATCHDOG` (set to `1` to make `--watchdog` a no-op even when a device exists)
* `LLM_TOOLS_SUSPEND_DRIFT_TOLERANCE` (seconds a wake may land from target and still count as reliable; default 90, floored at 5)
* `LLM_TOOLS_WAIT_POLL_SECONDS` (wall-clock poll chunk for `common.wall_clock_wait_until`; default 30)
* `LLM_TOOLS_FAILURE_BACKOFF_BASE` / `LLM_TOOLS_FAILURE_BACKOFF_MAX` (seconds; the n-th consecutive non-rate-limit failure (non-zero exit, crash, status 75) of the same provider or route delays its next launch by `min(max, base * 2**(n-1))`; defaults 30 and 900; base 0 disables; env wins over `[ralph] failure_backoff_base`/`failure_backoff_max`; a success resets the count; other ready providers are not delayed and known rate-limit resets keep their own wait; `HARD_FAIL_ABORT_STREAK` still bounds the count)
* `LLM_RALPH_MIN_AWAKE_SECONDS` (minimum awake time between machine suspends; default 60)
* `LLM_RALPH_MAX_SUSPENDS` (max machine suspends per run; default 0 = unlimited)
* `LLM_SCHEDULER_SUSPEND_MIN_LEAD` (minimum lead before arming a wake / suspending; default 120)
* `LLM_USAGE_PROVIDER_PARALLELISM` (provider reader fan-out concurrency for `llm-usage`; default is CPU cores)
* `LLM_USAGE_FIRST_TABLE_WAIT` (seconds an interactive one-shot `llm-usage` waits before drawing the table with unfinished providers shown as `reading…`, then redraws in place; default 3; `0` waits for every provider; JSON, pipes and `--watch` always wait)
* `LLM_USAGE_PROVIDERS` (comma-separated providers enabled for all tools; overrides `[usage].providers`, resolved by `config.enabled_providers`; an unknown name or empty list exits with status 2. `llm-usage` skips unlisted providers, omits them and routes on an unlisted launch CLI from the table, and reports `reason:"hidden"` in JSON; `ralph-robin` drops rotation entries whose launch CLI is unlisted; `llm-scheduler` refuses an unlisted `--provider`)
* `LLM_USAGE_NO_SERVICE` (set to `1` to bypass the local `llm-usage` service and read providers directly; tests set this except service-specific cases)
* `LLM_USAGE_SERVICE_INTERVAL` (continuous `llm-usage` service refresh interval in seconds; default 60)
* `LLM_USAGE_NO_PROGRESS` (set to `1` to suppress the ephemeral stderr refresh spinner; it is also auto-suppressed when stderr is not a TTY)
* `LLM_USAGE_MONTHLY_BUDGET` (overall monthly spend budget; turns `spent $X` rows into coloured progress bars and adds the `Budget` total row; overrides the `[budget].monthly` config key)
* `LLM_USAGE_BUDGET_CURRENCY` (display symbol for the budget; default `$`; overrides `[budget].currency`)
* `LLM_USAGE_CODEX_TIMEOUT` (seconds to wait for the `codex app-server` rate-limit handshake; default 15)
* `LLM_USAGE_DISABLE_CODEX_APP_SERVER` (set to `1` to skip the live Codex app-server refresh and use only the cache/local fallback; used by tests for hermetic runs)
* `LLM_USAGE_CODEX_APP_SERVER_CMD` (override the `codex app-server` command, e.g. a fake server in tests)
* `LLM_USAGE_CODEX_RATE_LIMITS_JSON` (inject a raw `account/rateLimits/read` payload, bypassing the subprocess; used by tests)
* `LLM_USAGE_LOG_TAIL_LINES`
* `LLM_USAGE_REMAINING_TIME_STALE_MULTIPLIER`
* `LLM_USAGE_REMAINING_TIME_MAX_STALE_SECONDS`
* `LLM_USAGE_DISABLE_COPILOT`
* `LLM_USAGE_COPILOT_TIMEOUT`
* `LLM_USAGE_COPILOT_CAPTURE_TEXT`
* `LLM_USAGE_COPILOT_CAPTURE_CMD`
* `LLM_USAGE_COPILOT_CACHE_TTL` (seconds a cached Copilot snapshot stays fresh; 0 forces synchronous capture)
* `LLM_USAGE_COPILOT_REFRESH_WAIT` (seconds to wait for a background Copilot refresh before serving stale data)
* `LLM_USAGE_COPILOT_CWD`
* `LLM_USAGE_COPILOT_CAPTURE_CWD`
* `LLM_USAGE_COPILOT_MONTHLY_RESET_OFFSET_DAYS`
* `LLM_USAGE_DISABLE_COPILOT_ADDON` (set to `1` to skip the GitHub-billing add-on reader; tests set this)
* `LLM_USAGE_COPILOT_ADDON_TTL` (seconds the cached Copilot add-on $ figure stays fresh; default 900)
* `LLM_USAGE_COPILOT_ADDON_USAGE_JSON` (inject a GitHub billing `usage` payload, bypassing all network access; used by tests)
* `LLM_USAGE_COPILOT_ADDON_LOGIN` (override the GitHub login lookup for the add-on billing query; mainly tests)
* `LLM_USAGE_DISABLE_COPILOT_MONTHLY` (set to `1` to skip the GitHub `premium_request/usage` monthly fallback without disabling the add-on spend row; tests set this)
* `LLM_USAGE_COPILOT_MONTHLY_TTL` (seconds the cached Copilot monthly used-percent figure stays fresh; default 600)
* `LLM_USAGE_COPILOT_PREMIUM_REQUEST_USAGE_JSON` (inject a GitHub `premium_request/usage` payload, bypassing all network access; used by tests)
* `LLM_USAGE_COPILOT_QUOTA_JSON` (inject a `/copilot_internal/user` quota-snapshot payload, bypassing all network access; used by tests for the primary monthly source)
* `LLM_USAGE_COPILOT_PLAN` (override the resolved plan name for the monthly allowance lookup; one of `pro`, `pro_plus` / `pro+`, `business`, `enterprise`, or `free`)
* `LLM_USAGE_COPILOT_MONTHLY_ALLOWANCE` (override the resolved per-month premium-request allowance, in requests; pins the denominator for the quota bar to a custom / enterprise contract)
* `COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN` (GitHub token the add-on and monthly readers reuse, in this precedence; falls back to `gh auth token`. Never required — absent a token the add-on row is simply omitted and the monthly figure falls back to the live CLI footer)
* `ZAI_API_KEY` / `LLM_USAGE_ZAI_API_KEY` (z.ai bearer token for the live `https://api.z.ai/api/monitor/usage/quota/limit` quota read; the test override beats the primary env so a fixture can isolate)
* `LLM_USAGE_ZAI_MODEL` (display-only GLM pin, e.g. `zai/glm-4.7`; the model itself is selected by the route's `model` field, not this env var)
* `LLM_USAGE_ZAI_5H_PERCENT` / `LLM_USAGE_ZAI_5H_RESET_EPOCH` / `LLM_USAGE_ZAI_WEEKLY_PERCENT` / `LLM_USAGE_ZAI_WEEKLY_RESET_EPOCH` (hermetic env-var fallback for the 5h and weekly reset windows when no API call can be made; reset epoch accepts seconds or milliseconds)
* `LLM_USAGE_ZAI_TIMEOUT` (HTTP timeout in seconds for the live quota call; default 10)
* `LLM_USAGE_ZAI_QUOTA_LIMIT_JSON` (inject a fully-formed `/api/monitor/usage/quota/limit` payload — or a `{5h, weekly}` shape — bypassing all network access; used by tests)
* `LLM_SCHEDULER_PRE_SUSPEND_CONFIRMATION_SECONDS`
* `LLM_SCHEDULER_NO_STREAM` (disable live pass-through of the child CLI output to stdout in fresh mode; also forces headless commands)
* `LLM_SCHEDULER_HEADLESS` (force the non-interactive provider command and captured PTY even on a terminal)
* `LLM_SCHEDULER_USAGE_JSON` (test: inject a usage snapshot)
* `BRIDGE_COORDINATOR_BIN` (path of the `bridge-coordinator` binary used by the cross-component tests and by `scripts/bridge_soak.py` and `scripts/bridge_chaos.py`; default: `coordinator/target/{release,debug}/bridge-coordinator`; `BRIDGE_REQUIRE_COORDINATOR=1` makes a missing binary a failure instead of a skip)
* `SOAK_PROVIDER_SEED` / `SOAK_PROVIDER_MIX` / `SOAK_PROVIDER_SPEED` / `SOAK_PROVIDER_LINES` / `SOAK_PROVIDER_FORCE` (test: behaviour of the fake provider `scripts/bridge_soak_provider.py` that the soak and chaos harnesses launch; `SOAK_PROVIDER_FORCE` is one of `output`, `question`, `ratelimit`, `crash`; the harness sets the others per worker)
* `CHAOS_CLOCK_OFFSET_FILE` (test: file holding a number of seconds that `scripts/chaos_clock_shim.c`, preloaded into the coordinator with `LD_PRELOAD`, adds to wall-clock time; used by the `clock-jump` fault of `scripts/bridge_chaos.py`)
* `LLM_SCHEDULER_USAGE_JSON_FILE` (demo/test: path of a file with the same JSON, read again on every call so a long-running process such as a Bridge controller sees capacity change over time; wins over `LLM_SCHEDULER_USAGE_JSON`, which is used when the file is missing or empty; unset by default; used by `scripts/bridge_demo.py --storyboard limits`)
* `LLM_SCHEDULER_NO_ACTUAL_SUSPEND` (test: skip the real `systemctl suspend`)
* `LLM_SCHEDULER_PTY_TIMEOUT` (headless fresh-process launch timeout, seconds; attached terminal runs have no timeout)
* `LLM_SCHEDULER_IDLE_TIMEOUT` (headless idle watchdog; abort when no output progress is seen for this many seconds; 0 disables)
* `LLM_SCHEDULER_QUESTION_IDLE_TIMEOUT` (headless question watchdog; abort when question-like output stops progressing for this many seconds; 0 disables)
* `LLM_SCHEDULER_TMUX_TIMEOUT` (tmux completion timeout, seconds)
* `LLM_SCHEDULER_WAKE_MIN_LEAD` (min seconds before a target to bother arming an OS wake timer)
* `LLM_TOOLS_COLOR_<ROLE>` (override one Ralph/scheduler ANSI SGR color role; roles: `BRAND`, `INFO`, `OK`, `WARN`, `ERROR`, `DIM`, `DIFF_ADD`, `DIFF_REMOVE`, `DIFF_HUNK`, `COMMAND`, `TOOL`, `STDERR`, `HEADING`)
* `LLM_TOOLS_SYMBOL_<ROLE>` (override one Ralph/scheduler UTF-8 symbol role; same roles as `LLM_TOOLS_COLOR_<ROLE>`)
* `LLM_TOOLS_NO_SYMBOLS` (disable Ralph/scheduler live-output symbols while keeping color enabled)
* `LLM_TOOLS_RALPH_ROBIN_ACTIVE` (internal/inherited guard: provider subprocesses launched by `ralph-robin` set this to prevent child `llm-scheduler --suspend-until-ready` calls from suspending outside Ralph's all-providers-exhausted decision)
* `LLM_TOOLS_RALPH_ROBIN_SELECTED_PROVIDER` (internal/inherited context: provider selected by Ralph for the current child run)
* `LLM_TOOLS_RALPH_ROBIN_PROVIDERS` (internal/inherited context: comma-separated Ralph rotation for the current child run)
* `LLM_TOOLS_RALPH_ROBIN_ALLOW_SUSPEND` (internal/test bypass for the inherited Ralph suspend guard)

Document any new user-facing or test-facing variable here and in `README.md` when appropriate.

## Test strategy

Prefer deterministic fixture tests over live provider calls. Tests must not require real Codex, Claude, Copilot, credentials, network access, or the user's actual home directory.

When changing behavior:

1. Add or update the narrowest fixture assertion.
2. Run a targeted command for the changed path.
3. Run `python -m pytest -q -n 6` (full suite in parallel; see Parallelism below).
4. Run coverage and require at least 85% total coverage: `COVERAGE_PROCESS_START=$PWD/pyproject.toml python -m coverage run -m pytest -n 6 && python -m coverage combine && python -m coverage report --fail-under=85`. The serial form `python -m coverage run -m pytest` gives the same numbers, only slower. `COVERAGE_PROCESS_START` is needed with `-n` so that the xdist worker processes are measured too (`sitecustomize.py` starts measurement in them).
5. Update `README.md` for user-visible changes.

Who runs what: a local full run uses `python -m pytest -n 6`. The lead runs the full suite and the coverage gates once per merged batch. Subagents run the targeted test files for their change plus the fast inner loop (below), not the full suite or coverage.

Always invoke coverage as `python -m coverage ...`, never as the bare `coverage` script. The script's shebang pins the interpreter it was installed with (on this host `~/.local/bin/coverage` runs `/usr/bin/python3.12`), while `python` and the packages the tests import (for example PIL's C extension) belong to a different interpreter. Under the bare script `tests/test_bridge_demo_limits.py` fails with `ImportError: cannot import name '_imaging' from 'PIL'`. `python -m coverage` measures the same interpreter that `python -m pytest` uses. CI runs the same form. The Bridge gate is `python -m coverage report --include='llm_tools/bridge*.py,llm_tools/terminal.py' --fail-under=90`.

Do not consider work done, even for small changes, unless the coverage gate has run and passed at `--fail-under=85`. If `coverage` is not installed in the active interpreter, use a temporary virtual environment or otherwise report the dependency/environment blocker explicitly.

### Test speed, markers and parallel runs

* `tests/conftest.py` tags tests automatically (`pytest_collection_modifyitems`, from `tests/markers.json`) with the markers `tmux` (real tmux server), `pty` (real pseudo-terminal), `subprocess` (real child CLIs/controllers) and `slow`. The markers are registered in `pyproject.toml`.
* The markers come from the measured manifest `tests/markers.json`. Regenerate it after adding tests that start real processes, PTYs or tmux: `python -m pytest --record-markers` (serial full run, about 5 minutes). A test missing from the manifest is unmarked, so it runs in the fast loop; markers never skip anything on their own.
* Chaotic-input tests: `tests/fuzz/` (seeded generators, fake curses windows, targets), `tests/test_bridge_fuzz.py` (fixed seeds, marker `fuzz`), `tests/test_bridge_fuzz_pty.py` (real-terminal noise) and `tests/test_bridge_fuzz_regressions.py` (one test per defect found). The long-running runner is `python scripts/bridge_fuzz.py --seconds N --seed S --target NAME`; `--case TARGET:SEED` replays a case. See `docs/llm-bridge/operations.md` (Testing with chaotic input). Standard library only: do not add Hypothesis or Atheris.
* Fast inner loop while developing (in-process tests only, about 30 seconds): `python -m pytest -q -m "not tmux and not pty and not subprocess and not slow and not fuzz"` (the seeded fuzz tests add about a minute and are excluded from it). CI and the completion gates still run the full suite and both coverage gates (CI runs them with `-n auto`).
* Process hygiene (`tests/process_hygiene.py`, wired into the autouse `_private_runtime_dir` fixture): a test that leaves a live process behind is stopped (SIGTERM, then SIGKILL) and fails at teardown. A process counts as the test's only when its PID is new since the test started and it is a direct child of pytest or references the test's `tmp_path` or private runtime dir in its environment, cwd or command line; nothing is matched or killed by program name. Each runtime dir records its owning pytest PID and start time in `.owner`; at session start, processes referencing the runtime dir of a dead session (or of an ownerless dir older than 30 minutes) are stopped and the dir is removed. Start PTY children with `start_new_session=True` and stop them with `process_hygiene.terminate_process_tree` in `finally`.
* Real-state guard (`tests/state_guard.py`, wired into `pytest_sessionstart`/`pytest_sessionfinish`): the session records the missions in the operator's real Bridge databases (`LLM_BRIDGE_STATE_DIR` and `${XDG_STATE_HOME:-~/.local/state}/llm-tools/llm-bridge`, resolved before test isolation) and fails if a new mission whose working directory is in a temporary directory appears there. Manual experiments, demos and dog-food runs must set their own `LLM_BRIDGE_STATE_DIR` and `XDG_RUNTIME_DIR`, as the tests do, and never create, change or delete missions in the operator's real state.
* `TEST_TIMEOUT_SCALE` (default `1.0`) multiplies every polling deadline, subprocess timeout and fixed fake-CLI delay used by the tests (`tests.conftest.scaled` / `wait_for`). Set it (for example `TEST_TIMEOUT_SCALE=3`) on a loaded or slow host instead of editing timeouts.
* Wait for conditions with the shared `tests.conftest.wait_for(predicate, timeout, interval, message)`; do not add per-file polling loops or fixed `time.sleep` waits for something observable. Tests that wait out a production timeout must patch the constant small (`bridge_finish.EXIT_TIMEOUT_SECONDS`, `TmuxTerminalBackend._COMMAND_TIMEOUT_SECONDS`) rather than sleeping for it. Do not assert wall-clock speed with a fixed bound; count work (SQLite steps, calls) or assert the query plan.
* Distributed soak and fault injection: `scripts/bridge_soak.py` (PRD-007) and `scripts/bridge_chaos.py` (PRD-008) share `scripts/dist_harness.py` (coordinator and worker processes, command ledger and exactly-once check, sampling, slopes, latency), `scripts/dist_ws_proxy.py` (TLS-terminating WebSocket frame proxy), `scripts/bridge_soak_provider.py` (fake provider) and `scripts/chaos_clock_shim.c` (wall-clock shim). They start real processes on 127.0.0.1 with throw-away directories and an environment built from scratch (never the operator's state). Bounds, faults and expected outcomes: `docs/distributed/soak-and-chaos.md`. Tests: `tests/test_distributed_soak_harness.py` (statistics, verification, proxy, short end-to-end soak) and `tests/test_distributed_chaos.py` (one test per fault). CI: job `soak-chaos` in `test.yml`, `soak-nightly.yml` for the PRD sizes.
* Parallelism: `pytest-xdist` is not a runtime dependency; CI installs it (pinned in `.github/workflows/test.yml`) and the local virtual environment needs it (`python -c "import xdist"`). `python -m pytest -q -n 6` runs the full suite in about half the serial time on an 8-core host. Parametrized test ids must be the same in every worker: a test id that contains a random value (for example a `uuid4()` default) makes xdist stop with `Different tests were collected between gwN and gwM`. The session leak guard in `tests/conftest.py` is per worker: each worker checks only the sockets, temp directories and controllers it created and reports to the xdist controller, which sets the exit status. Use `--dist loadfile` if a tmux/PTY test proves order sensitive on a given host.

### Golden screens

`tests/test_bridge_golden_screens.py` renders the console views (Overview, Tasks with preview, Providers, Activity, Sessions, Health, Actions, Usage), the console overlays (help, approve confirmation, response pager, document viewer, composer), the home screen (list, new-mission form with provider checklist, saved confirmation) and the mission picker through the production draw code onto `tests/fakes.py`'s recording window. It does this at 80x24, 100x30 and 140x40, with UTF-8 and ASCII glyphs. Each screen is compared with `tests/golden/screens/<screen>.<columns>x<rows>.<glyphs>.json`, which holds the text of every row and, per row, `[column, text, role]` runs using the semantic colour roles. `_themes.json` holds the role-to-style table of the `dark` and `mono` themes. The suite uses a seeded store with a fixed clock and fixed ids, no tmux and no sleeping, and runs in a few seconds.

* A mismatch fails with a unified diff of the changed rows and a list of changed roles. A change that is supposed to leave the UI unchanged (a refactor, a move of code, a rename) must pass without touching any golden file. Fix the code, not the golden file.
* Regenerate only for an intentional visible change: run `UPDATE_GOLDEN=1 python -m pytest tests/test_bridge_golden_screens.py`, read the whole diff of `tests/golden/screens/` as you would read a screenshot change, and commit the golden files in the same commit as the UI change. Say in the commit message what changed on screen.
* Do not regenerate to make a red test green without understanding every changed row and role. A regenerate that changes more files than the change should affect is a sign of an unintended side effect.
* A new screen or overlay gets a new entry in `SCREENS` in the test module. A renamed or removed case must lose its golden file (`UPDATE_GOLDEN=1` deletes stale files; a normal run fails on them).
* Anything that varies between runs or machines (time, time zone, HOME, tmp paths, ids, terminal environment variables) must be pinned in the test module, never accepted into a golden file. The module fails a case if a temporary path reaches the screen.

## Common failures

* `KeyError`, `TypeError`, or `ValueError`: optional JSON or estimator state bug.
* Empty table cells: unavailable-provider path or remaining-time formatting bug.
* Column shifts: header/rule/value width mismatch.
* Copilot unexpectedly unavailable: PTY capture, timeout, trust prompt, footer regex, or auth state.
* Copilot values appear when footer is missing: unavailable JSON/table handling bug.
* Codex Spark missing: normalization or visibility filtering bug.
* JSON/table mismatch: normalization was bypassed or provider render paths diverged.
* Overconfident `Remaining Time`: estimator staleness/trend checks too loose.

## Done criteria

A change is complete only when:

* `./llm-usage --json` emits valid JSON.
* `./llm-usage --show-source --show-remaining-time` has aligned columns and no empty cells.
* `python -m pytest -q` passes.
* `python -m coverage run -m pytest && python -m coverage combine && python -m coverage report --fail-under=85` passes with total coverage at or above 85%; this is mandatory for completion.
* Missing-provider and timeout paths degrade gracefully.
* Table, JSON, README, and tests are consistent for any user-visible change.
* Generated files such as `llm-usage.log` are not committed.
