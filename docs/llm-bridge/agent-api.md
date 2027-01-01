# Agent interface

Scripts and coding agents can use LLM Bridge without a terminal screen.

## Waiting

```bash
llm-bridge wait [MISSION...] [--for STATE[,STATE]] [--any] [--timeout SECONDS] [--json]
```

`wait` blocks until every named mission meets one of the conditions, or with
`--any` until one mission does. It takes mission IDs, unique
prefixes or unique names; without any it uses the current folder's mission, as
`status` does. It only reads: it starts no
provider and changes nothing. A condition that already holds returns at once.
A mission that met a condition stays met while `wait` watches the others.

| Condition | Meaning |
| --- | --- |
| `needs-you` | `llm-bridge status` shows a `Needs you` row: a task awaits review, a task or the mission failed, a task is blocked or asked a question, a proposal is pending, a provider waits for you, Bridge holds the mission (budget, commit, push or pull request), or the controller of a running or stopping mission died. A capacity wait counts only when a provider is not signed in or not installed. |
| `finished` | The mission is `COMPLETED` or `CANCELLED`. A `FAILED` mission can be resumed, so it is not in this group; it counts as `needs-you`. |
| `created`, `running`, `paused`, `stopping`, `stopped`, `completed`, `failed`, `cancelled` | The mission has this status. |

The default is `--for needs-you,finished`. A mission that was stopped by the
operator matches neither; name `stopped` to wait for it. There is no `idle`
condition, because Bridge has no single definition of an idle mission.

While a running controller's verifier checks a task, the task does not count as
`needs-you` and `task approve` is refused (exit status 4). A dead controller is
reported after a second look one second later, also with `--timeout 0`. A
controller started after a crash does not run the unfinished verifier again: the
task then waits for your decision.

`wait` re-reads a mission when the database changes, and every 10 seconds for
facts that are not stored there, such as a question on a native provider's screen.

| Exit status | Meaning |
| --- | --- |
| 0 | The condition is met. |
| 124 | `--timeout` passed first. The output still describes every mission. `--timeout 0` checks once. |
| 2 | Usage error: an unknown condition or an invalid timeout. |
| 3 | No mission matches, or a prefix matches several. |
| 130 | Interrupted with Ctrl-C. |

With `--json`:

```json
{"conditions": ["needs-you", "finished"], "met": true, "missions": [{"matched": "finished", "mission": "FULL_ID", "name": "demo", "next_step": "Done · llm-bridge missions lists your missions · llm-bridge mission create starts a new one", "status": "COMPLETED"}], "schema_version": 1, "timed_out": false}
```

`matched` is `null` for a mission that has not met a condition. `next_step` is the
sentence `status` would show, or `null` when there is nothing to do. A provider
session that Bridge launched cannot run `wait`.

## MCP server

```bash
llm-bridge mcp [--allow-control] [--allow-approval]
```

`mcp` is a [Model Context Protocol](https://modelcontextprotocol.io/) server on
standard input and output: newline-delimited JSON-RPC 2.0, no network listener.
It implements the handshake revisions `2025-11-25`, `2025-06-18` and
`2024-11-05` (`initialize`, `ping`, `tools/list`, `tools/call` and the
`initialized` and `cancelled` notifications). A client of revision `2026-07-28`
gets "method not found" for `server/discover` and falls back to `initialize`.
Standard output carries protocol messages only; diagnostics go to standard
error. The server ends at end of input.

```bash
claude mcp add llm-bridge -- llm-bridge mcp
codex mcp add llm-bridge -- llm-bridge mcp
```

A client that does not pass its environment on to MCP servers needs
`LLM_BRIDGE_STATE_DIR` set in the registration if you use one.

### Tools

Each tool is one operation of the command layer that the CLI and the remote
worker use (`llm_tools/bridge_commands.py`), with dots written as underscores:
`task.show` is `task_show`. `wait` is added; its `timeout_seconds` defaults to
50 and is at most 600.

Without `--allow-control` only reading tools are listed, and a call of a tool
that changes state is refused. With it, the changing tools are available too,
except those that decide about work. `task_verify`, `task_reject`,
`proposal_accept`, `proposal_reject`, `proposal_decide`, `mission_steer` with
`kind: verify` or `replace` and `task_amend` with `requeue` need `--allow-approval`.

Never offered:

| Operation or parameter | Reason |
| --- | --- |
| `mission.delete` | Deletes a mission. |
| `mission.suspend_until_credits` | Suspends this computer. |
| `worker.restore` | Replaces the mission database. |
| `trust_folder` of `mission.create` | Answers a provider's trust question for a folder. |
| `suspend_when_rate_limited` of `mission.settings.patch` | Suspends this computer. |
| `commit`, `push`, `push_default_branch` of `mission.settings.patch` | Bridge commits and pushes with your git identity. |
| `isolate`, `unsupported_options`, `include_config`, `full` | Refused by the operation itself, or unbounded output. |

Screen reading and terminal streaming (`llm-bridge screen`, `attach`) are not
operations of the command layer and have no tool. `task_output`, `task_diff` and
`mission_activity_line` return provider output, as the matching commands do.

Results are limited to 64 KiB: long strings are shortened first. Every result
with mission data starts with a note that the data is untrusted.

`--allow-approval` lets the client approve work. Give it only to a client that
should decide in your place.

A provider session that Bridge launched cannot start the server or run `wait`.
Bridge looks for the `LLM_BRIDGE_MANAGED` marker in its own environment and, on
Linux, in that of its parent processes, because Codex does not pass it to MCP
servers. The guard is advisory (the provider runs as your user). It does not
see a server that was reparented because its parent exited, or a marker only on
a process whose environment cannot be read. Outside Linux only the server's own
environment is checked.

## Agent skill

`llm-bridge skill` prints a short skill file that tells an agent how to create a
mission with a verifier, wait, read evidence and answer `needs_you`.
`llm-bridge skill --install claude` writes it to
`~/.claude/skills/llm-bridge/SKILL.md` (or under `CLAUDE_CONFIG_DIR`),
`--install codex` to `~/.agents/skills/llm-bridge/SKILL.md`, and `--install DIR`
to `DIR/llm-bridge/SKILL.md`. Nothing installs it unless you ask. A file that
differs is kept unless you add `--force`.
