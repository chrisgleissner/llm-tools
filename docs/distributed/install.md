# Installing and operating the coordinator

The recommended deployment is the container image (next section). It runs on any
Linux host with Docker or another OCI runtime, on amd64 or arm64, and keeps the
host OS untouched. A native install with systemd on Debian-family Linux (including
DietPi) is a supported alternative. Both use the same runtime defaults
(`Config::default` in `coordinator/src/config.rs`, overridable by `config.toml` in
the data directory and by `BRIDGE_COORDINATOR_*` environment variables). Workers
always run natively on the workstations that hold the provider CLIs (see
`DECISIONS.md` D6).

Where to find each topic: configuration keys, environment variables, limits and
timeouts are in `coordinator.md`; the wire format is in `protocol.md`; running a
worker, the audit log, day-to-day checks and troubleshooting are in
`operations.md`; trust boundaries and security reasoning are in `threat-model.md`;
measurements are in `benchmarks.md`. This file covers installation, certificate
trust, backup of the coordinator, recovery and upgrades.

To remove an installation, see [uninstall.md](uninstall.md).

## Container deployment (recommended)

The image contains only the static `bridge-coordinator` binary and the web files
(`FROM scratch`, about 6.5 MB). It runs as UID 65532 with a read-only root
filesystem, no capabilities and no privileged mode; all state lives in the `/data`
volume (SQLite database, CA and server keys, `config.toml`, setup token). Logs go to
stdout/stderr. `SIGTERM` drains connections and exits within 10 s. The image health
check runs `bridge-coordinator health`.

If the host's LAN or another Docker host network overlaps Docker's default bridge
`172.17.0.0/16`, set `bip` and `default-address-pools` in `/etc/docker/daemon.json`
(for example `"bip": "172.30.1.1/24"` and
`"default-address-pools": [{"base": "172.29.0.0/16", "size": 24}]`) before starting
Docker; otherwise starting the daemon cuts the host's network.

Build it from this repository (cross-compiles static musl binaries for amd64 and
arm64 on the build host with cargo-zigbuild; nothing is compiled inside an emulated
container):

```sh
container/build.sh --load                                   # this host's architecture, into Docker
container/build.sh --oci bridge-coordinator.oci.tar         # amd64 + arm64 archive
docker load < ...  /  skopeo copy oci-archive:... docker-daemon:...   # on the target host
```

Run it with `container/compose.yaml`. By default it publishes port 8443 on
`127.0.0.1` only. To reach it from the LAN, create `.env` next to `compose.yaml`:

```sh
BRIDGE_PUBLISH_ADDRESS=192.0.2.20        # host LAN address (or 0.0.0.0 for every interface)
BRIDGE_PUBLIC_NAMES=bridge.home.arpa,192.0.2.20
BRIDGE_PORT=8443                           # host port
```

`BRIDGE_PUBLIC_NAMES` are the names browsers and workers use. The compose file passes
them to the container as `BRIDGE_COORDINATOR_PUBLIC_NAMES` (see `coordinator.md`,
Environment variables). Publishing on the LAN is not authentication; the login, the
CA and the firewall guidance below still apply.

First run and day-to-day administration (no shell is needed or present in the image):

```sh
docker compose run --rm coordinator init                       # CA, certificate, config, setup token
docker compose up -d
docker compose cp coordinator:/data/ca.pem .                   # import into browsers (Trusting the certificate)
docker compose cp coordinator:/data/setup-token .              # create the administrator in the browser
docker compose exec coordinator bridge-coordinator info
docker compose exec coordinator bridge-coordinator worker add build-1     # prints the worker token once
docker compose exec coordinator bridge-coordinator token create laptop --scope read --scope operate    # API token for llm-bridge remote login (expires in 90 days, --expires-days N; add terminal:view only if needed)
docker compose exec coordinator bridge-coordinator admin reset-password          # prompts twice; over SSH use llm-bridge-coordinator (Locked out or forgot the password)
docker compose exec -T coordinator bridge-coordinator admin reset-password < new-password.txt    # non-interactive: the new password is read from stdin
docker compose exec coordinator bridge-coordinator cert renew             # new server certificate; names must be within the CA's name constraints (see "Trusting the certificate")
docker compose exec coordinator bridge-coordinator backup --output /data/backup-2026-11-05.sqlite3   # online; low priority, prints size, progress and ETA
docker compose stop && docker compose run --rm coordinator restore --input /data/backup-2026-11-05.sqlite3 && docker compose start
```

`init` on an initialised volume prints "already initialised" and changes nothing.
`restore` refuses while the server holds the data-directory lock, so stop it first.
Copy backups off the volume with `docker compose cp`; back up the whole volume (for
example `docker run --rm -v <project>_bridge-data:/data -v "$PWD":/out busybox tar
-C /data -czf /out/bridge-data.tgz .` with the server stopped) to include the CA and
server keys.

Resources: `compose.yaml` sets `mem_limit` and `memswap_limit` to 96 MiB
(`BRIDGE_MEMORY_LIMIT`), 64 processes (`pids_limit`) and one CPU (`BRIDGE_CPUS`). The
measurements behind the 96 MiB limit are in `benchmarks.md`. Log files are capped at
3 x 1 MB by the `json-file` options.

Client addresses: the login rate limits and the per-address connection cap
(`max_connections_per_ip`; defaults in `coordinator.md`, Limits and timeouts) key on
the client address the coordinator sees. Docker's userland proxy, used for connections to a port published on
loopback, and the port forwarder of rootless Docker replace the client address
with a gateway address, so all clients that arrive that way share one address and
one set of limits. Rootful Docker keeps the real address for LAN clients that are
forwarded by iptables. When several people or a reverse proxy share one address,
raise `max_connections_per_ip` in `/data/config.toml`.

Verified on x86-64 (rootless Docker 29.9): init, idempotent init, health check,
loopback-only publishing, administrator setup, worker add and token create through
`exec`, a native worker connecting with `--allow-control` and answering
`llm-bridge --target` commands, backup, restore refused while running and done while
stopped, password reset, certificate renewal, restart with data kept, and stop in
0.3 s.

### Enable passkeys (optional)

1. Create `container/tailscale.env` with `TS_AUTHKEY=...`, `BRIDGE_TAILSCALE_CERT_NAME=bridge.<tailnet>.ts.net`, `BRIDGE_COORDINATOR_TLS_CERT_FILE=/certs/bridge.crt`, and `BRIDGE_COORDINATOR_TLS_KEY_FILE=/certs/bridge.key`; protect it with `chmod 600 container/tailscale.env`.
2. From the repository root, run `cd container` then `docker compose --env-file tailscale.env --profile tailscale up -d`; use both flags for future Compose commands.
3. Install the Tailscale app on your phone and join the same tailnet.
4. The renewer obtains a certificate after Tailscale connects and renews it every 60 days; the coordinator switches to valid replacement files for new handshakes without restart.
5. Open `https://bridge.<tailnet>.ts.net:8443` once the renewer has created the certificate.

If you already have a trusted certificate and hostname, supply those files instead; no domain provider integration is required.
The first completed passkey registration fixes `public_origin`; existing passkeys from an earlier coordinator version need that origin set explicitly in `config.toml` before startup.

## Windows

On Windows (x86-64 and ARM64) the coordinator and the remote client are supported;
workers and the standalone Bridge are not (decision D8 in `DECISIONS.md`). Build or
download `bridge-coordinator.exe`, then run it from PowerShell:

```powershell
.\bridge-coordinator.exe init --data-dir $env:LOCALAPPDATA\bridge-coordinator
.\bridge-coordinator.exe serve --data-dir $env:LOCALAPPDATA\bridge-coordinator
```

Windows has no permission bits, so the files are created normally; the access control
list inherited from the data directory protects `ca.key`, `server.key`, `setup-token`
and the database. Use a directory only your account can read. There is no systemd unit;
run the coordinator as a service with your usual tool, or use the container
deployment. `llm-bridge --target NAME COMMAND`, `llm-bridge remote login` and
`llm-bridge worker list` work on Windows; every other command prints
`not supported on Windows` and exits with status 2.

## Native install with systemd (alternative)

You need a prebuilt `bridge-coordinator` binary for the target architecture, and
optionally the built web interface directory.

```sh
sudo deploy/install.sh --binary ./bridge-coordinator --web-dir ./web --lan
```

`deploy/install.sh` (POSIX shell, safe to run again):

1. creates the system user `bridge` (no login shell),
2. installs the binary to `/usr/local/bin` and the web files to
   `/usr/share/bridge-coordinator/web`,
3. runs `bridge-coordinator init` as `bridge` in `/var/lib/bridge-coordinator`
   (an initialised directory is left unchanged),
4. installs and enables `bridge-coordinator.service`,
5. prints the `info` output: URL(s), CA path and fingerprint, setup-token path.

Run either the native service or the container on a host, not both: both listen on
port 8443 and keep separate data. Before switching to the container, run
`sudo systemctl disable --now bridge-coordinator`; a unit that is only stopped starts
again at the next boot and takes the port before Docker starts the container.

Options: `--bind HOST:PORT`, `--lan` (same as `--bind 0.0.0.0:8443`), repeatable
`--hostname NAME` and `--ip ADDR` (certificate names; they replace automatic
discovery), `--prefix DIR` (stage files below DIR, no user, no systemd), and
`--dry-run` (print every action, change nothing).

`init` with no names discovers the certificate names (`coordinator.md`, Process and
files). If the address of the machine changes later, issue a new certificate
(Recovery below).

After install, open the printed URL, import the CA (next section), and create the
administrator with the content of the setup-token file. The token is consumed by that
step.

The unit runs as `bridge` with `NoNewPrivileges`, `ProtectSystem=strict`,
`ProtectHome`, `PrivateTmp`, an empty capability set, address families limited to
IPv4, IPv6 and Unix sockets, `MemoryMax=96M` (the same limit as the container, see `benchmarks.md`),
`Restart=on-failure` and `TimeoutStopSec=20` (the coordinator drains for up to 10 s on
SIGTERM). Binding a port
below 1024 needs a drop-in granting `CAP_NET_BIND_SERVICE`; the unit file shows the
two lines.

Health check: `bridge-coordinator health --data-dir /var/lib/bridge-coordinator`
exits 0 when `GET /healthz` over HTTPS answers `{"status":"ok"}` (verified against
the local CA, at most 3 s) and 1 otherwise. Use it from monitoring or a timer;
`/healthz` itself needs no authentication and returns nothing else.

Configuration check: after editing `config.toml` or the `BRIDGE_COORDINATOR_*`
variables, run `bridge-coordinator check-config --data-dir /var/lib/bridge-coordinator`
(in the container: `docker compose run --rm coordinator check-config`). It lists every
problem at once, one line per problem with the key, the value and the fix, for example

```text
config error: max_connection = 3: unknown key; did you mean "max_connections"?; fix: rename it to max_connections, or remove it
config error: BRIDGE_COORDINATOR_LAN_ENABLED = "perhaps": not a boolean; fix: set it to true or false (1, 0, yes, no, on and off are also accepted)
```

and exits 1. For a valid configuration it prints `config ok: ...` and exits 0. It does
not bind a port or touch the database, so it is safe to run while the coordinator is
running. `serve` runs the same check before it binds, so a bad configuration also
stops the service with all errors in its log. Unknown keys are errors; the check
details are in `coordinator.md`.

## Network placement

`bind` in `config.toml` (or `BRIDGE_COORDINATOR_BIND`) selects the listen address:

- `127.0.0.1:8443` (default): only the machine itself. Use this behind a local reverse
  proxy or an SSH tunnel.
- A specific LAN address such as `192.0.2.20:8443`: only that interface.
- `0.0.0.0:8443` or `[::]:8443`: all interfaces.

A non-loopback bind is refused unless `exposure = "lan"` or `"internet"`
(`BRIDGE_COORDINATOR_EXPOSURE`; old `lan_enabled` configs and
`BRIDGE_COORDINATOR_LAN_ENABLED` are migrated/accepted). In the container image the published
port decides exposure, see `coordinator.md`. **LAN placement is not authentication.** Anyone
who can reach the port can attempt a login and can open connections up to the
connection limits in `coordinator.md`. Every request still needs the administrator session, an API
token or a worker token, but you should also restrict who can reach the port.
Use VPN access first. Direct Internet exposure is refused unless all coordinator-side
preconditions are configured: TLS 1.3, public certificate or trusted TLS terminator, a 90-day
token lifetime ceiling, strict rate/connection limits, a security webhook, an enrolled passkey
and no non-expiring API tokens. Complete first-run setup and passkey enrollment over loopback or
LAN before changing to `exposure = "internet"`. See `coordinator.md` for each setting.

### Remote access

Use a VPN such as WireGuard or Tailscale first. If a reverse proxy terminates TLS, keep the
coordinator bound to loopback and configure `trusted_proxies` with only the proxy's exact IP or
CIDR; the proxy must discard incoming `Forwarded` and `X-Forwarded-For` values before setting its
own. The coordinator shares connection caps across listeners and trusts forwarding headers only
from those configured peers. Split listeners can keep the worker channel or health endpoint off
the browser-facing address by setting `[listener_groups]` in `config.toml`. Direct Internet
exposure is not supported until the `exposure = "internet"` preconditions in the security
requirements are implemented.

Firewall examples (documentation only; the installer does not change firewall
settings). Replace `192.0.2.0/24` with your LAN subnet.

```sh
# ufw
sudo ufw allow from 192.0.2.0/24 to any port 8443 proto tcp
sudo ufw deny 8443/tcp
```

```nft
# /etc/nftables.conf fragment: inet table "filter", chain "input" with policy drop
table inet filter {
  chain input {
    type filter hook input priority 0; policy drop;
    ct state established,related accept
    iif lo accept
    ip saddr 192.0.2.0/24 tcp dport 8443 accept
    # ip6 saddr fd00:1234::/64 tcp dport 8443 accept
  }
}
```

With ufw, rules are evaluated in order, so keep the `allow` before the `deny`.

## Trusting the certificate

`init` creates a private CA. Browsers must trust that CA once. Import `ca.pem` as a
certification authority; never click through a "proceed anyway" warning, because that
trains you to accept a certificate from anyone on the network.

First verify the file. `bridge-coordinator info` prints the CA SHA-256 fingerprint.
On the device, compare it with the fingerprint of the file you copied:

```sh
openssl x509 -in ca.pem -noout -fingerprint -sha256
```

On Windows, after import, open the certificate and compare the "SHA-256" value on its
Details tab with the fingerprint printed by `info`. Copy `ca.pem` using a path you trust (`scp` from the
machine, a USB stick), not from the web page it protects.

Chrome and Chromium-based browsers:

- Linux: Settings > Privacy and security > Security > Manage certificates >
  Authorities > Import, choose `ca.pem`, tick "Trust this certificate for identifying
  websites". (Chrome uses the NSS store of the user; alternatively
  `certutil -d sql:$HOME/.pki/nssdb -A -t "C,," -n bridge-ca -i ca.pem`.)
- Windows: Settings > Privacy and security > Security > Manage certificates opens the
  system store. Import into "Trusted Root Certification Authorities" (rename `ca.pem`
  to `ca.crt` first so the wizard accepts it).
- macOS: open `ca.pem` in Keychain Access (login keychain), double-click the
  certificate, expand Trust and set "Secure Sockets Layer (SSL)" to "Always Trust".

Firefox (all systems; Firefox keeps its own store): Settings > Privacy & Security >
Certificates > View Certificates > Authorities > Import, choose `ca.pem`, tick
"Trust this CA to identify websites".

Android: copy `ca.pem` (or `ca.crt`) to the phone, then Settings > Security >
Encryption & credentials > Install a certificate > CA certificate, and confirm the
warning. The exact menu names vary by vendor (search settings for "CA certificate").
The CA is name-constrained and valid for 5 years. Browsers and workers accept it only
for the names listed in `coordinator.md` (Process and files, CA constraints). Check
the extension with
`openssl x509 -in ca.pem -noout -text | grep -A8 'Name Constraints'`.
A coordinator created before name constraints existed has an unconstrained CA; `info`
says so, and `cert new-ca` replaces it.

Chrome on Android uses the user store. Some apps ignore user CAs; the web interface
in Chrome works.

The address in the browser must be one of the certificate's names. If it is not, the
browser reports a name mismatch; fix it with `cert renew` (Recovery), not by
bypassing the warning. If the new name is outside the CA's name constraints, `cert
renew` refuses and names it; run `cert new-ca` with the full list of names, then import
the new `ca.pem` in every browser and re-enrol every worker. Workers trust the same
`ca.pem` through their enrolment.

## Backup and restore

Automatic backups. The running coordinator backs itself up every 24 hours (`backup_interval_hours`),
keeps the newest 7 (`backup_keep`) and stores them in `backups/` inside the data directory
(`backup_dir` changes the place; the directory is mode 0700 and the files 0600). The first one is taken a
minute after the first start. The backup uses the paced implementation described below, so it does not stop
serving. When the 15 minute budget or the free disk space does not allow a backup, it is skipped, the reason
is logged and shown by `bridge-coordinator diagnostics` and in `/api/v1/diagnostics`, and the older backups
stay. Set `backup_interval_hours = 0` in `config.toml` to turn it off (then schedule `backup` yourself).
The backups sit on the same disk as the database, so they do not survive a lost disk or card. Copying them
off the device is the operator's job (the coordinator never sends anything off the host), for example from
another machine, every night:
`rsync -a --include='coordinator-*.sqlite3' --exclude='*' bridge@coordinator:/var/lib/bridge-coordinator/backups/ /backup/coordinator/`
(`scripts/coordinator_offsite_backup.py`, below, adds verification, compression and encryption).
A backup that is running when the service stops is interrupted, its partial file is removed and the
attempt is recorded as `cancelled`; the next start schedules a new one.
`bridge-coordinator diagnostics` shows the age and size of the newest one and when the next is due.

To restore from an automatic backup: stop the service, run
`bridge-coordinator restore --data-dir DIR --input DIR/backups/coordinator-<UTC>.sqlite3`
(it checks the file, keeps the old database as `coordinator.sqlite3.before-restore-<UTC>` and prints the credentials that
are active afterwards), start the service. Workers replay the events the backup lacks.

`bridge-coordinator backup --data-dir DIR --output FILE` writes a compacted, consistent
copy of the database while the server runs. The file is mode 0600, an existing file is
never overwritten, and `integrity_check` must pass on the copy before the file appears
under its final name. It contains workers (token hashes), the administrator password
hash, sessions, API token hashes, the event index and the audit log.

How the backup avoids stopping the coordinator (DOG-024):

- The copy is made with `VACUUM INTO` from one read snapshot. Writers are not blocked by
  it and are not able to restart it, and only pages in use are copied: free pages left by
  deleted rows are skipped, so a database file of 700 MiB with 230 MiB of free pages
  produces a copy of about 450 MiB. (The earlier method used the SQLite backup API in
  steps from a second process. Every commit by the running coordinator restarted that
  copy from the first page, so on a coordinator that was receiving events the backup
  never finished and rewrote the file again and again, 8.7 GiB written in 60 seconds
  for a 174 MiB database in the measurement below.)
- The process lowers its own priority to nice 19 and the idle I/O class where Linux
  provides them (inside a container as well) and prints what took effect. Idle I/O is
  ignored by the `mq-deadline` and `none` schedulers, which SD and NVMe drivers use, so
  the copy is also paced: its write rate is capped (`--max-mb-s`, default 6, 0 removes
  the cap) and dirty data is flushed after every MiB. On ext4 a commit of the running
  coordinator waits for the dirty data of the same journal transaction, so this flush
  limit is what keeps that wait short. The copy is written without a journal and without
  per-page syncs, and is synced once at the end.
- It reports before it starts: database size, pages in use, free pages, the write rate
  measured in the output directory (4 MiB written and synced; `--assume-mb-s N` replaces
  the measurement), and the estimated duration. It prints progress, rate and time left
  every 5 seconds.
- It refuses to start when the estimate exceeds the budget (`--budget-minutes`, default
  15) unless `--force` is given. It also refuses when the output directory has too little
  free space. A failed or interrupted backup leaves no final file; the hidden
  `.NAME.partial-PID` file is removed on failure and is not a usable backup.
- `compact` (server stopped) rebuilds the live database the same way, keeping the old
  file as `coordinator.sqlite3.before-compact-<UTC>`. Use it once on a database that grew
  large before retention and incremental vacuum existed (the coordinator prints a hint at
  start when a quarter of the file is free space).

Measured, on x86-64 (`coordinator/tests/backup_serving.rs`, the data directory on ext4
NVMe, the coordinator and a worker that sends an event batch every 50 ms running
beside it, `/healthz` and `/api/v1/auth/state` polled four times a second):

| Case | Database file | Backup | Slowest `/healthz` | Slowest `/api/v1/auth/state` |
| --- | --- | --- | --- | --- |
| Before the change, default options | 174 MiB (100 MiB in use) | not finished after 60 s, 8,667 MiB written, killed | 177 ms | 175 ms |
| After, `--max-mb-s 40` | 174 MiB | 1.3 s, copy 50 MiB, 50 MiB written | 36 ms | 114 ms |
| After, default options (6 MiB/s cap) | 698 MiB (470 MiB in use) | 44 s, copy 445 MiB, `integrity_check` 0.4 s | 131 ms | 308 ms |
| Same database and traffic, no backup | 698 MiB | none | 113 ms | 118 ms |

The old method does not stall requests on NVMe; the Pi's stall is the same defect on
slow storage (see `DECISIONS.md`, D29). Pi Zero 2 W estimate: the default pace is
6 MiB/s, so a copy of 450 MiB takes about 75 s plus an `integrity_check` that reads the
copy back from the card, 30 to 60 s at 8 to 15 MiB/s, which is 2 to 3 minutes. This
assumes a card that sustains 8 MiB/s of synced writes and 15 MiB/s of reads; a slower
card makes the preflight estimate exceed the budget and the command refuses instead of
running for half an hour. The figures to confirm on the board are the size of
`coordinator.sqlite3` and the duration printed by `backup`.

Pre-upgrade backup. A full backup before every upgrade is not needed, because workers
keep the authoritative copy of their events and replay them after a restore (the
coordinator restores to an older state and the workers re-send what it lacks). What the
coordinator alone holds is the administrator, tokens, enrolled workers, the audit log and
the command journal (a command submitted after the snapshot and not yet delivered is
lost with a restore). So the pre-upgrade step is a recent snapshot plus an age check, not a new full copy:

```sh
# nightly, as the bridge user (cron or a systemd timer):
bridge-coordinator backup --data-dir DIR --output /backup/coordinator-$(date +%F).sqlite3
# in the upgrade procedure, before replacing the binary:
bridge-coordinator backup-check --backup-dir /backup --max-age-hours 24 \
  || bridge-coordinator backup --data-dir DIR --output /backup/pre-upgrade-$(date +%F-%H%M).sqlite3
```

`backup-check` finds the newest finished `*.sqlite3` file (partial files are hidden and
ignored), opens it, runs `quick_check` (`--full`: `integrity_check`), compares its schema
version with the binary and fails when it is older than the limit. The upgrade then loses
at most the age of the snapshot of coordinator-local changes, and no replicated events.
Choose `--max-age-hours` as the amount of that state you accept to lose.
Continuous WAL shipping (Litestream style) would reduce that to seconds; it is not
implemented, and the design is in `DECISIONS.md` D29.

Off-device copy. `scripts/coordinator_offsite_backup.py` runs the backup on the device
over ssh, fetches the finished file with resume, checks its SHA-256 and runs
`PRAGMA integrity_check` on the fetched copy here (not on the device), compresses it with
zstd (gzip with a warning if zstd is missing) and optionally encrypts it with gpg. Every
stage keeps what it has: a transfer that breaks leaves `.coordinator-STAMP.sqlite3.fetch`,
a rejected file is kept as `*.rejected`, a failed compression keeps the verified copy, and
the exit status names the stage (2 device backup, 3 transfer, 4 verification, 5
compression or encryption). Rerun the printed command with `--resume STAMP` to continue.
Old archives are pruned only after a complete run. Example for the container install:

```sh
python3 scripts/coordinator_offsite_backup.py --host chris@pi --dest ~/pi-backups \
  --backup-command 'cd /opt/llm-bridge && docker compose exec -T coordinator bridge-coordinator backup --output /data/offsite-{stamp}.sqlite3' \
  --remote-file /var/lib/docker/volumes/llm-bridge_bridge-data/_data/offsite-{stamp}.sqlite3 \
  --remove-remote --gpg-passphrase-file ~/.config/pi-backup-key
```

The backup does not contain these files. Back them up separately, readable only by
you, and treat them as secrets (except `ca.pem` and `server.pem`):

| File in the data directory | Why |
|---|---|
| `ca.key` | Signs server certificates. Without it a new CA is needed and every browser and worker must trust it again. |
| `ca.pem` | The CA certificate that clients trust. |
| `server.key`, `server.pem` | The current server identity (can be reissued from `ca.key`). |
| `config.toml` | Bind address, limits, allowed origins. |

For example, as the `bridge` user:

```sh
umask 077
bridge-coordinator backup --data-dir /var/lib/bridge-coordinator --output /backup/coordinator-$(date +%F).sqlite3
tar -C /var/lib/bridge-coordinator -cf /backup/coordinator-keys-$(date +%F).tar ca.key ca.pem server.key server.pem config.toml
```

Encrypt the archive if the backup medium is shared.

Restore: stop the service, then run
`bridge-coordinator restore --data-dir DIR --input FILE` as the `bridge` user and start
the service. `restore` refuses to run while a server holds `DIR/coordinator.lock`,
checks integrity and schema version of the input (a file from a newer coordinator is
refused), and keeps the replaced database as
`coordinator.sqlite3.before-restore-<UTC time>`. Browser sessions are deleted by the
restore. Workers and API tokens that were revoked after the backup was taken are
active again: `restore` prints every worker and API token now active, each with the
command that revokes it (`bridge-coordinator worker revoke NAME`,
`bridge-coordinator token revoke NAME`). Go through that list. If the administrator
password changed after the backup, the old one is back: run `admin reset-password`.
Schema version 2 added the expiry of API tokens; tokens created before it never expire,
so revoke and recreate them with `token create` to get the 90-day default.

## Locked out or forgot the password

Lost every passkey device: sign in with the password (with the authenticator, if set up) and
remove the old passkeys on the Account page, or run on the host
`bridge-coordinator admin reset-passkeys` (in a container:
`docker compose exec coordinator bridge-coordinator admin reset-passkeys`). Under
`exposure = "internet"` the server does not start without a passkey: set `exposure = "lan"`,
restart, sign in, register a passkey, restore `exposure = "internet"` and restart.

Lost the authenticator app: sign in with a recovery code, or reset the password as below,
which also turns the authenticator off. Under `exposure = "internet"` a password without an
authenticator does not sign in, so after a reset set `exposure = "lan"`, restart, sign in,
set the authenticator up again on the Account page, restore `exposure = "internet"` and
restart. A passkey signs in without the authenticator in every mode.

The web password can be reset from a shell on the machine that runs the coordinator,
for example in an SSH session. No web sign-in is needed, and a person who has no shell
on the host cannot do it. One command name works for every install method:

```sh
llm-bridge-coordinator reset-password [--temporary] [--keep-api-tokens] [--username NAME]
```

| Install method | What the command runs | How it is installed |
| --- | --- | --- |
| Container (`container/compose.yaml`, including the Raspberry Pi profile) | `docker compose exec coordinator bridge-coordinator admin reset-password` in the compose folder. The wrapper finds that folder itself (the path recorded by `install-cli.sh`, else the folder of the script). It calls docker directly when your user can reach it, otherwise through `sudo` and says so. | `sudo ./install-cli.sh` in the compose folder, once. It copies the wrapper to `/usr/local/bin` and records the compose folder in `/etc/llm-bridge-coordinator/compose-dir`, so it works even when the compose folder (for example `/opt/llm-bridge`) is not readable by your user. |
| Native systemd install | `sudo bridge-coordinator admin reset-password` (no `sudo` when you are root or the service user `bridge`). The data directory defaults to `/var/lib/bridge-coordinator`, the service's. | `deploy/install.sh` installs the wrapper next to the binary. On an older install: `sudo install -m 0755 container/llm-bridge-coordinator /usr/local/bin/`. |

What the command does:

- On a terminal it asks for the new password twice without echoing it. The password must
  satisfy the rules of the web interface: at least 15 and at most 256 bytes (an earlier, shorter password still signs in). If the two
  entries differ or the password breaks a rule, nothing is changed and the command exits
  with status 1.
- With standard input redirected it reads one line instead, for scripts:
  `printf '%s\n' "$NEW" | llm-bridge-coordinator reset-password`.
- `--temporary` does not ask. It generates a one-time password, prints it once and does
  not store it. The next web sign-in with it only reaches the password change: every other
  request of that session is answered with `403` and the error code
  `password-change-required` until the password is changed (sign-out stays available).
  Use it when the new password is passed on to someone else or typed over a channel you do
  not trust. A temporary password does not affect API tokens that you keep with
  `--keep-api-tokens`; they are separate credentials.
- The authenticator app is turned off and its recovery codes are deleted.
- Passkeys stay. The command prints the names of those that still sign in and the command
  that removes them (`bridge-coordinator admin reset-passkeys`).
- All web sessions are deleted. All API tokens are revoked and their number is printed,
  unless `--keep-api-tokens` is given.
- An audit entry `password.reset` (actor `cli`, remote `local`) records the reset, the
  number of revoked tokens and whether the password is temporary. The password is not logged.
- After the reset, the next web sign-in is told "Your password was reset by an
  administrator on the host." The notice stays until the password is changed in the web
  interface or seven days have passed.
- There is exactly one administrator account. `--username NAME` is accepted for clarity
  and must be that account's name (the command refuses any other name); without it the
  account is selected automatically.

### Container install: SSH session

Your user is not in the docker group and the compose folder is private (the case on the
Raspberry Pi profile):

```text
$ ssh operator@<Pi LAN address>
operator@pi:~$ llm-bridge-coordinator reset-password
llm-bridge-coordinator: docker is not reachable for operator (not in the docker group); using sudo. You may be asked for your password.
[sudo] password for operator:
New password:
Repeat new password:
password changed; all sessions deleted; 2 API token(s) revoked
```

With a one-time password:

```text
operator@pi:~$ llm-bridge-coordinator reset-password --temporary
llm-bridge-coordinator: docker is not reachable for operator (not in the docker group); using sudo. You may be asked for your password.
[sudo] password for operator:
password reset; all sessions deleted; 2 API token(s) revoked
temporary password (shown once): kQ7m-Xe2p-Wn4r-Zb8t
It must be changed at the next sign-in; until then the web interface only accepts the password change.
```

A user in the docker group sees the same output without the `sudo` line and password
prompt. Without the wrapper, run in the compose folder as a user that can use docker (add
`sudo` if not):
`docker compose exec coordinator bridge-coordinator admin reset-password`. Add `-T` when
standard input is a pipe: `printf '%s\n' "$NEW" | docker compose exec -T coordinator
bridge-coordinator admin reset-password`.

### Native install: SSH session

```text
$ ssh operator@<host name or address>
operator@host:~$ llm-bridge-coordinator reset-password
llm-bridge-coordinator: changing the coordinator's data needs root; using sudo. You may be asked for your password.
[sudo] password for operator:
New password:
Repeat new password:
password changed; all sessions deleted; 0 API token(s) revoked
```

This is the same as `sudo bridge-coordinator admin reset-password`. The command opens the
database as root, so it gives `coordinator.sqlite3` and its `-wal` and `-shm` files back to
the owner of the data directory (the service user `bridge`) before it exits; the running
service keeps working and needs no restart. If the service uses another data directory
than `/var/lib/bridge-coordinator`, add `--data-dir DIR`, because `sudo` does not pass the
service's `BRIDGE_COORDINATOR_DATA_DIR`. If you run the binary as the service user instead
(`sudo -u bridge bridge-coordinator admin reset-password`), nothing needs to change
ownership.

### After the reset

Open the web interface and sign in with the new password (the temporary one, after
`--temporary`). The browser shows that the host reset the password, as a message above
the page that can be dismissed and is not shown again in that browser session. After
`--temporary` the web interface shows only a "Choose a new password" form (with a Sign out
button): every other page is blocked, and a request that is answered with the
`password-change-required` error opens the same form. The new password has to satisfy the
same rules. Signing in again with the temporary password is then refused.

The sign-in page itself tells a person who has forgotten the password to run
`llm-bridge-coordinator reset-password` in an SSH session on the coordinator host, and
links to this section.

If sign-in still fails, check that you are using the right coordinator (`bridge-coordinator
info` or `docker compose exec coordinator bridge-coordinator info` prints its URL) and
that the login rate limit has not been hit: it allows a limited number of failed
attempts per address and per window (`coordinator.md`, Limits and timeouts). The
command's audit entry and every failed sign-in are visible in the audit log
(`operations.md`).

## Recovery

All recovery commands run on the machine, as the service user, with the same data
directory (`--data-dir` or `BRIDGE_COORDINATOR_DATA_DIR`).

- Lost administrator password: see "Locked out or forgot the password" above
  (`llm-bridge-coordinator reset-password` from an SSH session). The underlying command
  is `bridge-coordinator admin reset-password`.
- Expired certificate, or the machine's address or name changed: run
  `bridge-coordinator cert renew --hostname NAME --ip ADDR` (or without options to
  rediscover this machine's names) and restart the service. The CA is unchanged, so
  browsers keep their trust, but only while every name is within the CA's name
  constraints. A new name outside them (for example a new public address) needs
  `bridge-coordinator cert new-ca --hostname NAME --ip ADDR` instead: it creates a new
  constrained CA and server certificate, keeps the old CA as `ca.pem.old-<UTC>` (and the
  old key as `ca.key.old-<UTC>`; delete it once nothing needs the old CA), and prints the
  new fingerprint. Import the new `ca.pem` in every browser and re-enrol every worker. `bridge-coordinator info` flags a URL that the current
  certificate does not cover. To use a certificate from your own CA instead, run
  `bridge-coordinator cert install --cert FILE --key FILE`; the pair is checked
  before it replaces the current one.
- Lost setup token before the administrator exists: `bridge-coordinator setup-token`
  writes a new token file (0600) and prints its path. It refuses once an administrator
  exists; use `admin reset-password` then.
- Lost `ca.key`: run `bridge-coordinator cert new-ca` (with `--hostname`/`--ip` for the
  names to serve), then import the new CA in every browser and re-enrol every worker.
  The database is unaffected.
- Database damaged: restore the latest backup (previous section).

## Upgrades and compatibility

- Protocol and capabilities: version negotiation and capability advertisement are
  specified in `protocol.md`. Workers on different software versions can be connected
  at the same time; an operation a worker lacks is unavailable for that worker only.
- Database: the coordinator database carries `PRAGMA user_version`. Starting a newer
  coordinator migrates the database forward when it opens it. Migrations are
  forward-only: an older binary refuses a database with a newer version and does not
  modify it. To roll back, stop the service, install the old binary and restore the
  backup taken before the upgrade.
- Configuration: a development build from before 1.5.0 may have `lan_enabled` in `config.toml`. The first
  command of 1.5.0 that reads the file replaces that key with `exposure`, and the older build then refuses to
  start. Copy `config.toml` before the upgrade, and restore that copy together with the database to roll back.
- Order: take a backup (database and key files; `backup-check` accepts a snapshot younger
  than the limit you choose, see Backup and restore), upgrade the coordinator first, check
  `health` and the diagnostics page, then upgrade workers one at a time. A worker that
  reconnects after the coordinator upgrade replays its event cursor, so no events are
  lost while workers still run the old version.
- Replacing the binary: `deploy/install.sh --binary NEW` again, or copy the file to
  `/usr/local/bin/bridge-coordinator` and `systemctl restart bridge-coordinator`.

## Low-write host

This section applies to any host whose storage wears with writes: SD and microSD
cards, eMMC and USB sticks. Nothing in it is specific to one board.

What writes to storage while the coordinator runs:

- **The coordinator database.** Every commit is flushed (`synchronous=FULL`), which is
  what keeps acknowledged commands and replicated events across a power loss. Leave it
  that way and keep the data directory on persistent storage, not on a RAM disk. The
  measured volumes are in `benchmarks.md` (Storage writes): about 545 bytes per
  replicated event, about 68 KiB per command and about 104 KiB per idle hour per
  connected worker. An idle coordinator writes nothing per worker heartbeat. A connected worker's `last_seen` is stored at most every ten
  minutes, and an open browser session or API token is touched at most every five
  minutes.
- **Docker's container log.** `compose.yaml` uses the `json-file` driver with up to
  three 1 MB files.
- **Docker's health checks.** Docker records every health-check result in its state
  directory. The default interval of 30 seconds is 2880 writes a day.
- **The system journal**, if it is stored on disk.

For a container deployment, add the override file `container/compose.low-write.yaml`.
It sends the container log to journald instead of `json-file` and checks health every
five minutes. Docker still checks every 5 seconds during the 20-second start period, so
a fresh start is reported healthy as quickly as before.

```sh
cd container
docker compose -f compose.yaml -f compose.low-write.yaml up -d
```

Two variables in `.env` adjust it:

| Variable | Default with the override | Default without it | Meaning |
|---|---|---|---|
| `BRIDGE_LOG_DRIVER` | `journald` | `json-file` (fixed) | Docker log driver. Use a driver without size options: `journald`, `syslog` or `none`. |
| `BRIDGE_HEALTHCHECK_INTERVAL` | `5m` | `30s` | Interval between health checks. `compose.yaml` reads it too, so it can be set without the override. |

Keep the journal in memory so that the journald driver, and the native service's log,
do not reach storage. In `/etc/systemd/journald.conf` set:

```ini
[Journal]
Storage=volatile
RuntimeMaxUse=16M
```

Then run `sudo systemctl restart systemd-journald`. Some distributions already keep
logs in RAM; check `journalctl --header | grep 'File path'`, which shows a path under
`/run` for a volatile journal. A volatile journal loses the coordinator's log at
reboot. The audit trail is not affected: it is stored in the coordinator database.

A native install has no Docker log or health check, and its log goes to the journal,
so the journal setting above is the only change it needs.

To see what the coordinator itself writes, read its `write_bytes` counter twice, an
hour apart, while the system is in normal use:

```sh
pid=$(systemctl show -p MainPID --value bridge-coordinator)   # native install
pid=$(docker inspect -f '{{.State.Pid}}' $(docker compose ps -q coordinator))  # container, run in container/
sudo grep write_bytes /proc/$pid/io
```

## Raspberry Pi Zero 2 W target profile

This is the only device-specific section in the distributed documentation. The rest
of the documentation, the coordinator and the installer are hardware-neutral.

Target: Raspberry Pi Zero 2 W (512 MB nominal RAM, ARM64) running DietPi (Debian 13).

**Status: physically measured on 2026-11-06.** The tested board was a Raspberry Pi
Zero 2 W Rev 1.0, DietPi v10.8.2 / Debian 13.7, kernel `6.18.60+rpt-rpi-v8`, with
four Cortex-A53 cores and 462 MiB RAM visible to Linux. The 119.2 GiB microSD had a
117 GiB root filesystem, with 111 GiB free at measurement time. Detailed benchmark
method and results are in `benchmarks.md`, “Raspberry Pi Zero 2 W (physical)”.

Physical coordinator results (release ARM64 benchmark harness, run on the device;
benchmark files and data were in `/tmp`, not compiled on the Pi): startup to
`/healthz` 339 ms, idle RSS 3.3 MiB, peak RSS 22.3 MiB, 5933 events/s,
2.15/2.25 ms `GET /api/v1/missions` p50/p95, 3.11/3.67 ms command p50/p95,
16.4/42.1 ms reconnect p50/p95, and 558 bytes per event. The production container
reported 19.02 MiB of its 96 MiB limit in one post-login `docker stats` sample and
20 572 KiB from `/api/v1/diagnostics`. No cgroup peak from the benchmark harness is
claimed: its temporary-container attempt did not become healthy within 30 seconds.

Physical idle host baseline before the container started: 325 MiB available of
462 MiB, load averages 0.08 / 0.07 / 0.05, one CPU sample 91.2% idle and 1.8% I/O
wait; `dockerd` RSS 85 MiB and `containerd` RSS 44 MiB. Docker uses the card-backed
`/mnt/dietpi_userdata/docker-data` root with `overlayfs`, volatile `journald` logs,
live restore and a 96 MiB coordinator limit. The Pi compose low-write file sets
`journald` logging and a 60-second health interval. Zram is the only swap; the
coordinator's `memswap_limit` equals `mem_limit`.

Recommended settings:

- Keep `BRIDGE_MEMORY_LIMIT=96m`, one CPU, and `memswap_limit` equal to `mem_limit`.
  The measured benchmark peak is 23.3% of the limit; the live deployment sample was
  19.02 MiB. Reconsider the limit only if future workloads approach 80% of 96 MiB.
- Keep loopback publishing unless LAN access is needed. When LAN access is enabled,
  limit the firewall rule to the local subnet and trust the coordinator CA in clients.
- The database uses `synchronous=FULL`; do not disable it or put authoritative state
  on tmpfs. The physical benchmark database grew by 558 bytes per event. The
  physical 24-hour card-write sample (`PI-WEAR-009`) recorded 27.29 GB of host writes
  without per-process attribution; card writes are not inferred from benchmark data.
- Follow Low-write host above: use the low-write compose file, volatile journal,
  noatime and zram; keep at least 25% of the card free.
- The Pi has no battery-backed clock. Keep time synchronization enabled and verify it
  after boot. Build the ARM64 image on another machine with `container/build.sh --oci`
  and load it on the Pi; do not compile on the device.

### Verify a published image

Release tags publish a multi-architecture image, sign its digest with the GitHub
Actions identity, attach build provenance, attest a CycloneDX SBOM to the digest and
attach the SBOM to the GitHub release. The SBOM describes the amd64 image. Replace
`OWNER`, `REPO`, `VERSION`, and `sha256:DIGEST` with the release values:

```sh
IMAGE=ghcr.io/OWNER/REPO/coordinator
cosign verify "$IMAGE@sha256:DIGEST" \
  --certificate-identity-regexp="https://github.com/OWNER/REPO/.github/workflows/container-release.yml@refs/tags/.*" \
  --certificate-oidc-issuer=https://token.actions.githubusercontent.com
gh attestation verify "oci://$IMAGE:VERSION" --repo OWNER/REPO
cosign verify-attestation "$IMAGE@sha256:DIGEST" --type cyclonedx \
  --certificate-identity-regexp="https://github.com/OWNER/REPO/.github/workflows/container-release.yml@refs/tags/.*" \
  --certificate-oidc-issuer=https://token.actions.githubusercontent.com > /dev/null
gh release download VERSION --repo OWNER/REPO -p container.cdx.json
```

The first command checks the signature for the exact digest and the expected release
workflow identity. The second verifies GitHub's provenance attestation. The third
verifies the SBOM attestation, and the last downloads the SBOM from the release.

Verification commands for the deployed container:

```sh
docker compose exec coordinator bridge-coordinator health
docker compose exec coordinator bridge-coordinator info
docker stats --no-stream
free -m
```

The authenticated diagnostics endpoint (`GET /api/v1/diagnostics`) reports process
RSS. Measure after login as well as at idle, because Argon2id allocates memory during
password verification. If the container approaches 80% of its limit under the real
workload, increase `BRIDGE_MEMORY_LIMIT` and record a new physical measurement.
