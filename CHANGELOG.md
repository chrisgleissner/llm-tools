# Changelog

All notable changes to llm-tools are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). llm-tools uses
[semantic versioning](https://semver.org/); the version lives in `pyproject.toml`.
Release notes for each tag are also published on the
[GitHub releases page](https://github.com/chrisgleissner/llm-tools/releases).

## [Unreleased]

## [1.5.0] - 2027-01-01

Groups of missions, GitHub issues up to a pull request, notifications, an MCP server and agent skill, and an optional server with a web console.

```bash
pipx install --force git+https://github.com/chrisgleissner/llm-tools.git@1.5.0
```

Stop running missions before upgrading (`llm-bridge stop --mission ID`), then start them again (`llm-bridge start --mission ID`).

### Upgrade notes

The database moves from schema 10 to 11. Bridge writes a backup before it migrates, and 1.4.0 cannot open the migrated database. Stop running missions before you upgrade.

Bridge now prunes old data: diagnostic events after 90 days, operation records of finished missions after 180 days, and the other events, run logs and verifier files of missions that finished more than 365 days ago. Change this under `[bridge.retention]` before the first start if you want to keep them ([Data retention](./docs/llm-bridge/operations.md#data-retention)).

Scripts: exit statuses and `--json` error objects now follow the [command-line conventions](./docs/llm-bridge/operations.md#command-line-conventions).

### New

- Distributed Bridge (optional): a Rust coordinator, a worker service (`llm-bridge worker`), a web console with passkey sign-in, a REST API and a remote CLI (`llm-bridge --target`), with a container image. See [distributed use](./docs/distributed/overview.md).
- Coordinator sign-in: an optional authenticator app with ten one-time recovery codes, and passkey management, a list of sessions that can be revoked, and an audit log on the Account page.
- Several agents at once: `llm-bridge group create|start|status|merge|stop|cancel|delete` runs issues or plan sections as missions in their own worktrees, with a limit on simultaneous provider runs; `group merge` combines the finished ones on a new branch and verifies each merge ([groups](./docs/llm-bridge/groups.md)). Members share usage limits, and one run at a time uses a provider with less than 20 % left. `--setup COMMAND` prepares each new worktree.
- For scripts and agents: `llm-bridge wait`, an MCP server (`llm-bridge mcp`), `llm-bridge skill --install`, and `task output` and `task diff` to read what a run did ([agent interface](./docs/llm-bridge/agent-api.md)).
- Missions: TOML templates (`mission create --template`, `mission export`), a git worktree per mission (`--isolate worktree`), budgets (`--budget-runs`, `--budget-minutes`, `--budget-provider-changes`, `--budget-spend`) and `mission delete`. The work of an isolated mission stays uncommitted in its worktree unless `--commit per-task` is given; `mission create`, `status`, `wait` and `mission delete` say so and print the command that commits and merges it.
- Git and GitHub: Bridge can commit and push after a verified task (`--commit`, `--push`), take the objective from an issue (`--issue`), open a pull request (`--pr`) and turn failed checks and reviews into tasks (`--pr-feedback`). It never merges ([GitHub](./docs/llm-bridge/github.md)).
- Notifications on the desktop, by command or by webhook, off until `[bridge.notify]` is set.
- Native mode: a usage-limit notice on the provider's screen is detected, and a running provider is told about tasks added or amended during its run (`task_notices = false` turns this off).
- `llm-bridge backup` and `restore`, `doctor --bundle` (a redacted diagnostic archive), `doctor --capabilities`, and an [uninstall guide](./docs/llm-bridge/uninstall.md).

### Changed

- When a provider reports its usage limit, Bridge reads the usage again and continues with the next ready provider; it blocks the provider until the reset only if the usage confirms the limit. A crash is retried after 60, 180 and 600 seconds, and `status` shows the next try. Repeated failures delay the next launch. A provider that is installed and signed in starts at once even when its usage cannot be read. Commands accept a mission's unique name, and `wait` without one uses the current folder.
- `status` and the console show `verifier failed (exit N)`, and `task output --verifier` prints the verifier's output. `llm-usage` names providers that are not installed in one line.
- Text printed by `llm-bridge` and the console was reworded after a usability review; `LLM_BRIDGE_ASCII=1` selects plain ASCII symbols.
- CI covers macOS and Windows for the parts that support them, and Linux ARM64 ([platforms](./docs/reference.md#platforms)).

### Fixed

- `status`, `group status`, `wait` and notifications no longer report a task as failed while Bridge itself continues it after a failed provider run. Warning, traceback and quoted lines are no longer taken for a provider's question.
- The stop status of a native provider, the folder-trust and tmux review hints, and a console navigation race.

### Security

- Coordinator: creating and revoking API tokens and workers, and changing the password, needs a browser session. Managing tokens and workers also needs a sign-in verified within the last ten minutes, and creating a token needs a passkey. An API token is refused with `403 session-required`, whatever its scopes. Scripts on the coordinator host use `bridge-coordinator token create`, `token revoke`, `worker add` and `worker revoke`. Anyone who ran a development build of the coordinator must change scripts that did this over the REST API.
- Coordinator: logout, session revocation, a password change and an expired or revoked API token close the open terminals and event streams. New passwords need at least 15 bytes; shorter ones set earlier still sign in.
- The llm-tools cache and Bridge state files are private to the user, and the `llm-usage` service unit is hardened. The coordinator gains an authenticator app, passkey management, a renewed sign-in before sensitive actions, a session list and a hash-chained audit log; streams and terminals close when their session or token ends. New passwords need 15 characters. **API tokens can no longer create or revoke tokens or workers, or change the password**: use a browser session (creating a token there needs a passkey) or `bridge-coordinator token create|revoke` and `worker add|revoke` on the host.

## [1.4.0] - 2026-11-05

This release adds team guidance and a token-spend setting for new `llm-bridge` missions, a live Agents view, and a way to put the computer to sleep until provider credits recover. It also fixes four problems that affected unattended missions. No command was removed, and the database schema is unchanged (still version 10).

Upgrading:

```bash
pipx install --force git+https://github.com/chrisgleissner/llm-tools.git@1.4.0
```

A running mission keeps the old code until its controller is restarted. To switch it to 1.4.0, run `llm-bridge stop --mission ID` and then `llm-bridge start --mission ID`. `stop` waits for the current provider run to exit and does not cancel the mission. `start` can use paid provider capacity again. New missions default to team guidance on and token spend Medium. Existing missions keep their original prompts until you change the settings with `llm-bridge mission set`.

### Added

- Team guidance and token spend. New missions ask the provider to use its own sub-agents when it supports them and the work benefits. Token spend (Low, Medium, High) is a preference for how much extra reasoning and review is requested. It does not weaken acceptance criteria or the verifier. Turn it off or change it with `--teams off` and `--token-spend low|medium|high` on `mission create` or `mission set`, or with `teams` and `token_spend` under `[bridge]` in `~/.config/llm-tools/config.toml`. The guidance adds 104-106 words to each task prompt.
- Agents view. Press F9 in the console, or run `llm-bridge agents --mission ID`. Each row shows age, model, effort, status and last observed activity. Only Codex shows child agents. Other providers show only the Bridge root.
- Sleep until credits recover. `llm-bridge suspend-until-credits --mission ID` (or the Actions view entry) arms a wake timer for the earliest reset and suspends the computer. It refuses when there is no known future reset time. To suspend automatically when every provider is rate limited, use the opt-in `llm-bridge mission set --mission ID --suspend-when-rate-limited on`. Bridge does not suspend if the wake cannot be armed. Other tools that run critical work, such as firmware flashing, must hold an OS sleep inhibitor.
- Retrospective logs. Bridge records structured events (provider results, capacity observations, power events) so an unattended run can be reconstructed later.
- Usage colours in Bridge. The Usage view keeps the cell colours of `llm-usage`. `NO_COLOR` and `LLM_USAGE_NO_COLOR` still turn colour off.
- README: a diagram of what Bridge, Ralph, the provider CLI and the agent adapters each own.

### Fixed

- After every provider was blocked, the wait now arms a wake and suspends when the reset time is known. Before, it only logged "suspending".
- Quota failures no longer count against the provider-failure limit, so they no longer leave a task blocked.
- A saved command template now applies only to the providers it was written for. Before, a `codex exec` template kept running Codex after the rotation changed to Claude.
- A capacity wait now ends when the rotation changes or a new runnable task is added.

### Known limitations

- The all-blocked suspend path is covered by tests with a simulated power backend. It has not yet been run as a real suspend.
- Token overhead of team guidance was measured only in prompt bytes and words, not tokens.
- Agent map coverage depends on what each provider exposes. Today only Codex child agents are shown.
- Sleep and wake depend on your hardware, firmware and OS. Linux with systemd is the primary tested platform.

## [1.3.0] - 2026-10-31

This release considerably improves `llm-bridge` with review-controlled completion, a clearer terminal UI, stronger provider safeguards, and faster commands.

### Added and changed

- Review before completion. Tasks enter `VERIFYING` after a successful provider exit and complete after your approval or a passing configured verifier. Native missions pause before the next task unless `--auto-continue` is enabled.
- Easier navigation. A new home screen, mission picker, and eight console views provide access to mission status, actions, and usage.
- Stronger safeguards. Folder trust requires explicit approval unless `--trust-folder` is set. Provider credentials are isolated, headless prompts use stdin, and modified verifiers are blocked pending approval.
- Better reliability. Fixed all 19 defects found by fuzz and PTY chaos testing, added clean terminal-hangup handling, and prevented oversized prompts from leaving missions stuck.
- Faster commands. `--version` drops from 0.16 s to 0.04 s, with fewer tmux processes and fewer console refreshes.
- Faster usage reporting. The first `llm-usage` table appears in 3.2-3.8 s, previously 17.6-18.9 s. Output formats and `--watch` behaviour are unchanged.
- A new website and a manually verified first-run guide cover installation through mission completion.

Performance figures were measured on the author's machine. Validation passed 3,674 tests with 92% coverage; CI covers Python 3.11 and 3.15.

### Upgrade notes

- Back up before upgrading if you may downgrade. The database migrates from schema 6 to 10, which 1.2.1 cannot read. With no mission running, copy `bridge.sqlite3` from `${XDG_STATE_HOME:-~/.local/state}/llm-tools/llm-bridge` or `$LLM_BRIDGE_STATE_DIR`.
- Bridge now prints text by default. Scripts parsing command output must add `--json`.
- Task selection changed. `--task N` uses the per-mission number; `--task-id ID` uses the global ID.
- Use `cancel` to cancel missions. `stop` no longer cancels them.
- New statuses: 76 means folder trust was declined; 78 means launch was refused.

### Limitations

Linux is the primary tested platform. Native and Background missions require tmux; Headless missions do not. Exact session restoration is verified live for Codex only. Bridge does not sandbox providers, and verifiers establish only what their checks cover.

## [1.2.1] - 2026-10-29

### Changed

- Improve `llm-bridge` shortcut wordings.

## [1.2.0] - 2026-10-29

LLM Bridge now keeps the native provider terminal primary, with lossless large-prompt composition and recovery, full-source Markdown viewing, integrated offline help, and clearer supervision controls.

- Exact UTF-8 prompt entry, transactional paste and private recovery; existing larger file imports remain supported.
- Provider-first focus/zoom, complete native input, mouse/scrollback fallback, task/state status and full-row mode.
- Searchable objective/task/help/artifact documents, exact export/copy and explicit follow mode.
- Durable, target-aware actions and truthful pause/active/verification feedback.

Validation: 1,426 tests; 89% overall coverage and 90% Bridge/terminal coverage; green Python 3.11/3.15 and Codecov checks. Normal installed-wheel Markdown/help and deliberate renderer fallback were verified outside the checkout.

## [1.1.0] - 2026-10-27

LLM Bridge adds durable terminal supervision for engineering missions across provider limits and controller restarts.

- Persistent missions, priority/dependency task queues, explicit proposal approval, revisioned steering and evidence-based verification.
- Private native tmux terminals, keyboard/mouse focus controls, exact-client station switching, safe stop/recovery and owned-session restoration.
- Full embedded Usage, model-scope forecasts, bounded logs and indexed history while reusing Ralph, scheduler and usage ownership.
- Actual terminal screenshot, dogfood improvements, complete operations documentation and independent specification review.

Validation: 1,262 tests pass on Python 3.11 and 3.15; CI retains global 85% coverage and separately enforces Bridge/terminal 90%. Provider model-selection clicks and paid Claude/Copilot completion/restoration remain unverified.

## [1.0.0] - 2026-10-09

### Fixed

- Claude usage disappearing from watch mode when the usage API returns HTTP 429 with `Retry-After: 0`.

### Changed

- Fresh Claude usage samples are shared across watch clients, the sampler, and scheduler to avoid duplicate requests.
- Concurrent reads are coordinated and a cooldown of at least 60 seconds is persisted; longer server retry delays are honoured without blocking the dashboard.
- Cached quota readings stay bounded by their freshness limits and recover automatically after throttling ends.
- The Python package version is 1.0.0 so the wheel and source archive match the release version.

Validation: 780 regression tests passed; total coverage 88% (85% required).
