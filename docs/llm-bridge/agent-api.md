# Agent interface

Scripts and coding agents can use LLM Bridge without a terminal screen.

## Waiting

```bash
llm-bridge wait MISSION [MISSION...] [--for STATE[,STATE]] [--any] [--timeout SECONDS] [--json]
```

`wait` blocks until every named mission meets one of the conditions, or with
`--any` until one mission does. It takes mission IDs or unique prefixes and
never infers a mission from the current folder. It only reads: it starts no
provider and changes nothing. A condition that already holds returns at once.
A mission that met a condition stays met while `wait` watches the others.

| Condition | Meaning |
| --- | --- |
| `needs-you` | `llm-bridge status` shows a `Needs you` row: a task awaits review, a task or the mission failed, a task is blocked or asked a question, a proposal is pending, or a provider waits for you. A capacity wait counts only when a provider is not signed in or not installed. |
| `finished` | The mission is `COMPLETED` or `CANCELLED`. A `FAILED` mission can be resumed, so it is not in this group; it counts as `needs-you`. |
| `created`, `running`, `paused`, `stopping`, `stopped`, `completed`, `failed`, `cancelled` | The mission has this status. |

The default is `--for needs-you,finished`. A mission that was stopped by the
operator matches neither; name `stopped` to wait for it. There is no `idle`
condition, because Bridge has no single definition of an idle mission.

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
