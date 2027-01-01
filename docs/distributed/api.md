# Coordinator API

The coordinator serves its OpenAPI 3.1 document at `/api/v1/openapi.json` and a
small local reference at `/api/docs`. API tokens are sent only in the
`Authorization` header. Create a read token for inspection, or grant `operate`
for mission and task changes; worker administration and diagnostics require
`admin`. Token secrets are shown once by `bridge-coordinator token create`.

`GET /api/v1/workers` and `GET /api/v1/workers/{name}` include the hostname
reported at enrolment and the peer address of the active worker connection. The
address is null while the worker is offline; forwarded headers do not affect it.

The mission index may include `mission.needs_you` for an online native worker
when its provider is waiting on a structured question. It contains the bounded
question and choice text, plus the local CLI answer command; use the linked
mission detail to open the provider terminal and answer it. No raw terminal
content or surrounding transcript is returned.

For native Codex sessions, mission status can include the bounded text and
choices of the currently expanded queued question. When the exact session is
known, Bridge reads the provider's structured question record; the local
terminal capture parser is limited to the visible `Queued follow-up inputs`
block. For Claude Code, Bridge reads only the exact session's documented
`AskUserQuestion` tool input and drops it when the matching `tool_result`
arrives. Neither path returns the surrounding transcript or captured screen.
The CLI/TUI and web console show the question and choices; take control of the
mission terminal and use the provider's own UI to answer. Terminal input stays
on the scoped WebSocket.

The current version uses the durable `POST /api/v1/commands` adapter. The
coordinator generates each command ID (`cmd-...`) and returns it as `request_id`.
The caller's `request_id`, or `Idempotency-Key`, which takes precedence, is an
idempotency key for mutating commands and is unique per principal: retrying it
returns the journal entry rather than applying the operation again. Each
operation requires the `read`, `operate` or `admin` scope; an operation without a
declared scope is refused. If a worker is
offline, the command remains queued and the response has state `pending` and a
`Location` header for its command record.
`GET /api/v1/commands/{request_id}` retrieves its outcome. The creator, holding
the operation's scope, receives the record without private fields. An admin
reading another principal's command receives only identifiers, state, outcome,
error code and timestamps. Other principals receive `404`. A completed command
can still report `uncertain`; a repeated submission then returns `409 uncertain-outcome` with a `Location` for the stored command, and clients must not treat it as success. Resource
endpoints, `Idempotency-Key`, `If-Match`, opaque cursor pagination and the
remaining CLI parity operations are being added in this follow-up.

Worker-owned mission resources take the worker name as a required `worker` query
parameter because mission IDs are unique only within a worker. `GET
/api/v1/missions/{id}`, `/station`, `/tasks`, `/events` and `/operations` are thin adapters over
the typed `mission.status`, `mission.station`, `task.list`, `mission.events` and `session.list` operations. The station resource returns only the bounded station projection (configuration, observed provider, mode and current station context). They return
the durable command envelope; if the worker is offline, the response is `202`
with a command `Location` and can be checked with `GET /api/v1/commands/{id}`.
Read resource requests may include `wait_ms` (0 to 30000) to wait for a worker;
the default is immediate durable acceptance.

`GET /api/v1/workers/{name}/missions` returns the worker’s full mission list (typed `mission.list`) with the `read` scope; it accepts `include_config` (`true` or `false`, default `false`) and `wait_ms`.

`GET /api/v1/workers/{name}/sessions` returns the worker's provider sessions (typed `session.list`) and
`GET /api/v1/workers/{name}/usage` returns its provider capacity snapshot (typed `usage.snapshot`). Both
need the `read` scope and return the durable command envelope like the mission resources. `sessions` takes
`mission`, `limit` (1 to 1000, default 100), `offset` or an opaque `cursor` (not together with `offset`),
and `wait_ms`; other query parameters are refused.

`GET /api/v1/missions` (the mission list across workers) carries, for each mission the worker
reports them for, `attention` (`{kind, message, tasks}` or `null`: why the operator is needed) and
`task_counts` (`{STATUS: n}`). Both are optional and additive within v1; a mission from a worker
that predates them has neither key, which means unknown. `stale` is `true` only while the worker is
offline or its mission data is behind its events. See `protocol.md` (mission summary) for the exact
bounds.

The typed read operation `mission.activity_line` (mission-scoped, no parameters, sent through `POST
/api/v1/commands`; no resource path and no CLI command) returns one line of what the running
provider printed last: `{schema_version, available, reason, message, line, at, task, provider}`.
`line` is at most 160 characters with terminal escape sequences, control characters and
box-drawing-only lines removed. `at` is the modification time of the provider's retained log (UTC,
ISO 8601 seconds), `task` the task number and `provider` the route or station of the running
operation. The line comes only from the operation's retained log, which `task.output` returns in
full to the same callers; the worker reads at most the last 16 KiB and never captures the provider's
terminal screen. When there is no line, `available` is `false`, `line` and `at` are `null`, and
`reason` is `not-running` (no active provider run), `no-log`, `unreadable` or `no-output`.
The current mutation adapters use the same command journal: `POST
/api/v1/missions/{id}/start|resume|pause|stop|cancel|continue`, `POST
/api/v1/missions/{id}/tasks`, `PATCH /api/v1/missions/{id}/tasks/{n}` and `POST
/api/v1/missions/{id}/tasks/{n}/verify`, and `POST
/api/v1/missions/{id}/tasks/{n}/pause|resume|cancel|retry`. Task creation accepts `title`, `prompt`,
`priority`, `order`, `depends_on` and `acceptance`; task patch changes exactly one
of `prompt`, `priority`, `order` or `depends_on`, and may include
`expected_revision`. Verification uses `approved` and `evidence`; rejection uses
`approved: false` and `reason`. Pass `Idempotency-Key` on any mutation to make
retries reuse the same durable command request ID.
Mission start accepts the worker's `headless`, `native_tui`, `providers` and
`routes` choices and validates the rotation on that worker before launching its
controller.
`GET /api/v1/missions/{id}/tasks/{n}` returns the task through `task.show` and,
when the worker answers synchronously, includes a strong `ETag` containing its
revision. Send that value as `If-Match` on a task mutation; it becomes
`expected_revision`, and a stale value returns `412`.
The mission task, event and operation list routes accept `limit` and an opaque
`cursor`; the command result includes `next_cursor` when another page is
available. Use that value unchanged with the same worker, mission, resource and
limit. Cursors are authenticated and encrypted, and reject altered or mismatched
queries. Legacy numeric `offset` (tasks and operations) and `after` (events)
remain available but cannot be combined with a cursor. The default page sizes
are 50 tasks, 50 events and 100 operations; the maximum is 1000.
The stop action accepts `{"force":true}` to terminate only the worker-owned provider
processes and controller for that mission, matching `llm-bridge stop --force`.
The mission detail page and `llm-bridge --target` use these resource routes for
status, events, task lists and supported task/mission actions; commands without a
resource mapping continue through the low-level command endpoint while their
parity decision is tracked below.

## CLI parity exclusions

`llm-bridge screen --mission ID` is a local read-only snapshot of the provider
pane. It has no REST resource because returning raw terminal content through the
API is prohibited; remote operators can use the scoped `/api/v1/terminal`
WebSocket to watch the pane.

```sh
export COORDINATOR=https://localhost:8443
export TOKEN='lbr_pat_…'              # read scope
export OPERATE_TOKEN='lbr_pat_…'    # read and operate scopes
export ADMIN_TOKEN='lbr_pat_…'      # admin scope
export WORKER=build-1
export MISSION='mission-id-from-the-list'
export TASK=3
```

## Find and approve a task waiting for review

List active missions, then inspect each mission's task list and select tasks
whose status is `REVIEW`. Mission filters apply to mission status; task review
status is returned by the typed `task.list` result. Replace the example IDs with
the worker and mission from the response:

```sh
curl --cacert ca.pem -H "Authorization: Bearer $TOKEN" \
  "$COORDINATOR/api/v1/missions?status=RUNNING&limit=100"

curl --cacert ca.pem -H "Authorization: Bearer $TOKEN" \
  "$COORDINATOR/api/v1/missions/$MISSION/tasks?worker=$WORKER&limit=100"

# Read the task's current revision (ETag) before approval.
curl --cacert ca.pem -i -H "Authorization: Bearer $TOKEN" \
  "$COORDINATOR/api/v1/missions/$MISSION/tasks/$TASK?worker=$WORKER"

# Use the ETag as If-Match. A stale revision returns 412; an offline worker
# returns 202 with Location pointing to the durable command result.
curl --cacert ca.pem -X POST -H "Authorization: Bearer $OPERATE_TOKEN" \
  -H 'If-Match: "2"' -H 'Idempotency-Key: approve-task-003' \
  -H 'Content-Type: application/json' \
  -d '{"approved":true,"evidence":"Reviewed the result and verified the acceptance criteria."}' \
  "$COORDINATOR/api/v1/missions/$MISSION/tasks/$TASK/verify?worker=$WORKER"

# Add a task using the same typed operation layer as the CLI.
curl --cacert ca.pem -X POST -H "Authorization: Bearer $OPERATE_TOKEN" \
  -H 'Idempotency-Key: add-task-005' -H 'Content-Type: application/json' \
  -d '{"title":"Check the API","prompt":"Verify the resource route.","acceptance":["The API contract is documented."]}' \
  "$COORDINATOR/api/v1/missions/$MISSION/tasks?worker=$WORKER"
```

List missions, then inspect a mission’s tasks. The task operation is read-only
and requires `read`. Mission lists default to 100 rows and cap pages at 500;
follow `next_cursor` as the next request's `cursor`. Cursors are opaque,
authenticated and encrypted, and bound to the original filters and sort order. They are
rejected if changed or reused with different filters. `offset` remains available
for compatibility but cannot be combined with `cursor`.

```sh
curl --cacert ca.pem -H "Authorization: Bearer $TOKEN" \
  "$COORDINATOR/api/v1/missions?limit=100"

# If next_cursor is non-null, use it unchanged for the next page:
curl --cacert ca.pem -H "Authorization: Bearer $TOKEN" \
  "$COORDINATOR/api/v1/missions?limit=100&cursor=$NEXT_CURSOR"

curl --cacert ca.pem -H "Authorization: Bearer $TOKEN" \
  "$COORDINATOR/api/v1/missions/$MISSION/tasks?worker=$WORKER&limit=100&offset=0"

curl --cacert ca.pem -X POST -H "Authorization: Bearer $OPERATE_TOKEN" \
  -H 'Idempotency-Key: add-task-005' -H 'Content-Type: application/json' \
  -d '{"title":"Check the API","prompt":"Verify the resource route."}' \
  "$COORDINATOR/api/v1/missions/$MISSION/tasks?worker=$WORKER"

curl --cacert ca.pem -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"target":"build-1","request":{"schema_version":1,"operation":"task.list","params":{"limit":100,"offset":0},"mission_id":"mission-id-from-the-list","target":"build-1","request_id":"list-tasks-001"}}' \
  "$COORDINATOR/api/v1/commands"
```

Approve a task with evidence. Use its current revision and a new request ID;
the worker checks the revision under its write lock:

```sh
curl --cacert ca.pem -H "Authorization: Bearer $OPERATE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"target":"build-1","request":{"schema_version":1,"operation":"task.verify","params":{"task_number":3,"expected_revision":2,"approved":true,"evidence":"Reviewed the result and verified the acceptance criteria."},"mission_id":"mission-id-from-the-list","target":"build-1","request_id":"approve-task-003"}}' \
  "$COORDINATOR/api/v1/commands"
```

Add a task with the same typed operation layer used by the CLI:

```sh
curl --cacert ca.pem -H "Authorization: Bearer $OPERATE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"target":"build-1","request":{"schema_version":1,"operation":"task.add","params":{"title":"Add contract coverage","prompt":"Add tests for the new contract.","priority":0,"depends_on":[],"acceptance":["The regression test fails before the fix."]},"mission_id":"mission-id-from-the-list","target":"build-1","request_id":"add-task-004"}}' \
  "$COORDINATOR/api/v1/commands"
```

Since this release, API tokens can no longer create or revoke tokens or workers, or change the
password. Creating and revoking API tokens and workers takes a browser session that was
verified within the last ten minutes (the sign-in itself, or `POST /api/v1/auth/step-up`, and for creating a
token a passkey, `/api/v1/auth/passkeys/step-up/*`); an API token,
whatever its scopes, is answered with `403 session-required`. Scripts on the
coordinator host use `bridge-coordinator token create`, `token revoke`, `worker
add` and `worker revoke`. Listing tokens also works with a token that has `admin`,
and returns metadata only:

```sh
curl --cacert ca.pem -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$COORDINATOR/api/v1/tokens"
```

The create request body, sent by the Account page, is
`{"name":"automation","scopes":["read","operate"],"expires_days":90,"allowed_cidrs":["192.0.2.0/24"],"allowed_workers":["build-1"]}`.
The create response includes the secret once.

Errors use `application/problem+json`. The stable `type` URI and `code` identify
the existing coordinator error code; `status` is the HTTP status. List APIs use
stable ordering, bounded `limit`, and either opaque page cursors or event
cursors as described by their operation. Mission-list cursors use authenticated
encryption with a coordinator database key and expose no filter or offset
claims. `v1` changes are
intended to be additive; breaking changes require a
new version. A deprecated operation will carry a `Deprecation` header and a
documented removal date before removal.
`docs/distributed/openapi-v1-baseline.json` is the initial published v1
contract; `tests/test_openapi_compat.py` fails on removed paths, operations or
fields and on newly required fields.

`allowed_cidrs` is optional; when present, every use of that token must come
from one of the listed IPv4 or IPv6 CIDR ranges. The coordinator uses the peer
address unless the request arrived through a configured trusted proxy. Invalid,
duplicate, or more than 32 ranges are rejected. An empty or omitted list allows
any client address.

`allowed_workers` is optional. An empty or omitted list allows every worker; a
non-empty list is limited to 32 unique names of currently enrolled workers.
The coordinator filters worker and mission lists and checks worker names on
individual worker, mission, and terminal routes. Worker-bound tokens cannot use
global audit, diagnostics, or token-management routes, or the low-level
`/commands` adapter; use the resource endpoints that name a worker instead.
Denied requests are audited without recording the token secret.

Mutation requests with a body must use `Content-Type: application/json` (UTF-8
is accepted); other media types receive `415 unsupported-media-type`.
Bodies are limited to 1 MiB, 4 nested levels, 64 KiB UTF-8 strings, 1,000
items per array, and 128 fields per object (field names are limited to 128
bytes). These bounds are described by the generated OpenAPI request schema.
The API does not enable CORS. `OPTIONS` preflight requests receive `405` and no
`Access-Control-Allow-Origin`; `HEAD` follows the corresponding GET route.
Cookie-authenticated browser requests also pass a Fetch Metadata check: only
`Sec-Fetch-Site: same-origin` requests are accepted, except a top-level GET
navigation (`navigate` / `document`) to a console HTML page. Cross-site API,
asset and WebSocket requests receive a problem response. This supplements exact
Origin and CSRF checks; it does not replace them. Requests without Fetch Metadata
remain available to non-browser clients and still need normal authentication.

The low-level command adapter rejects an embedded command request over 64 KiB
with `413 request-too-large`. A worker or global pending-command byte budget
returns `429 queue-full`; these limits are represented in the generated
OpenAPI problem responses.

Bearer-authenticated mutations are limited to 30 requests per token and 120 per
client address in a rolling 60-second window. The limit applies after authentication
and scope checks; rejected requests return `429` with `Retry-After`. Each bearer
request is audited with token name, granted scopes, method, path, client address
and request ID when supplied. The bearer secret is never written to the audit log.
The in-memory counters reset when the coordinator restarts.

See the full route and scope table in the [coordinator guide](coordinator.md#http-api-all-under-apiv1-json).

## API-015 parity table

Each parser leaf and option has its own decision. “Typed command” means the worker executes the existing `bridge_commands` operation; REST resource paths are adapters to those operations. An exclusion names why the CLI surface has no remote parity and the available replacement.

| CLI leaf | REST resource or typed command mapping / exclusion |
|---|---|
| `help` | Exclusion: offline help has no state/API operation; replacement is `llm-bridge help` locally. |
| `view` | Exclusion: opens a local filesystem artifact; replacement is local `llm-bridge view --file`. |
| `mission create` | Typed `mission.create`; resource `POST /api/v1/missions` with `worker` in the JSON body; worker requires `--allow-create` and a cwd inside an enrolled `--allow-root`. `worker` is optional: without it the coordinator places the mission (see "Worker placement" below). Only `--command-template` and the verifier command and file options stay local and return `unsupported-remote-option`; a verifier is chosen with `verifier_name`. |
| `mission list` | Typed `mission.list` via the read-scoped `GET /api/v1/workers/{name}/missions`, preserving the worker’s full local mission fields; `include_config` includes mission configuration. `GET /api/v1/missions` lists replicated summaries across workers. |
| `mission settings` | Typed `mission.settings.get`; resource `GET /api/v1/missions/{id}/settings`. |
| `mission set` | Typed `mission.settings.patch`; resource `PATCH /api/v1/missions/{id}/settings`. |
| `mission delete` | Typed `mission.delete` (parameter `confirm`, which must be `true`); resource `DELETE /api/v1/missions/{id}?worker=NAME` with JSON body `{"confirm": true}`, operate scope. Without `confirm: true` the resource answers `400 confirmation-required` and queues nothing; `POST /commands` with a `mission.delete` request lacking `confirm` is rejected by the worker with `confirmation-required`. Only a mission that never started or has ended or been stopped (`CREATED`, `COMPLETED`, `FAILED`, `CANCELLED`, `STOPPED`) is deleted; `RUNNING`, `PAUSED` and `STOPPING`, a live controller and a live provider station are refused with outcome `rejected`, error code `conflict`. A mission the worker no longer has is `not-found`. The coordinator removes its copy and keeps a tombstone (see `protocol.md`, Mission deletion). |
| `mission export` | Exclusion: writes a local template file (prompts and verifier); `mission export --target` is refused, and `mission create --target --template` is refused because the template is read on the client. No REST operation. |
| `mission colour` | Typed `mission.settings.patch` field `colour`; resource `PATCH /api/v1/missions/{id}/settings`. |
| `mission color` | Alias of `mission colour`; same typed settings field. |
| `status` | Typed `mission.status`; resource `GET /api/v1/missions/{id}`. |
| `screen` | Exclusion: raw pane snapshot is intentionally not exposed; replacement is scoped `GET /api/v1/terminal` WebSocket. |
| `group create` | Exclusion: creates local git worktrees; `--target` is refused. No REST operation. |
| `group start` | Exclusion: local controllers only. A REST client starts each mission. |
| `group status` | Exclusion: reads the local database. A REST client lists missions. |
| `group stop` | Exclusion: local only. A REST client stops each mission. |
| `group cancel` | Exclusion: local only. A REST client cancels each mission. |
| `group delete` | Exclusion: removes local worktrees. No REST operation. |
| `group merge` | Exclusion: changes a local repository and runs the verifier. No REST operation. |
| `wait` | Exclusion: blocks on the local database; a REST client follows the mission events instead. |
| `mcp` | Exclusion: local MCP server on standard input and output; not a coordinator operation. |
| `skill` | Exclusion: prints or installs a file on this computer. |
| `agents` | Typed `mission.agents`; mission-filtered reads use `GET /api/v1/missions/{id}/agents`, while all-mission reads use `GET /api/v1/workers/{name}/agents`. |
| `suspend-until-credits` | Typed `mission.suspend_until_credits`; admin-scoped resource `POST /api/v1/missions/{id}/suspend-until-credits`; worker requires `--allow-power`. |
| `task add` | Typed `task.add`; resource `POST /api/v1/missions/{id}/tasks`. `--depends-on` numbers are resolved against that worker mission. |
| `task list` | Typed `task.list`; resource `GET /api/v1/missions/{id}/tasks`. `--all` walks bounded pages and combines them client-side. |
| `task show` | Typed `task.show`; resource `GET /api/v1/missions/{id}/tasks/{n}` (number selector only). |
| `task amend` | Typed `task.amend`; resource `PATCH /api/v1/missions/{id}/tasks/{n}`. |
| `task priority` | Typed `task.priority`; resource `PATCH /api/v1/missions/{id}/tasks/{n}`. |
| `task reorder` | Typed `task.reorder`; resource `PATCH /api/v1/missions/{id}/tasks/{n}`. |
| `task dependencies` | Typed `task.dependency`; resource `PATCH /api/v1/missions/{id}/tasks/{n}` with the prerequisite's mission-local task number. |
| `task pause` | Typed `task.pause`; resource `POST /api/v1/missions/{id}/tasks/{n}/pause`. |
| `task resume` | Typed `task.resume`; resource `POST /api/v1/missions/{id}/tasks/{n}/resume`. |
| `task cancel` | Typed `task.cancel`; resource `POST /api/v1/missions/{id}/tasks/{n}/cancel`. |
| `task retry` | Typed `task.retry`; resource `POST /api/v1/missions/{id}/tasks/{n}/retry`. |
| `task verify` | Typed `task.verify`; resource `POST /api/v1/missions/{id}/tasks/{n}/verify`. |
| `task reject` | Typed `task.reject`; resource `POST /api/v1/missions/{id}/tasks/{n}/verify` with `approved:false`. |
| `task approve` | Typed `task.verify` with `approved:true`; resource `POST /api/v1/missions/{id}/tasks/{n}/verify`. |
| `task output` | Typed `task.output` (end of the retained provider log of the task's last run) via `POST /api/v1/commands`; no resource path. |
| `task diff` | Typed `task.diff` (the task's recorded change) via `POST /api/v1/commands`; no resource path. |
| `proposal create` | Typed `proposal.create`; resource `POST /api/v1/missions/{id}/proposals`. Source operation is checked by the worker. |
| `proposal list` | Typed `proposal.list`; resource `GET /api/v1/missions/{id}/proposals`. |
| `proposal accept` | Typed `proposal.accept`; resource `POST /api/v1/missions/{id}/proposals/{n}/accept`. |
| `proposal reject` | Typed `proposal.reject`; resource `POST /api/v1/missions/{id}/proposals/{n}/reject`. |
| `events` | Typed `mission.events`; resource `GET /api/v1/missions/{id}/events`. |
| `start` | Typed `mission.start`; resource `POST /api/v1/missions/{id}/start`. |
| `pause` | Typed `mission.pause`; resource `POST /api/v1/missions/{id}/pause`. |
| `resume` | Typed `mission.resume`; resource `POST /api/v1/missions/{id}/resume`. |
| `continue` | Typed `mission.continue`; resource `POST /api/v1/missions/{id}/continue`. |
| `stop` | Typed `mission.stop`; resource `POST /api/v1/missions/{id}/stop`. |
| `cancel` | Typed `mission.cancel`; resource `POST /api/v1/missions/{id}/cancel`. |
| `attach` | Exclusion: attaches a local tmux station; replacement is local attach or remote terminal WebSocket for viewing. |
| `detach` | Exclusion: detaches a local tmux client; no remote station-control API; run locally. |
| `missions` | Exclusion: interactive picker/station switching is local; use `GET /api/v1/missions` to list remotely. |
| `gc` | Typed `worker.gc`; operate-scoped resource `POST /api/v1/workers/{name}/gc`. |
| `backup` | **API-016 incomplete:** `backup --target` is explicitly rejected. The worker only has an outbound WebSocket carrying durable `command` and `command.result` messages; the coordinator journals both request and result JSON. There is no ephemeral worker rendezvous, binary frame, or download channel. Returning bounded chunks as command results would therefore persist prompt/evidence bytes in the coordinator journal. A safe implementation needs a protocol extension for authenticated, bounded, non-journaled streaming with cancellation and cleanup. Until then run backup locally on the worker and transfer it outside the coordinator. |
| `restore` | Typed `worker.restore`; admin-scoped resource `POST /api/v1/workers/{name}/restore`; worker requires `--allow-restore` and an input file inside an enrolled `--allow-root`. Restore refuses while controllers run and keeps a pre-restore backup. |
| `worker enroll` | Exclusion: writes local worker credentials; coordinator-side worker creation is `POST /api/v1/workers` by a freshly verified browser session, or `worker add` on the host. |
| `worker rotate-token` | Exclusion: installs a one-time staged secret in this host's private enrollment file; obtain it with the coordinator's local `worker rotate-token NAME` command and install it locally. The REST API never reads or writes worker credential files. |
| `worker status` | Exclusion: reads this host enrolment; no remote equivalent; run locally. |
| `worker run` | Exclusion: starts the outbound worker service; run locally on enrolled host. |
| `worker audit` | Typed `worker.audit`; admin-scoped resource `GET /api/v1/workers/{name}/audit`. |
| `worker install-service` | Exclusion: installs local systemd unit; run locally. |
| `worker uninstall-service` | Exclusion: removes local systemd unit; run locally. |
| `worker unenroll` | Exclusion: deletes local worker credentials; no remote route; run locally. |
| `worker list` | REST `GET /api/v1/workers` (configured coordinator; remote CLI helper). |
| `remote login` | Exclusion: stores local API credentials; no API operation; configure this client locally. |
| `remote status` | Exclusion: reads local remote-client configuration; run locally. |
| `remote logout` | Exclusion: deletes local remote-client configuration; run locally. |
| `finish` | Typed `mission.finish`; operate-scoped resource `POST /api/v1/missions/{id}/finish`; the worker checks its native provider state and sends the provider's known exit command. |
| `doctor` | Typed `worker.doctor`; read-scoped resource `GET /api/v1/workers/{name}/doctor` returns bounded diagnostics without host paths. |
| `mission pr` | Exclusion: reads the pull request through the local `gh` CLI. |
| `notify` | Exclusion: sends a test message through this computer's notification channels. |
| `theme` | Exclusion: previews local terminal colors; no REST operation. |
| `console` | Exclusion: opens local curses control station; remote web UI is the replacement. |
| `control` | Exclusion: opens local curses control station; remote web UI is the replacement. |
| `usage` | The local dashboard command is excluded. Typed `usage.snapshot` (the provider capacity `llm-usage` reports) is the read-scoped resource `GET /api/v1/workers/{name}/usage`, which the web console and `--target` use. |
| `station` | The local interactive station selector is excluded; bounded station state is `GET /api/v1/missions/{id}/station` with `worker=NAME`, and terminal viewing remains the scoped `/api/v1/terminal` WebSocket. |
| `rotation` | Typed `mission.rotation.get` / `mission.rotation.put`; resources `GET` / `PUT /api/v1/missions/{id}/rotation`. |
| `steer` | Typed `mission.steer`; operate-scoped resource `POST /api/v1/missions/{id}/steer`; supports every CLI kind. Prompt files are read client-side and prompt text is sent in the typed request. |
| `_station-gc` | Exclusion: private internal tmux cleanup command; never remote. |
| `_controller` | Exclusion: private internal controller launch command; worker runtime owns it. |

| CLI option | REST field/transport mapping or exclusion |
|---|---|
| `--file` | Local prompt/artifact input; for remote `task add`/`amend`, prompt text is sent as typed operation `prompt` (file is read client-side). |
| `--follow` | Local file-follow behavior (`view`, `events`, `task output`); no API equivalent. Remote `events --follow` and `task output --follow` are refused. |
| `--acceptance` | `task.add` or `mission.create` resource body `acceptance`. |
| `--auto-continue` | `mission.create` body `auto_continue` (boolean). |
| `--capacity-refresh-seconds` | `mission.create` body `capacity_refresh_seconds` (5 to 3600). |
| `--command-template` | Local only: it would run a command of the caller's choosing; remote mission creation returns `unsupported-remote-option`. |
| `--cwd` | `mission.create` resource body `cwd`; worker resolves it and enforces enrolled allowed roots. |
| `--headless` | `mission.start` params and `/start` body field `headless`. |
| `--include-config` | `mission.create` body `include_config`; without it the result omits the frozen copy of the worker's configuration. |
| `--json` | Client-side output format; applies to typed command/resource responses, not a request field. |
| `--log-max-bytes` | `mission.create` body `log_max_bytes` (1024 to 1073741824). |
| `--log-retained-runs` | `mission.create` body `log_retained_runs` (1 to 1000). |
| `--setup` | Local only, like a verifier: remote mission creation returns `unsupported-remote-option`, and no MCP tool accepts it. |
| `--setup-timeout` | Local only, with `--setup`. |
| `--unblock` | Local only, with `rotation`: the block is stored on the machine that runs the provider. |
| `--group` | `wait` only; exclusion, as `wait` is. |
| `--at-once` | `group create` only; exclusion, as `group` is. |
| `--approve-verifier` | `group merge` only; exclusion, as `group` is. |
| `--isolate` | Local worktree isolation (ORCH-001); remote mission creation returns `unsupported-remote-option`. The worker's typed `mission.create` accepts `isolate`, but the coordinator does not forward it yet. |
| `--log-rotations` | `mission.create` body `log_rotations` (0 to 20). |
| `--commit` | `mission.settings.patch` field `commit` (`none`, `per-task`; ORCH-003); on `mission create` local only, remote create returns `unsupported-remote-option`. |
| `--push` | `mission.settings.patch` field `push` (`never`, `per-task`, `per-mission`; ORCH-003); `mission create` accepts it locally only (remote create returns `unsupported-remote-option`). |
| `--push-default-branch` | Local mission creation only (ORCH-003); remote create returns `unsupported-remote-option`. |
| `--budget-runs` | `mission.settings.patch` field `budget_runs` (ORCH-005; 0 removes the limit); `mission create` accepts it locally only (remote create returns `unsupported-remote-option`). |
| `--budget-minutes` | `mission.settings.patch` field `budget_minutes` (ORCH-005); `mission create` accepts it locally only (remote create returns `unsupported-remote-option`). |
| `--budget-provider-changes` | `mission.settings.patch` field `budget_provider_changes` (ORCH-005); `mission create` accepts it locally only (remote create returns `unsupported-remote-option`). |
| `--budget-spend` | `mission.settings.patch` field `budget_spend` (ORCH-005; needs a currency); `mission create` accepts it locally only (remote create returns `unsupported-remote-option`). |
| `--budget-currency` | `mission.settings.patch` field `budget_currency` (ORCH-005); `mission create` accepts it locally only (remote create returns `unsupported-remote-option`). |
| `--name` | Local mission/worker naming or remote `mission.create`/worker admin body. |
| `--native` | `mission.start` params or `mission.create` body `native_tui`. |
| `--prompt` | `task.add`/`task.amend` or `mission.create` typed `prompt` field; local file read if `--prompt-file`. |
| `--prompt-file` | Read client-side then map text to typed `prompt`; file path is never sent. |
| `--providers` | `mission.start` params/body or `mission.create` body `providers`. |
| `--routes` | `mission.start` params/body or `mission.create` body `routes`. |
| `--template` | Exclusion: local template file for `mission create` (and the output path of `mission export`); refused with `--target`. No REST operation. |
| `--teams` | `mission.create` body `teams`; mission edit maps to `mission.settings.patch`. |
| `--token-spend` | `mission.create` body `token_spend`; mission edit maps to `mission.settings.patch`. |
| `--trust-folder` | `mission.create` body `trust_folder`; worker only accepts a cwd inside its enrolled real-path roots. |
| `--verifier-name` | `mission.create` body `verifier_name`: a verifier declared as `[bridge.verifiers.<name>]` (`argv`, optional `files` relative to the mission folder, `timeout_seconds`) in the worker's llm-tools configuration. An undeclared name returns `unknown-verifier`. Also valid locally. |
| `--verifier-arg` | Local only: a verifier command line is never accepted over the network (D47); remote mission creation returns `unsupported-remote-option`. Use `--verifier-name`. |
| `--verifier-file` | Local only: a verifier file path is never accepted over the network (D47); returns `unsupported-remote-option`. Declare `files` in the worker's `[bridge.verifiers.<name>]`. |
| `--verifier-timeout` | `mission.create` body `verifier_timeout` (seconds, above 0 up to 3600); overrides the declared `timeout_seconds` of the named verifier. |
| `--mission` | Mission selector populates `mission_id` in typed request or `worker`-qualified mission REST path. |
| `--suspend-when-rate-limited` | `mission.settings.patch` field `suspend_when_rate_limited`. |
| `--all-missions` | Local inspection filter; no remote typed operation. |
| `--all` | Standard-library remote client follows bounded `GET .../tasks` pages until it has the worker's reported total, preserving the local all-items result. |
| `--limit` | Maps to list-operation `limit` or resource query `limit` for tasks/events/proposals. |
| `--offset` | Maps to typed `task.list` offset / resource query offset; coordinator mission index uses cursor pagination instead. |
| `--task` | Task number maps to `task_number` and resource `{n}` selector. |
| `--task-id` | `mission.steer` typed field `task_id`; task resource adapters still require numeric `{n}`. |
| `--title` | `task.add` operation/resource body `title`. |
| `--priority` | `task.add` body or `task.priority` typed operation/resource patch field `priority`. |
| `--order` | `task.add` body or `task.reorder` typed operation/resource patch field `order`. |
| `--depends-on` | Typed `task.add` accepts comma-separated mission-local task numbers; the worker resolves them inside the mission database before adding the task. |
| `--value` | Maps to `task.priority` (`priority`) or `task.reorder` (`order`) typed operation and PATCH resource. |
| `--add` | Typed `task.dependency` accepts a mission-local prerequisite task number; the resource PATCH passes it to the worker for resolution. |
| `--evidence` | `task.verify` typed operation/resource body `evidence`. |
| `--approve` | `task.verify` typed operation/resource body `approved`. |
| `--reason` | `task.reject` and `proposal.reject` typed field `reason`. |
| `--operation` | `proposal.create` source operation ID; worker validates source operation. |
| `--status` | Proposal list filter maps typed `proposal.list` status. |
| `--after` | Maps typed `mission.events.after`/event cursor or `proposal.list.after` as applicable. |
| `--client` | Local tmux client selection; no REST parameter. |
| `--force` | `mission.stop` typed param/resource body `force`. With `skill --install`, a local file choice. |
| `--pick` | Interactive local picker; remote replacement is `GET /api/v1/missions`. |
| `--from` | Local station-picker origin; no API parameter. |
| `--output` | Local backup destination; `backup --target` is explicitly excluded because the coordinator has no streaming artifact route and must not journal backup prompts/evidence. |
| `--input` | `worker.restore` resource body `input`; the path is checked against enrolled real-path roots by the worker. |
| `--allow-approval` | Local MCP choice: offers the approval tools of `mcp`. |
| `--allow-control` | Local worker enrollment control policy; coordinator accepts worker token separately. With `mcp`, a local choice of which MCP tools are offered. |
| `--allow-create` | Local worker opt-in required for remote mission creation; no request can override the worker setting. |
| `--allow-root` | Local repeatable real-path boundary for remote creation and restore input; paths are resolved and enforced by the worker. |
| `--allow-power` | Local worker opt-in required for remote power operations; no request can override the worker setting. |
| `--allow-restore` | Local worker opt-in required for remote restore; no request can override the worker setting. |
| `--allow-terminal-view` | Local worker enrollment terminal-view policy; terminal authorization remains scoped WebSocket. |
| `--ca-file` | Local TLS trust configuration for worker/remote clients; not sent in API requests. |
| `--client-cert-file` | Local output path for the coordinator-issued worker client certificate; local file only. |
| `--client-key-file` | Local `0600` output path for the coordinator-issued worker private key; local file only. |
| `--coordinator` | Local connection configuration; API base URL is client config, not request field. |
| `--token-file` | Local credential input; token is stored privately and sent only as Authorization header. |
| `--print` | Local service-unit preview; no API. |
| `--color` | Local terminal rendering preference; no API. |
| `--colors` | Local terminal capability preview; no API. |
| `--theme` | Local theme preview; no API. |
| `--set` | `mission.rotation.put` field `set`. |
| `--kind` | `mission.steer` typed field `kind`; all six CLI kinds are supported. |
| `--route` | `mission.steer` typed field `route` for handoff. |
| `--exclude-client` | Internal local tmux cleanup selector; never remote. |
| `--startup-token` | Internal controller startup handoff; never remote. |
| `--after-task` | Local `pause`/`stop` timing (steering intent `pause-after-iteration` or `stop-after-task`). Refused with `--target`; use `steer` remotely. |
| `--for` | Local `wait` conditions. |
| `--any` | Local `wait` completion rule. |
| `--timeout` | Local `wait` limit. |
| `--install` | Local `skill` destination. |
| `--background` | Internal controller launch flag; never remote. |
| `--bundle` | Local `doctor` diagnostic archive written to this host; no remote equivalent. |
| `--capabilities` | Local `doctor` provider capability matrix from the registry and the evidence files on this host; no remote equivalent. |
| `--issue` | Local `mission create` input read through the `gh` CLI; no remote equivalent. |
| `--issue-repo` | Local `mission create` input read through the `gh` CLI; no remote equivalent. |
| `--objective` | Alias of `--prompt` for `mission create`: the objective text. |
| `--pr` | Local `mission create` publication policy, as for `--commit` and `--push`; no remote equivalent. |
| `--pr-feedback` | Local `mission create` publication policy, as for `--commit` and `--push`; no remote equivalent. |
| `--pr-feedback-limit` | Local `mission create` publication policy, as for `--commit` and `--push`; no remote equivalent. |
| `--pr-poll-seconds` | Local `mission create` publication policy, as for `--commit` and `--push`; no remote equivalent. |
| `--test` | Local `notify` action. |
| `--colour` | Local terminal rendering for `theme`; no API field. |
| `--hold` | `task.reject` typed field `hold`. |
| `--mode` | `mission.create` and `mission.start` typed fields `headless` and `native_tui`, set by the client from the one choice. |
| `--new` | Local warning suppression for a folder that already has a mission; remote creation shows no such warning. |
| `--palette-size` | Local terminal preview for `theme`; no API field. |
| `--requeue` | `task.amend` typed field `requeue`. |
| `--since` | `mission.events` typed field `since_seconds`; the request uses `POST /api/v1/commands` because the events resource pages by cursor only. |
| `--to` | `mission.steer` typed field `route` for handoff (same as `--route`). |
| `--verbose` | Client-side: sends `hide_bookkeeping:false` to `mission.events` and shows the kind column. |
| `--verifier` | Local only (D47); remote mission creation returns `unsupported-remote-option`. Use `--verifier-name`. |
| `--yes` | Confirmation for `cancel` and `mission delete`, with the same meaning locally and with `--target`: it skips the question, is never sent to the worker, and is required when there is no terminal to ask on (exit status 2 otherwise). Without it the client asks first, naming the mission from the worker's saved name; a mission that is already finished is cancelled without a question, as locally. `mission delete` always asks (a mission the worker would refuse gets no question, only the refusal), and the prompt names the mission. |
| `-f` | Short form of `--follow` for `events`. |
| `-j` | Short form of `--json`. |
| `-m` | Short form of `--mission`. |
| `-t` | Short form of `--task`. |
| `--help` | Local argparse help; no API call. |
| `-h` | Alias for `--help`; local argparse help, no API call. |

Coordinator router declarations (`http::ROUTES`), including supporting auth, worker, token, stream, terminal and documentation routes:

| Method and route |
|---|
| `GET /healthz` |
| `GET /api/v1/auth/state` |
| `POST /api/v1/auth/setup` |
| `POST /api/v1/auth/login` |
| `POST /api/v1/auth/logout` |
| `POST /api/v1/auth/password` |
| `POST /api/v1/auth/step-up` |
| `POST /api/v1/auth/totp/enroll` |
| `POST /api/v1/auth/totp/confirm` |
| `POST /api/v1/auth/totp/disable` |
| `GET /api/v1/auth/sessions` |
| `DELETE /api/v1/auth/sessions/{id}` |
| `GET /api/v1/audit` |
| `POST /api/v1/auth/passkeys/registration/start` |
| `POST /api/v1/auth/passkeys/registration/finish` |
| `GET /api/v1/auth/passkeys` |
| `POST /api/v1/auth/passkeys/assertion/start` |
| `POST /api/v1/auth/passkeys/assertion/finish` |
| `POST /api/v1/auth/passkeys/re-enroll` |
| `POST /api/v1/auth/passkeys/step-up/start` |
| `POST /api/v1/auth/passkeys/step-up/finish` |
| `PATCH /api/v1/auth/passkeys/{id}` |
| `DELETE /api/v1/auth/passkeys/{id}` |
| `GET /api/v1/workers` |
| `POST /api/v1/workers` |
| `GET /api/v1/workers/{name}` |
| `DELETE /api/v1/workers/{name}` |
| `POST /api/v1/workers/{name}/restore` |
| `GET /api/v1/workers/{name}/doctor` |
| `GET /api/v1/workers/{name}/agents` |
| `GET /api/v1/workers/{name}/missions` |
| `GET /api/v1/workers/{name}/sessions` |
| `GET /api/v1/workers/{name}/usage` |
| `GET /api/v1/workers/{name}/audit` |
| `POST /api/v1/workers/{name}/gc` |
| `GET /api/v1/tokens` |
| `POST /api/v1/tokens` |
| `DELETE /api/v1/tokens/{name}` |
| `GET /api/v1/security/notifications` |
| `DELETE /api/v1/security/notifications/{id}` |
| `GET /api/v1/missions` |
| `POST /api/v1/missions` |
| `GET /api/v1/missions/{id}` |
| `DELETE /api/v1/missions/{id}` |
| `GET /api/v1/missions/{id}/events` |
| `GET /api/v1/missions/{id}/operations` |
| `GET /api/v1/missions/{id}/station` |
| `GET /api/v1/missions/{id}/agents` |
| `GET /api/v1/missions/{id}/settings` |
| `PATCH /api/v1/missions/{id}/settings` |
| `POST /api/v1/missions/{id}/steer` |
| `POST /api/v1/missions/{id}/finish` |
| `GET /api/v1/missions/{id}/rotation` |
| `PUT /api/v1/missions/{id}/rotation` |
| `GET /api/v1/missions/{id}/proposals` |
| `POST /api/v1/missions/{id}/proposals` |
| `POST /api/v1/missions/{id}/proposals/{n}/{action}` |
| `POST /api/v1/missions/{id}/{action}` |
| `POST /api/v1/missions/{id}/suspend-until-credits` |
| `GET /api/v1/missions/{id}/tasks` |
| `POST /api/v1/missions/{id}/tasks` |
| `GET /api/v1/missions/{id}/tasks/{n}` |
| `PATCH /api/v1/missions/{id}/tasks/{n}` |
| `POST /api/v1/missions/{id}/tasks/{n}/verify` |
| `POST /api/v1/missions/{id}/tasks/{n}/{action}` |
| `POST /api/v1/commands` |
| `GET /api/v1/commands/{id}` |
| `GET /api/v1/events` |
| `GET /api/v1/stream` |
| `GET /api/v1/diagnostics` |
| `GET /api/v1/openapi.json` |
| `GET /api/docs` |
| `GET /api/v1/worker/connect` |
| `GET /api/v1/terminal` |
| `GET /api/v1/worker/terminal/{session_id}` |

The regression test enumerates the argparse tree and Rust route policy table. Adding a command, option, or route requires updating this inventory; route method/path pairs are checked for exact coverage.

## Worker placement (ORCH-009)

`POST /api/v1/missions` without `worker` lets the coordinator choose the worker. A worker is eligible when the token may use it (a token restricted to some workers only ever sees those, also in the 409 reasons), it is online, its policy allows control and mission creation, the request `cwd` is inside one of its `allow_root` paths (compared by path component, `..` refused; otherwise `folder-not-allowed`), and, when the body names `providers`, the worker's latest `usage.snapshot` result reports one of them `ready`. When the body names `routes`, the snapshot's `routes` rows (`{route, provider, available}`, present when routes are configured on the worker) are checked: the worker is excluded only when every requested route has a row and none is available; a route without a row is unknown, does not exclude the worker, and the reason says `route readiness unknown`. The coordinator uses a snapshot that is at most 300 seconds old. For the other workers it starts one `usage.snapshot` fetch each (or reuses an unfinished fetch younger than 25 seconds), waits for all of them together and for at most 20 seconds in total (the worker's own bound), and treats a worker without an answer as having no usage snapshot. The test hook `BRIDGE_PLACEMENT_USAGE_WAIT_MS` shortens that wait. A request with an `Idempotency-Key` that was placed before returns the original worker and `placement`, even when the snapshots have changed since (the answer is kept in the coordinator `meta` table under `placement:<principal>:<key>` and pruned with the create command it belongs to). A request that names neither providers nor routes has no readiness condition. The eligible worker with the fewest active missions (`CREATED`, `RUNNING`, `PAUSED`, `STOPPING`) is chosen; a tie goes to the lowest worker name. A named `worker` always wins and is not checked against these conditions.

The response is the usual command envelope plus `placement`:

```json
{"request": {"operation": "mission.create"}, "placement": {"worker": "beta", "reason": "codex ready; 1 active mission; fewest of 2 eligible workers"}}
```

When no worker is eligible the answer is `409` with problem type `no-eligible-worker` and `error.details.workers`, a map of worker name to reason (`offline`, `does not allow control`, `does not allow mission creation`, `no usage snapshot available`, `none of codex is ready`).
