# Coordinator design

`bridge-coordinator` is a single Rust binary in `coordinator/`. It indexes
workers and missions, routes commands, projects events and serves the web UI.
It never runs providers or decides mission state (ARCH-003, ARCH-004). The
worker protocol is `protocol.md`.

## Process and files

- `bridge-coordinator init [--hostname NAME]... [--ip ADDR]... [--bind HOST:PORT]`
  creates the data directory (0700, best effort; it never chowns, and an existing
  empty directory such as a volume mount point is accepted), `coordinator.sqlite3`,
  a local CA (`ca.pem`, `ca.key`) and a server certificate signed by it,
  `config.toml` and a one-time `setup-token` file used to create the
  administrator. Private keys and tokens are 0600. On a directory that already
  holds a configuration, CA, server certificate and database, `init` prints
  `already initialised` and changes nothing (exit 0), so it can run on every
  container start. After a successful init it prints the HTTPS URL(s), the path of
  `ca.pem` and its SHA-256 fingerprint, the setup-token path and the browser trust
  steps (`install.md`).
  - Certificate names. Without `--hostname`/`--ip`, the certificate covers
    `localhost`, `127.0.0.1`, `::1`, the machine host name, `<host>.home.arpa`, and
    the machine's non-loopback global IPv4/IPv6 addresses (`netinfo.rs`: host name
    from `/proc/sys/kernel/hostname`; IPv4 from `/proc/net/fib_trie` plus the source
    address the kernel selects for a private destination via a connected UDP socket,
    which sends nothing; IPv6 from `/proc/net/if_inet6`, global scope only;
    link-local addresses are skipped). With any explicit `--hostname` or `--ip`,
    discovery is not used and the certificate covers exactly the given names plus
    `localhost`, `127.0.0.1` and `::1`. `cert renew` follows the same rule.
  - The CA is constrained (`certs.rs`): `basicConstraints` CA with `pathLenConstraint=0`
    and a critical `nameConstraints` extension that permits only the names of the server
    certificate at `init` time (DNS names, and each address as a single-host range),
    `localhost`, `home.arpa` and its subdomains, `127.0.0.0/8` and `::1`. Validity is 5
    years. A leaf for any other name does not validate, so a leaked `ca.key` or a CA
    imported into a browser cannot be used for other sites. `cert renew` verifies the new
    certificate against `ca.pem` with webpki before replacing any file and refuses names
    outside the constraints, listing them. `cert new-ca [--hostname ...] [--ip ...]`
    creates a new constrained CA and server certificate for the given names; the previous
    files are kept as `ca.pem.old-<UTC>` and `ca.key.old-<UTC>`. Browsers must import the
    new `ca.pem` and workers must be re-enrolled with it. A CA from before name
    constraints existed keeps working; `info` reports it as unconstrained.
  - `--bind` (or `BRIDGE_COORDINATOR_BIND` when the flag is absent) is written to
    `config.toml`; a non-loopback bind defaults to `exposure = "lan"`. Exposure is
    `loopback` by default and may be set to `lan` or `internet`. Old `lan_enabled`
    configs are migrated in place; `BRIDGE_COORDINATOR_LAN_ENABLED` remains a deprecated
    compatibility alias for `BRIDGE_COORDINATOR_EXPOSURE`. The default bind is
    `127.0.0.1:8443`.
- `bridge-coordinator serve --data-dir DIR` serves HTTPS (rustls; TLS 1.3 by
  default, with TLS 1.2 and AEAD suites only when `min_tls = "1.2"` is explicitly
  set for an older client). Session resumption tickets and 0-RTT are disabled. It
  refuses to start when a non-loopback bind is configured with `exposure = "loopback"`
  (NET-003). `exposure = "internet"` is refused unless TLS 1.3, a 90-day token lifetime,
  a public certificate or trusted TLS terminator, strict mutation/connection caps, a security
  webhook, an enrolled passkey and no non-expiring API tokens are present. Configure and
  enroll these controls while still on loopback or LAN, then enable Internet exposure. It holds an exclusive
  lock on `DIR/coordinator.lock` while running (released by the kernel on any
  exit). Logs go to stderr only; nothing is written outside the data directory
  (SQLite temporary storage is in memory). SIGTERM or SIGINT drains connections and
  exits within 10 s.
- By default `bind` serves the console/REST API, worker channel and health endpoint together. To
  split them, add `[listener_groups]` to `config.toml` and set any of `console_rest`,
  `worker_channel` and `health` to `HOST:PORT`. Once one group is configured, only the listed
  groups listen; omit a group to disable it. Each address follows the same loopback/LAN rule as
  `bind`. Connection and per-address limits are shared across all listeners. The `info` command
  reports the active groups; `health` checks the dedicated health listener when configured.
- `bridge-coordinator info` prints the URLs (flagging any that the server
  certificate does not cover), bind address, LAN state, CA path and SHA-256
  fingerprint and whether an administrator exists.
- `bridge-coordinator health` does an HTTPS `GET /healthz` against the configured
  bind (loopback for a wildcard bind: 127.0.0.1 for `0.0.0.0`, `::1` for `::`),
  verifies the certificate against `ca.pem` as `localhost`, and exits 0 when the
  answer is `200` with `{"status":"ok"}`, otherwise 1. The whole check is limited to
  3 s. It needs no shell, DNS or other tools, so it works as a container
  `HEALTHCHECK` and in monitoring.
- `bridge-coordinator check-config [--data-dir DIR] [--web-dir DIR]` validates
  `config.toml` and the `BRIDGE_COORDINATOR_*` environment variables without binding a
  port, opening the database or reading the keys. It reports every problem in one run,
  one line each, in the form
  `config error: <key> = <value>: <problem>; fix: <what to do>`, and exits 1; for a
  valid configuration it prints one `config ok: ...` line and exits 0. `serve` runs the
  same validation before it binds anything and prints the same lines. The checks
  (`config_check.rs`):
  - the file must be valid TOML; a syntax error is reported with its line number and
    stops the other checks, because no keys can be read;
  - an unknown key is an error. When a known key is within a small edit distance (or
    the unknown key is the start of a known one, such as `ws_ping_interval`), the line
    says `did you mean "<key>"?`; otherwise it lists the known keys;
  - each value must have the right type (`bind` string, `exposure` one of `loopback`, `lan`, `internet`, the deprecated `lan_enabled` boolean, limits
    whole numbers, `allowed_origins` list of strings, `web_dir` string) and range:
    `max_events_per_worker`, `max_connections`, `max_connections_per_ip` and the
    `*_secs` keys must be at least 1, `worker_reserve_connections` at least 0, and
    `ws_idle_timeout_secs` larger than `ws_ping_interval_secs` (compared with the
    default of the key that is not set);
  - `bind` must be `ip:port` with a numeric address and a port from 0 to 65535 (a host
    name is not accepted); a non-loopback `bind` (or listener group address) needs
    `exposure = "lan"` or `"internet"` (or the deprecated `lan_enabled = true`), taking the
    environment variables into account (`BRIDGE_COORDINATOR_EXPOSURE` wins over
    `BRIDGE_COORDINATOR_LAN_ENABLED`);
  - `trusted_proxies` (at most 64 CIDRs), `public_origin` (canonical HTTPS DNS origin),
    `security_webhook_url` (HTTPS, no credentials), `max_token_lifetime_days` (1 to 3650) and
    the Internet-exposure preconditions are checked with the same lines;
  - each `allowed_origins` entry must be `scheme://host[:port]` with `http` or `https`
    and no path; `web_dir` must contain `index.html` (not checked when `--web-dir` is
    given, as `serve` ignores `web_dir` then);
  - an environment variable with a bad value is reported under its own name:
    `BRIDGE_COORDINATOR_BIND` (same rule as `bind`), `BRIDGE_COORDINATOR_LAN_ENABLED`
    (a boolean), `BRIDGE_COORDINATOR_PUBLIC_PORT` (1 to 65535) and
    `BRIDGE_COORDINATOR_PUBLIC_NAMES` (each item a DNS name or IP address) and
    `BRIDGE_COORDINATOR_EXPOSURE` (`loopback`, `lan` or `internet`).
  Commands other than `serve` and `check-config` (for example `info` and `health`)
  load the file with the same checks for syntax, keys, types and ranges, but do not
  require a LAN exposure or an existing `web_dir`.
- `bridge-coordinator backup --output FILE` and `restore --input FILE` copy and
  replace the database; the procedure, the files a backup does not contain and the
  restore checks are in `install.md` (Backup and restore). `backup` works from one read
  snapshot at nice 19 and a capped write rate, so it does not stop serving; it prints
  size, progress and an estimate, refuses an estimate above `--budget-minutes` (default
  15) unless `--force`, and verifies the copy with `integrity_check`. `backup-check
  --backup-dir DIR --max-age-hours N` checks the newest snapshot for the pre-upgrade
  step, and `compact` (server stopped) rebuilds a database file that holds free pages.
- `bridge-coordinator setup-token` replaces the setup token file; it fails once an
  administrator exists.
- Environment variables (names in `config.rs`):
  - `BRIDGE_COORDINATOR_DATA_DIR`: data directory when `--data-dir` is not given;
    default `/var/lib/bridge-coordinator`.
  - `BRIDGE_COORDINATOR_BIND` (`host:port`) and `BRIDGE_COORDINATOR_EXPOSURE`
    (`loopback`, `lan` or `internet`): take precedence over `config.toml`.
    `BRIDGE_COORDINATOR_LAN_ENABLED` (`true`/`false`; `1/0`, `yes/no`, `on/off`)
    remains a deprecated alias.
  - `BRIDGE_COORDINATOR_PUBLIC_NAMES`: comma-separated host names and addresses that
    browsers and workers use. When set, they replace discovery for the certificate
    (`init`, `cert renew`) and for the URLs `info` prints. It is needed in a
    container, where the discovered names are container-internal. `compose.yaml` sets
    it from `BRIDGE_PUBLIC_NAMES`.
  - `BRIDGE_COORDINATOR_PUBLIC_PORT`: port in the printed URLs when it differs from
    the bind port (a published container port). `compose.yaml` sets it from
    `BRIDGE_PORT`.
  - `BRIDGE_COORDINATOR_TLS_CERT_FILE`, `BRIDGE_COORDINATOR_TLS_KEY_FILE` and
    `BRIDGE_COORDINATOR_TLS_CERT_NAME`: optional operator-file certificate, private key
    and exact SNI hostname. The file identity is served only for that hostname; other
    names continue using the internal CA. Valid replacement pairs are picked up for
    new TLS handshakes without restarting the server.
  - `BRIDGE_COORDINATOR_CONTAINER`: set by the container image. Network exposure is
    then decided by the published port, not by the configured bind.

  All other settings are keys of `config.toml`: `bind`, `exposure`, `tls_terminator`,
  `security_webhook_url`,
  `max_events_per_worker`, `max_token_lifetime_days` (maximum expiry for newly created API tokens,
  default 3650 days), `allowed_origins` (extra exact `Origin` values accepted for
  cookie-authenticated writes), `web_dir` (default: `web` next to the executable, then
  `/usr/share/bridge-coordinator/web`) and the limit keys in the table below. All
  defaults are defined in `config.rs` (`Config::default`); `init` generates
  `config.toml` from them.
- `bridge-coordinator worker add NAME` prints a new worker token once and
  stores its SHA-256 hash; `worker revoke NAME` deletes it.
- Optional worker mutual TLS is enabled with `worker_mtls = true` in
  `config.toml`. Worker enrollment then requires a coordinator-CA-issued client
  certificate. Run `bridge-coordinator worker add NAME --client-cert-file
  worker-client.pem --client-key-file worker-client.key`; the private key file
  is created with mode `0600`. The certificate and key are shown or written
  only at enrollment. `POST /api/v1/workers` also issues the client identity
  when this setting is on and returns it with the one-time token; keep the
  private key on that worker.
  The worker listener can be isolated with `listener_groups.worker_channel`;
  when isolated, it requires mTLS. On a combined listener, the worker routes
  still require a matching client certificate whenever `worker_mtls` is on.
- To rotate a worker token without re-enrollment, run
  `bridge-coordinator worker rotate-token NAME`, transfer the printed token
  securely to the worker, then run `llm-bridge worker rotate-token
  --token-file PATH` and restart the worker. The previous token remains valid
  until the staged token completes a worker hello with the enrolled worker ID;
  the staged token expires after 30 minutes. A wrong worker ID cannot promote
  it. Rotation keeps the worker ID, generation, opt-ins and mTLS certificate.
- `bridge-coordinator admin reset-passkeys` (local shell only) removes every passkey and the
  address they are bound to in the database, deletes all sessions and writes `passkeys.reset` to
  the audit log. The password and the authenticator are unchanged.
- Sessions and sockets: a sign-in with every required factor counts as verified for ten minutes.
  Open streams and terminals close at once when their session or token is ended through the API,
  and within one ping interval (`ws_ping_interval_secs`) when a command on the host ends it.
  Sign-out, ending a session, revoking a token, changing the password and verifying again do not
  count against `mutation_limit_global`; they are limited per session and per address.
- `bridge-coordinator admin reset-password [--temporary] [--keep-api-tokens] [--username NAME]`
  (local shell only; over SSH use the wrapper `llm-bridge-coordinator reset-password`, which
  runs it through `docker compose exec` or `sudo`; `install.md`, Locked out or forgot the
  password). On a terminal it asks for the new password twice without echo; with standard
  input redirected it reads one line. The password rules are those of `POST /auth/setup`
  and `/auth/password` (at least 15, at most 256 bytes). It deletes all sessions and
  revokes every API token (the number is printed) unless `--keep-api-tokens` is given,
  and writes the audit entry `password.reset` (actor `cli`, remote `local`).
  `--temporary` generates a one-time password, prints it once, and sets the
  change-required flag (see below). `--username` must name the only administrator
  account (there is exactly one). The command runs as the service user or as root; as
  root it gives the database files back to the data directory's owner.
  The change-required flag and the reset time are kept in the `meta` table (keys
  `password_change_required` and `password_reset_at`), so no schema migration is involved;
  a password change through `POST /auth/password` deletes both keys.
- `bridge-coordinator cert renew [--hostname ...] [--ip ...]` replaces the
  server certificate from the existing CA (names must be within the CA's name
  constraints); `cert new-ca` replaces the CA; `cert install --cert F --key F`
  installs administrator-provided files.
- `bridge-coordinator token create NAME [--scope SCOPE]... [--expires-days N]` prints an API
  token once in the identifiable format `lbr_pat_<16-lowercase-hex-id>_<64-hex-character-secret>`; only its
  SHA-256 secret hash, public ID and grants are stored, and `token revoke NAME` revokes it.
  Pre-prefix tokens remain accepted with their previous full-token hash until rotated; the coordinator scans their stored digests and compares each using the constant-time digest comparator.
  New tokens default to `read`; repeat `--scope` for `operate`, `terminal:view`, `terminal:write`
  or `admin`. `admin` grants every scope. Tokens expire after 90 days by default, and configured
  `max_token_lifetime_days` caps explicit expiry values; `--expires-days 0` creates a token with
  no expiry for LAN use. Existing tokens are migrated to `admin`
  so their previous permissions remain unchanged.

## HTTP API (all under `/api/v1`, JSON)

The generated OpenAPI 3.1 description is served at `/api/v1/openapi.json`; a
script-free reference page is served locally at `/api/docs`. The document is
generated from the route policy table and Rust response schemas, and its
committed snapshot is checked in CI. See the [API reference and examples](api.md)
for resource requests, CLI parity decisions and curl walkthroughs. Resource
routes adapt to the existing typed command layer; `/commands` remains available
for low-level clients.

Public:

| Method | Path | Notes |
|---|---|---|
| GET | `/healthz` | `{"status":"ok"}` with 200. While an audit write has failed and none has succeeded since, `503` with `{"status":"fault","faults":["audit-write-failed: ..."]}` (FIND-004). Without a fault it does not use the database; with one it retries an audit write (`audit.recovered`) at most every 2 s, so health recovers when the disk does. |
| GET | `/api/v1/auth/state` | `{setup_required, authenticated, passkey_sign_in_available, passkey_canonical_origin, password_policy: {min_length, max_length}, session_policy: {remembered, default}}` (each policy entry has `idle_secs` and `absolute_secs`). Passkey sign-in is advertised only on the canonical origin when credentials are registered and the request uses that origin. With a session cookie it adds `csrf_token`, `username` and `session: {remember, expires_at, idle_timeout_secs}`. It also adds `password_change_required` (true while a temporary password from `admin reset-password --temporary` has not been replaced) and, after a reset on the host, `password_reset_notice: {at, message}` (`at` is the UTC epoch of the reset; the message is "Your password was reset by an administrator on the host."). The notice stays until the password is changed through `/auth/password` or seven days pass. The password policy is the one `POST /auth/setup` and `/auth/password` enforce (length in bytes), so the browser shows the real rules before submission. |
| POST | `/api/v1/auth/setup` | `{setup_token, username, password}`; only while no administrator exists; consumes the token. |
| POST | `/api/v1/auth/login` | `{username, password, remember?, totp_code?, recovery_code?}`; with an authenticator turned on, one of the two codes is required and each works once. Under Internet exposure a password without an authenticator is refused. A missing or wrong code answers like a wrong password. `remember` (boolean, default false) selects the session lifetime: remembered sessions use an 8 h idle and 7 day absolute limit and a persistent cookie (`Max-Age`); other sessions use a 2 h idle and 12 h absolute limit and a browser-session cookie (no `Max-Age`). Sets cookie `__Host-bridge_session` (HttpOnly, Secure, SameSite=Strict, Path=/, no Domain; the `__Host-` prefix makes browsers refuse a copy set by another host name); returns `{csrf_token}`. Same error and comparable timing for unknown user and wrong password. |

Authenticated (session cookie, or `Authorization: Bearer <api token>`):

| Method | Path | Notes |
|---|---|---|
| POST | `/auth/logout` | Deletes the session. |
| POST | `/auth/step-up` | Browser session; `{password, totp_code?, recovery_code?}`. Replaces the cookie, CSRF token and session id and marks the session as verified for 10 minutes; returns `{csrf_token, fresh_auth_until}`. Creating and revoking API tokens and workers, passkey registration, renaming, removal and re-enrolment answer `403 step-up-required` without it, and `403 session-required` to an API token. Refused (`step-up-unavailable`) under Internet exposure without an authenticator. |
| POST | `/auth/passkeys/step-up/start` | Browser session, exact HTTPS DNS Origin; `{}` returns assertion options bound to this session. |
| POST | `/auth/passkeys/step-up/finish` | `{challenge_id, credential}`; like `/auth/step-up`, and the session counts as passkey-verified. `POST /tokens` requires that and answers `403 passkey-step-up-required` to a password-verified session: without a passkey, create tokens with `token create` on the host. |
| PATCH, DELETE | `/auth/passkeys/{id}` | Rename (`{name}`) or remove a passkey, after a step-up. Under Internet exposure the last passkey is kept (`409 last-sign-in-method`). |
| POST | `/auth/totp/enroll` | Browser session; `{current_password}`; returns `{secret, otpauth_uri}`. The authenticator is off until confirmed. RFC 6238, SHA-1, six digits, 30 seconds, one step of clock skew. |
| POST | `/auth/totp/confirm` | Browser session; `{code}`; turns the authenticator on and returns ten one-time recovery codes once (80 random bits each, stored as SHA-256 hashes; codes that a development build of schema 20 stored as Argon2id hashes stay valid, and cost an Argon2 run per code at each attempt, until the authenticator is turned off and on). The secret is stored in the database and in its backups as is. |
| POST | `/auth/totp/disable` | Browser session; `{current_password, code}`. |
| GET | `/auth/sessions` | Browser session; the signed-in sessions: `{id, created_at, last_seen, expires_at, remember, current}`. |
| DELETE | `/auth/sessions/{id}` | Browser session; signs that session out and closes its streams and terminals. |
| GET | `/audit` | `admin`; `limit` (1 to 500) and `cursor`; newest first, with `chain_valid`. The newest 100,000 entries are kept. Each carries the hash of the entry before it, so an edit or a removal between two retained entries is detected. Removing the oldest entries, all entries or the newest entries, or rewriting the whole chain with write access to the database, is not detected. |
| POST | `/auth/password` | Browser session; `{current, new, totp_code?, recovery_code?}` (a code is required while the authenticator is on); deletes every session. While `password_change_required` is true, every request made with a session cookie except this one, `/auth/logout` and `GET /auth/state` is answered with `403` and error code `password-change-required`. API tokens are not affected. A successful change clears the flag and the reset notice. |
| POST | `/auth/passkeys/registration/start` | Browser session plus CSRF and exact Origin required; `{name}` returns a five-minute, session-bound registration challenge and WebAuthn creation options. Only HTTPS DNS origins are supported; IP origins are refused. `public_origin` may be configured in `config.toml`; otherwise the first completed registration binds and persists it. Existing credentials without a recorded origin require this setting before startup. |
| POST | `/auth/passkeys/registration/finish` | Browser session plus CSRF and the same Origin required; `{challenge_id, credential}` verifies once and stores the passkey. |
| GET | `/auth/passkeys` | Browser session only; lists credential handle, operator label, AAGUID, creation and last-use times, and backup/synced state. It omits credential data and signature counters. |
| POST | `/auth/passkeys/re-enroll` | Browser session plus CSRF, exact allowed HTTPS DNS Origin, current password and `{confirm:true}` required. Deletes all passkeys and atomically binds the supplied matching `new_origin`; passkey registration must be completed again. Under Internet exposure nothing is deleted yet: the next passkey registered within ten minutes replaces the old ones and binds the origin. |
| POST | `/auth/passkeys/assertion/start` | Public sign-in start, exact HTTPS DNS Origin required; `{}` returns assertion options and sets a short-lived, single-use HttpOnly browser ticket. No registered credentials returns 404. |
| POST | `/auth/passkeys/assertion/finish` | `{challenge_id, credential}` plus the browser ticket and same Origin; verifies UV and creates a normal short-lived session cookie. |
| GET | `/workers` | name, stable id, state (`online`/`offline`), last_seen, versions, platform, capabilities, enrolled host name, and the active connection's peer address. The address is null while offline. |
| GET | `/workers/{name}` | The same safe worker summary fields as the list route. |
| POST | `/workers` | `{name}` → one-time `{token, mutual_tls}` and, when coordinator `worker_mtls` is enabled, the client certificate/private key. At most 256 enrolled workers; the 257th gets 409 `too-many-workers` (revoke one first). |
| DELETE | `/workers/{name}` | Revoke; closes its connection. |
| GET | `/tokens` | Token name, public ID (null for legacy tokens), scopes, creation, last-use timestamp and client address, expiry metadata, optional `allowed_cidrs`, and optional `allowed_workers`. Requires an administrator session or an `admin` token. |
| POST | `/tokens` | `{name, scopes?, expires_days?, allowed_cidrs?, allowed_workers?}`; `scopes` defaults to `read`, expiry to 90 days (`0` means no expiry on LAN). Explicit expiry cannot exceed `max_token_lifetime_days`. Up to 32 CIDRs may restrict client addresses; up to 32 existing worker names may restrict object access. Empty worker restrictions mean all workers. Worker-bound tokens see filtered worker/mission lists and must name an allowed worker on worker, mission and terminal routes; global audit, diagnostics, token management, and low-level `/commands` are denied. Returns the secret once. Requires a passkey-verified administrator session; API tokens are refused. Creation is audited. |
| DELETE | `/tokens/{name}` | Revoke a token and close its sockets. Requires a recently verified administrator session; API tokens are refused. Revocation is audited. |
| GET | `/security/notifications` | Active security events for the administrator: new sign-in address, API token creation, and repeated blocked sign-in failures. Requires an administrator session or an `admin` token. |
| DELETE | `/security/notifications/{id}` | Dismiss one active event. Requires an administrator session with CSRF and exact Origin, or an `admin` token. |
| GET | `/missions` | Mission index across workers with `worker`, `stale` (the worker is offline, or its mission data is behind its events: the worker's `mission_cursor` is below its event cursor; heartbeat and capacity-refresh events never cause that, see `protocol.md`). A mission may include bounded `needs_you: {kind, message, command}` when its native provider is waiting on a structured question; the message contains only question/choice text and the local answer command. A mission also includes, when the worker reports them, `attention: {kind, message, tasks}` or `null` (why the operator is needed: `approval`, `failed`, `blocked`, `operator`, `proposal`, `capacity` or `provider`; `message` at most 240 characters, `tasks` at most 8 task numbers); the digest fields (`task_counts`, `current_task`, `station`, `model`, `needs_kind`, `needs_tasks`) are described in `protocol.md`, Mission summaries. A worker that predates a field leaves it out, which clients read as unknown. A client can build an inbox from this one list without a `mission.status` call per mission. Optional query: `q` (case-insensitive substring of name, id, folder or worker), `worker`, `status` (comma list), `sort` (`name`, `status`, `worker`, `updated`), `order` (`asc`, `desc`), `limit` (default 100, maximum 500), `cursor`, or legacy `offset`. The reply adds `total`, `offset`, `next_cursor` and `statuses` (match counts per status, ignoring the status filter). Cursors are authenticated and encrypted, opaque, bound to the normalized filters and sort order, and cannot be combined with `offset`; use the returned `next_cursor` unchanged to fetch the next page. |
| POST | `/commands` | `{target, request}` where `request` is a `CommandRequest`. Optional `Idempotency-Key` replaces its `request_id`; replay returns the stored journal entry. A mutating command for an offline worker is queued with `state: pending`, returns 202 and `Location: /api/v1/commands/{request_id}`, and is delivered on reconnect. A read-only command for an offline worker is refused with 503 `worker-offline` and is not queued (protocol.md, "Read-only commands and offline workers"). The coordinator rejects unknown targets (404 `unknown-target`) and operations the worker did not advertise (`unsupported-operation`). Optional `wait_ms` (≤ 30000) waits for the result. |
| POST | `/missions` | Typed `mission.create`, operate scope. Body: the `mission.create` parameters and an optional `worker`. A named worker is used as given. Without `worker` the coordinator places the mission: it picks the online worker that allows control and creation, has a requested provider `ready` in its latest `usage.snapshot` (at most 300 s old, otherwise fetched concurrently with a 20 s total wait), has the request `cwd` inside an `allow_root`, honours `routes` rows of the snapshot, repeats its answer for a retried `Idempotency-Key` and has the fewest active missions, ties by name, and adds `placement: {worker, reason}` to the response. With no eligible worker the answer is 409 `no-eligible-worker` with `error.details.workers` (a reason per worker). `command_template` and verifier command or file fields return 422 `unsupported-remote-option`; `verifier_name` names a verifier from the worker's `[bridge.verifiers]` configuration. |
| GET | `/commands/{request_id}` | Journal entry: `state` (`pending`/`sent`/`acked`/`done`), `result`. |
| DELETE | `/missions/{id}?worker=NAME` | Typed `mission.delete`, operate scope. The JSON body must contain `{"confirm": true}` (optional `wait_ms`); without it the answer is `400 confirmation-required` and nothing is queued. The worker refuses a mission that is running, paused or stopping, or that has a live controller or station (`conflict`). When the worker reports the deletion the coordinator removes its copy of the mission (summary and stored events), records a tombstone and an audit entry `mission.delete`. See `protocol.md`, Mission deletion. |
| GET | `/missions/{id}/tasks?worker=&limit=&cursor=` | Typed `task.list`; default limit 50, maximum 1000. Returns a command result with `next_cursor` when another page exists. |
| GET | `/missions/{id}/events?worker=&limit=&cursor=` | Typed `mission.events`; default limit 50, maximum 1000. Legacy `after` remains available. |
| GET | `/missions/{id}/operations?worker=&limit=&cursor=` | Typed `session.list`; default limit 100, maximum 1000; returns metadata only. |
| GET | `/events?worker=&after=&limit=` | Stored events, ascending. |
| GET | `/stream` | WebSocket; pushes change notices: `worker` (state), `event`, `command` and `terminal`. A notice never carries events, request parameters or results, so its size does not depend on the data: see "Browser stream" below. |
| GET | `/terminal?worker=&mission=&mode=view\|write&cols=&rows=` | WebSocket for one remote terminal session. Session cookie (with exact Origin) or API token. The coordinator opens the session on the worker with `terminal.open` and relays the frames of `protocol.md` (Terminal sessions) unchanged after validation; the frame and backlog bounds are specified there and the session counts are in the limits table below (over the cap: `x` frame, close 1013). Each open is audited as `terminal.open`. The worker, not the coordinator, decides the writer role. |
| GET | `/worker/terminal/{session_id}` | Worker side of a session; worker bearer token; accepted once, only for a session opened for that worker. |
| GET | `/diagnostics` | Admin only. Versions, uptime, RSS, DB size, connected workers, queue depths, `enrolled_workers`, `missions_indexed`, `resources` (`worker_connections`, `outbound_queue_depth_max`, `outbound_queue_depth_total`, `stream_clients`, `terminal_sessions`, `terminal_input_frames_dropped`), `warnings` (workers over the mission cap), and `link_bytes` (messages and bytes since start by direction and message type), plus `status` (worst of all checks), `checks` and `backup`; see Diagnostics and backups below. |

### Diagnostics and backups (PRD-011, PRD-013)

Automatic backups are on by default. The serving process takes a backup every
`backup_interval_hours` (24) with the same `VACUUM INTO` implementation as `bridge-coordinator backup`
(read snapshot, paced write rate, 15 minute budget, free-space check, `integrity_check`), keeps the newest
`backup_keep` (7) as `coordinator-<UTC>.sqlite3` in `backup_dir` (default `<data dir>/backups`, directory
0700, files 0600) and removes older ones only after a new one succeeded. The first backup of a process
with none is taken a minute after start. An attempt that the budget or the free-space check refuses is
logged and recorded as `skipped` with the reason, and retried after at most an hour; any other error is
`failed`. Every attempt is recorded in `backup-status.json` in the backup directory. Config keys:

| Key | Default | Meaning |
| --- | --- | --- |
| `backup_interval_hours` | 24 | Hours between backups; `0` turns automatic backups off. |
| `backup_keep` | 7 | Backups kept (1 to 365). |
| `backup_dir` | unset | Directory; unset means `backups` in the data directory. |
| `backup_interval_seconds` | 0 | Test hook: when above 0, replaces `backup_interval_hours`. |
| `update_check` | false | Opt-in. When true, the serving process asks the public GitHub releases API once a day (hourly after a failed request) whether a newer release exists. |

`GET /api/v1/diagnostics` (admin) and `bridge-coordinator diagnostics [--json]` return `status` (`ok`,
`warn` or `fail`, the worst check), `checks` and `backup`. Each check is
`{value, status, fix}`; `fix` is text only when the status is not `ok`. `backup` holds `enabled`,
`interval_seconds`, `keep`, `dir`, `count`, `last_backup_at`, `last_backup_age_seconds`,
`last_backup_bytes`, `last_attempt_at`, `last_result` (`ok`, `skipped`, `failed`), `last_reason` and
`next_due_at`. The command line reads the database and files directly, so it cannot know uptime,
connected workers, event lag or growth; those checks show `null` there. It exits 1 when a check fails.
Nothing is sent off the host unless `update_check` is enabled. The optional update check is described
under [Update check](#update-check-prd-011-d57) below.

All thresholds are in one table, `diagnostics::THRESHOLDS`:

| Check | warn | fail |
| --- | --- | --- |
| `uptime_seconds` | below 60 s | none |
| `connected_workers` | fewer connected than registered | registered workers, none connected |
| `command_queue_depth` (all workers) | 50 or more | 100 or more |
| `event_lag` (per connected worker: seconds since the last message; connected workers refresh it every 600 s) | 1500 s | 3600 s |
| `database_size_bytes` | 1 GiB | 4 GiB |
| `database_growth_bytes_per_day` (projected, after an hour of samples) | 128 MiB | none |
| `disk_free_bytes` (data directory) | 1 GiB or less | 256 MiB or less |
| `last_backup`, automatic backups on | older than 2 intervals, no backup an hour after start, or the last attempt was skipped or failed | older than 7 intervals |
| `last_backup`, automatic backups off | older than 48 h, or none | older than 7 days |
| `server_certificate` | under 30 days left | under 7 days or expired |
| `ca_certificate` | under 90 days left | under 30 days |
| `schema_version` (database file against this binary) | none | any difference; the command line never migrates |
| `backup_directory` | exists and is accessible to group or others (Unix); its mode is left unchanged | none |
| `update_check` | warn when the cached result says a newer release exists ("update available: X"); ok otherwise, including "off", "up to date", "not checked yet" and "check failed: ..." | none |
| `version` | none | none |

`last_backup` takes the worse of the age grade and the result of the last attempt, so an old backup is a
failure even when the last attempt was only skipped. The backup age comes from the time stamp in the file
name, not from the modification time, and a stamp or attempt time in the future is not trusted.

The coordinator does not know a worker's newest event, so event lag is the silence of the worker link,
not a count of missing events.

Rotation owns the file name pattern `coordinator-YYYYMMDDTHHMMSSZ[-N].sqlite3` in `backup_dir`: only regular
files (not symbolic links) with exactly such a name are counted, ordered by the stamp and deleted beyond
`backup_keep`. Other files, including manual backups with other names, are never touched, and neither is
a file whose stamp lies more than a day in the future. A directory that already exists keeps its mode; the
coordinator sets 0700 only on a directory it creates. The scheduler sleeps at most 60 seconds at a time and
reads the wall clock again, so a backup that fell due while the machine was suspended is taken on resume.
Scheduled backups and the integrity check of the copy are interrupted at shutdown.
`bridge-coordinator diagnostics` opens the database read-only without migrating it.

Restore stays on the command line (`bridge-coordinator restore`, service stopped; see `install.md`).
A guided restore in the web console needs an administrator step-up (SEC2-008), an integrity check
before replacing the file and a restart of the service; it is not implemented in the API.

#### Update check (PRD-011, D57)

The update check is off by default (`update_check = false`). When it is enabled, a background task makes
one `GET` request to `https://api.github.com/repos/chrisgleissner/llm-tools/releases/latest`. After a
successful request it makes no other for 24 hours. A failed request is retried after an hour.

Exactly what is sent:

- a TCP and TLS connection from this host;
- the HTTP request line and the `Host` header;
- `User-Agent: bridge-coordinator`;
- `Accept: application/vnd.github+json`.

No cookies, no authorization header, no install ID, no version number, no host name, no worker or mission
data and no query string. Redirects are not followed. The timeout is 5 seconds. GitHub sees this host's
public IP address, as it does for any request.

The result is cached in `update-check.json` in the data directory, with mode 0600. The file holds the
check time, the latest version, and the error text when the check failed (for example `HTTP 403` or
`network error`). The response body is not stored. The result appears as the `update_check` check in
`bridge-coordinator diagnostics` and in `GET /api/v1/diagnostics` ("update available: X").

The coordinator never downloads or installs anything. To turn the check off, remove the key or set it to
`false`. With the default configuration the coordinator makes no outbound request for this feature. Tests:
`default_config_makes_no_request` in `src/update_check.rs`, and `default_config_makes_no_update_request_and_reports_off`
in `tests/update_check.rs`.

#### Support bundle (PRD-012)

`bridge-coordinator support-bundle --out FILE` writes an uncompressed tar archive. The file mode is 0600,
and the command refuses to overwrite an existing file. The members sit under `bridge-support-bundle/`:

- `manifest.json`
- `version.json`: coordinator, protocol and expected schema versions, SQLite version, OS and architecture
- `diagnostics.json`
- `config.json`
- `database.json`
- `logs.txt`

Redaction is an allow-list. Structured members copy only fields known to be safe and mark everything else
as omitted. A setting added later is omitted until it is listed in `bundle::config_view`.

- `config.json`: numbers and booleans of limits and switches, `exposure`, `min_tls`, the bind address
  only as a scope (loopback, private or other) and the port. For every optional string or list, it
  records only whether the value is set or how many entries it has.
- `diagnostics.json`: numbers, booleans, status words and static fix text. Strings such as directory
  paths and error text become `[omitted]`. Worker names are replaced by `worker_1`, `worker_2` and so on.
- `database.json`: schema version, page counts, file and WAL sizes, and a row count per table name. It
  never contains a row or a column value. The database file itself is never included.
- `logs.txt`: from `journalctl -u bridge-coordinator`, when available. No message text is copied. Each
  record is reduced to time, level, target and an event ID from an allow-list of the coordinator's static
  messages (`bundle::LOG_EVENTS`); other lines count as `unrecognized`. The member holds a histogram of
  the IDs and the last 300 records.

The test `tests/support_bundle.rs` seeds a password hash, API token hashes, a TOTP secret, a prompt,
private addresses, a webhook URL with a token and a host name. It builds the bundle and asserts that none
of these values appears in any member.

#### Schema migration and downgrade (PRD-003)

The schema version is `PRAGMA user_version`. Migrations are forward only and run automatically at start.
Before the first migration of an older database, the coordinator copies the database to
`pre-migration-v<from>-to-v<to>-<UTC time>.sqlite3` in the backup directory. The copy uses the same online
backup code as `bridge-coordinator backup`, and its integrity is checked. The file name does not match the
automatic rotation pattern, so rotation never deletes it. If the backup fails, the coordinator does
not start. A later start with the same database content reuses that file when it passes the integrity
check. At most `backup_keep` (at least 2) files are kept for one migration, and the oldest is always one of
them. Command-line tools that open the database make the same backup before they migrate.

A database written by a newer coordinator is refused at start. The refusal message names both schema
versions, the newest backup found in the backup directory, and the `bridge-coordinator restore` command.
The database is not modified.

Tests: `tests/migrations.rs` opens a fixture database for every schema version that existed (1 to 19).
The fixtures are generated by `scripts/make_coordinator_schema_fixtures.py` from the commit that introduced
each version. Schema 15 was never the target of a commit; the fixture is the schema 14 fixture after only the
14 to 15 step, the state of a start that stopped between the two steps. The test asserts
that the seeded rows survive and that `user_version` reaches the current version. A test fails when a new
schema version has no fixture. The old-worker and new-coordinator protocol matrix is not part of this change.

### Browser stream

`/stream` sends one JSON text message per change; none of them grows with the data. A console that
needs details reads them with an ordinary request when a notice says something changed.

| `type` | Fields | Sent |
|---|---|---|
| `worker` | `worker`, `state` (`online`, `offline`, `revoked`), `generation` | A worker connected, disconnected or was revoked. |
| `event` | `worker`, `cursor` (the worker's stored event cursor), `count` (events in the accepted batch), `first_event_id`, `last_event_id`, `missions`: a list of `{id, events, last_event_id, summary}`, one per mission that has events or a changed summary in the batch (at most 16, missions with events first; `truncated` is true when more were cut), `task_missions`: ids of missions (at most 16) with an event that names a task | The coordinator accepted an `events` batch that stored events or changed mission summaries. At most one per batch (25 events), about 100 bytes plus 80 bytes per mission. The hub drops any stream message above 4 KiB. |
| `command` | `command`: `request_id`, `target`, `operation`, `mutating`, `state`, `outcome` (when done), `created_at`, `updated_at` | A command was queued, sent, acknowledged or finished. It has no `request` and no `result`; `GET /commands/{request_id}` returns the whole entry. |
| `terminal` | `worker`, `mission_id`, `state`, `mode`, `reason` | A terminal session changed state. |

Before DOG-021 an `event` message carried the whole batch (up to 16 KB) and a `command` message the
whole journal entry including the result, and a browser received 414 MB in one session. A console
now reacts to an `event` notice by reading `GET /missions` (replicated summaries with task counts,
current task, station and model; see protocol.md, "Mission summaries") and `GET /events?worker=&after=`
(stored events, no worker round trip). It sends a worker command (status or task list) for a mission
only when that mission's summary changed.

Every state-changing request authenticated by cookie needs header
`X-CSRF-Token` equal to the session's token and an `Origin` equal to the
coordinator's own origin; WebSocket upgrades check `Origin` too (AUTH-007).
Cookie requests carrying Fetch Metadata must be `same-origin`, with the single
exception of a top-level `GET` navigation to a console HTML page; cross-site API,
asset and WebSocket requests are rejected. Requests with no Fetch Metadata remain
usable by non-browser clients and are still subject to authentication, exact
Origin and CSRF rules where applicable.
Bearer API tokens are not subject to CSRF checks because browsers never send
them automatically.

API errors are RFC 9457 problem details (`application/problem+json`) with a
stable type URI derived from the existing error code. The nested `error` object
is retained for the current web client. Unknown API paths return a problem
response; unsupported methods return 405 with an `Allow` header.

## Public API contract and compatibility

Use a token in the `Authorization: Bearer` header over HTTPS. New tokens default
to `read`; mission and task changes need `operate`; terminal viewing and control
need `terminal:view` and `terminal:write`; worker administration, token
management and diagnostics need `admin`. The browser console uses its session
cookie and CSRF token; worker channel routes accept only that worker's credential.
Bearer credentials are never accepted in URLs. `/tokens` and `/diagnostics` are
admin-only even though their methods are `GET`.

For a mission or task action that creates a durable worker command, send an
`Idempotency-Key` that is unique to the intended action. The coordinator stores
it as the durable command request ID; retrying the same key replays its stored
outcome. An offline worker returns `202 Accepted` and a
`Location` pointing at `/api/v1/commands/{request_id}`. Poll that resource until
the command is terminal. If the outcome is `uncertain`, a submission returns
`409` with problem code `uncertain-outcome` and a `Location` for the stored
command, never a success status. Treat the outcome as unknown and inspect mission
state before deciding what to do next; it is not a success receipt. The protocol
accepts only the outcomes `ok`, `accepted`, `applied`, `rejected`, `failed` and
`uncertain` in a worker's command result.

Task reads return an `ETag` with the task revision when the worker answers
synchronously. Send that value in `If-Match` on an amend or verification request.
The coordinator passes it to the worker as `expected_revision`; a stale revision
returns `412 Precondition Failed`. A body revision and header must agree.

Lists have stable sorting and bounded pages. Mission lists default to 100 entries
and cap at 500; task and event lists default to 50, and operation lists to 100,
each with a maximum of 1000. Prefer the opaque `cursor` and the returned
`next_cursor`; reuse it unchanged with the same worker, mission, resource and
filters. Cursors are authenticated and encrypted. `offset` and event `after`
parameters are retained for compatibility where documented. Token and passkey
timestamps are RFC 3339 UTC strings; all other timestamps (worker `last_seen`,
session `expires_at`, command and notification times) are Unix epoch seconds.

The generic command resource (`POST /commands`, `GET /commands/{id}`) and the command notices on
`/api/v1/stream` are limited by principal. The creator of a command, holding its operation's scope,
receives the record without fields that name secrets, credentials, environment variables, terminal
content, `cwd`, `repo_identity`, `objective` or `config`. An admin reading another principal's command
receives identifiers, state, outcome, error code and times. Others receive `404` and no notice. Mission and
worker resources keep mission content, so `--target` output matches the local CLI. Terminal content is
only available on the WebSocket and needs a terminal scope.

A retry of a mutating command with the same principal and idempotency key uses the same command ID, also
after the coordinator has pruned the row, so the worker's journal can recognise it.

Errors use `application/problem+json`. The stable problem `type` and `code`
identify the existing coordinator error. Common statuses include `401` for a
missing/invalid credential, `403` for a missing scope, `409` for a conflicting
state, `412` for a stale task revision, `415` for a non-JSON mutation body, and
`429` for a rate limit. Bearer-authenticated mutations allow 30 requests per
token and 120 per client address in each rolling 60-second window. A limited
request includes `Retry-After`. Every bearer use and mutation is audited with
token metadata and request ID; the secret itself is never logged. Cookie-session
mutations and public passkey ceremony requests also consume the per-address
budget, without a per-token budget.

Within `/api/v1`, additive fields and operations may be introduced without a
version change. A breaking change requires `/api/v2`. Before retiring a v1
operation, responses will include `Deprecation` and `Sunset` headers and the API
reference will state the replacement and removal date. The sunset date will be
at least 90 days after the deprecation notice. The generated OpenAPI document
and compatibility test are the reviewable contract for each release.

## Limits and timeouts (COORD-004, NET-010)

| Limit | Default | Setting |
|---|---|---|
| Concurrent TCP connections, all kinds | 256; a connection over the cap is closed immediately after `accept` | `max_connections` |
| Concurrent connections per client address (IPv6 counted by /64) | 32; over the cap is closed immediately. Behind a proxy or a published container port the connection cap sees the proxy address; authenticated rate limits use the trusted forwarding address when configured | `max_connections_per_ip` |

### Reverse proxy client addresses

The coordinator ignores `Forwarded` and `X-Forwarded-For` unless the direct TCP peer belongs to a CIDR in `trusted_proxies` (empty by default). Configure only the addresses of proxies that remove client-supplied forwarding headers and set their own. The coordinator accepts at most 2 KiB and 16 hops, walks the chain from the direct proxy toward the client, and falls back to the TCP peer if parsing fails. These headers affect client-address rate limits and audit metadata; they do not change request authentication or origin checks. Do not trust a proxy network shared with untrusted clients.
| Worker reserve | 16 of the 256 slots (at most a quarter of `max_connections`) are used only after the other slots are full. A connection in the reserve has a 5 s handshake and header limit and may only carry `/api/v1/worker/*` with a valid worker token; any other request gets 503 and the connection is closed. Unauthenticated clients that fill the general slots therefore cannot stop workers from reconnecting | `worker_reserve_connections` |
| TLS handshake | 10 s | fixed |
| Wait for the next HTTP request header (keep-alive idle and slow-header limit) | 30 s | `http_idle_timeout_secs` |
| Receive a complete request body once the handler reads it (slow-body limit); the connection is closed with 408 | 30 s | `request_body_timeout_secs` |
| Browser `/stream` and `/terminal` WebSockets | server ping every 30 s; closed with 1001 `idle timeout` when nothing (pong or message) arrived for 90 s, checked at each ping | `ws_ping_interval_secs`, `ws_idle_timeout_secs` |
| Enrolled workers | 256; the 257th enrolment gets 409 `too-many-workers` | fixed |
| Missions indexed | 5 000 per `hello` (`invalid-message`); 10 000 summaries per worker, over which the finished ones the coordinator touched longest ago are dropped and, if all are active, the newest excess is not indexed (diagnostics warning `missions-over-cap`); a hello is never answered with an error for this | fixed |
| Worker connections | 64; ping every 20 s; closed after 60 s of silence | fixed |
| Terminal sessions | 16 per worker, 64 total | fixed |
| Terminal relay queues | 256 KiB of worker output awaiting a browser and 128 KiB of browser input awaiting a worker per session; at the 64-session cap, queued frame text is at most 24 MiB total; browser input is also at most 64 KiB decoded per frame | fixed |
| Request body | 1 MiB; 4 KiB on `/api/v1/auth/*` (413 above) | fixed |
| Request bodies above 64 KiB buffered at once | 8 (over that: 503 `busy`, so at most 8 MiB of large bodies in memory); a body above 64 KiB takes a slot only after authentication | fixed |
| Pre-hello worker connections | 1 per worker token, 10 s to send hello (second connection: 429) | fixed |
| Graceful shutdown | 10 s | fixed |
| Per-connection outbound queue | 256 messages (full queue closes the connection; the worker reconnects and the journal redelivers); durable pending requests also have a 64 KiB per-request, 512 KiB per-worker and 8 MiB coordinator-wide byte cap | fixed |
| Worker protocol event batch | 500 events and 128 KiB serialized event data maximum (the whole message remains capped at 1 MiB) | fixed |
| Browser `/stream` sockets | 128 in total and 16 per login session or API token (Bridge has one operator, so every session is the same person and one user cannot starve another; no per-user quota is planned); over either the upgrade gets 503 `busy` with Retry-After. An upgraded WebSocket no longer holds a TCP connection slot | fixed |
| Browser change stream | 32 retained messages, each at most 4 KiB; event and command bodies are fetched through their scoped API resources rather than retained in the fan-out ring | fixed |
| Worker terminal status queue | 16 small messages per terminal; reason text is capped at 256 bytes and excess advisory updates are dropped | fixed |
| Stored events per worker | 50 000, oldest deleted first, in passes that keep 90 % of the cap once it is reached (worker databases keep the authoritative copy) | `max_events_per_worker` |
| Completed commands kept | rows 7 days and at most 5 000; the result body of a read-only command is dropped after 1 hour and that of a mutating command after 1 day (the outcome stays; results of 1 KiB or less stay whole) | fixed |
| Mission tombstones kept | 90 days, and at most 10 000 per worker (oldest deleted first); table `mission_tombstones`, created with `IF NOT EXISTS` when the database opens, so the schema version does not change | fixed |
| Database calls | run off the async worker threads (`block_in_place`); writes get the writer connection in arrival order, wait at most 3 s for it, and at most `max_connections` + 32 may wait (every connection has one call in flight); reads (lists, auth state, token and session lookups) use up to four read-only connections to the same WAL file and never wait for a commit, otherwise the request gets 503 `database-busy` with `Retry-After: 2`. `/healthz` does not use the database (it reads an in-memory audit fault flag; only while a fault is set does it retry an audit write) | fixed |
| Retention and vacuum passes | hourly and at start, on a blocking thread, 50 rows per statement with the database lock released between statements; databases created by this version use incremental auto-vacuum and each pass returns up to 8 MiB of free pages; the write-ahead log file is cut back to 16 MiB after a checkpoint. A database created earlier keeps its free pages until `compact` | fixed |
| Login failures | 5 per minute per client address (IPv6 by /64) and per username; see below | fixed |
| Bearer mutations | 30 per token and 120 per client address by default in a rolling 60-second window; rejected requests receive 429 with `Retry-After` | `mutation_limit_per_token`, `mutation_limit_per_address` (1–10,000) |
| All signed-in writes | 600 per rolling 60 seconds, across sessions, tokens and addresses; 300 under Internet exposure | `mutation_limit_global` (1–10,000) |
| Repeated sign-in failures | A client address that keeps failing gets a longer `Retry-After` each time, up to 15 minutes; restarting the coordinator clears it | — |
| 5xx answers | `X-Correlation-ID` header and `correlation_id` field; the log line `coordinator internal error correlation_id=…` carries the same ID | — |

Every bearer-authenticated API request also writes an audit row with the token name,
granted scopes, method, path, client address and supplied request ID. The bearer
secret is never recorded. Mutation counters are in memory and reset on coordinator
restart.

Login rate limiting. Before the body is read and before Argon2 runs, a login reserves
one attempt for the client address under the limiter lock. Attempts still in progress
count against the limit, so 60 simultaneous wrong passwords from one address let 5
reach Argon2 and answer the other 55 with 429. A failure is recorded when the attempt
ends (also when the client disconnects mid-check); a successful login releases the
reservation. When the table of tracked keys (4096) is full of live entries, a new key
is refused with 429 instead of being left untracked. The per-username limit stops
guessing from many addresses but is not applied to an address with a successful login
in the last 7 days (stored as a salted hash of the address, `known_addrs`), so bad
passwords sent for `admin` by others cannot lock the administrator out of the
addresses they normally use. The per-address limit applies to every address, and
known addresses may use a small reserve in the key table. The administrator logging in
from a new address while someone is guessing `admin` waits for the window (at most a
minute) or restarts the coordinator, which clears the in-memory counters.

`ws_idle_timeout_secs` must be larger than `ws_ping_interval_secs`. The worker-side
terminal WebSocket is not subject to the browser ping rule: the worker control
connection already has its own liveness check and ends the session when it drops.
The limits are per process; they bound resource use but are not a substitute for a
firewall (see `install.md`).

## Storage

SQLite (WAL, `synchronous=FULL`) with `PRAGMA user_version` migrations:
`workers`, `missions`, `events`, `commands`, `admin`, `sessions`,
`api_tokens` (with `expires_at`), `audit`, `worker_generations` (per-name
high-water mark of issued generations; survives `worker revoke`, so a worker that is
revoked and added again receives a generation above every earlier one),
`known_addrs` and `meta` (schema version 2). Passwords use Argon2id (19 MiB, t=2, p=1, unique salt);
session and API tokens are 32 random bytes stored as SHA-256 hashes.

## Static files and compression

The web build writes a gzip copy next to every text asset (`app-HASH.js.gz`, `index.html.gz`, stylesheets, JSON). A request that accepts gzip (`Accept-Encoding`,
not `gzip;q=0`) for an HTML, JavaScript, CSS, SVG or JSON file gets the `.gz` copy with `Content-Encoding: gzip`; every response for such a type carries
`Vary: Accept-Encoding`. The copy is read through the same check as any file (inside the web root after canonicalisation). A file without a copy, and a client
that does not accept gzip, get the plain file. The coordinator does not compress anything itself, so a web directory built by an older release is served as before.
The first load is about 75% smaller for a client that accepts gzip, which matters on a slow link (PRD-037 T37).

## Content Security Policy

Static files are served with `default-src 'self'`, `script-src 'self'` and
`style-src 'self' 'unsafe-inline'`. Inline styles are allowed because xterm.js
6 creates `<style>` elements at runtime and has no nonce option; scripts stay
restricted to the coordinator's own files.

## Integrity check at start, command re-delivery and audit failures (FIND-002, FIND-003, FIND-004)

- **Start.** `serve` runs `PRAGMA quick_check` on the database before it binds a listener. A file that fails the
  check, or that SQLite reports as malformed when it is opened, makes `serve` exit with status 1 and a message that
  names the failure and the recovery: stop the service, run `bridge-coordinator restore --data-dir DIR --input
  BACKUP.sqlite3` (`install.md`, Backup and restore) and start it again. The coordinator does not serve any request
  from a damaged file, so `/healthz` is not reachable either. `quick_check` reads every page once. On a 210 MB
  database with a warm file cache it added about 0.2 s to start; when it takes 2 s or more the time is logged. A
  cold cache is limited by the disk read rate (about 2 s per 200 MB at 100 MB/s).
- **Lost frames.** A mutating command that stays `pending`, `sent` or `acked` for 10 s without a result is sent
  again on the same connection. The check runs every 5 s, so the repeat arrives 10 to 15 s after the last state
  change, and again after every further 10 s until the result arrives. The worker answers a repeated request id
  from its stored outcome (`command.ack` with `status: duplicate`, the first `command.result`), so the effect
  happens once. No protocol field was added. Read-only commands are never repeated (see `protocol.md`).
- **Audit writes.** A new mutating command (`POST /commands`, with the typed routes built on it) is stored together
  with its `command.submit` audit entry in one transaction. When the audit insert fails the transaction is rolled
  back, no command exists, and the client receives 500 `internal`. An audit write that fails after its action has
  already taken effect (token or worker creation and revocation, sign-in, and so on) cannot undo the action; it
  is logged on stderr and `/healthz` answers 503 with `audit-write-failed` until a later audit write succeeds; while the fault is set, `/healthz` retries the write itself every 2 s at most and records `audit.recovered` when it works.
