# Distributed use

Back to the [README](../../README.md).

Standalone Bridge needs none of this and opens no network connection. Distributed
use lets you list and control missions on other machines from a terminal or a
browser. It has three roles:

- **Coordinator**: a separate service (`bridge-coordinator`, container or systemd
  unit) that holds the worker index, relays commands and serves the web interface.
  It runs no providers.
- **Worker**: a machine with the provider CLIs. `llm-bridge worker run` connects
  outbound to the coordinator, so the worker opens no listening port.
- **Client**: the web interface, or `llm-bridge --target WORKER COMMAND` on any
  machine after `llm-bridge remote login`.

Quick start (details in [install](./install.md)). The image is
built from this repository, which needs Docker with buildx and Compose, Node.js,
Rust through `rustup` with the targets `x86_64-unknown-linux-musl` and
`aarch64-unknown-linux-musl`, `cargo-zigbuild` and Zig. Run this on the Linux
machine that also runs the worker:

```bash
git clone https://github.com/chrisgleissner/llm-tools.git && cd llm-tools
container/build.sh --load                                                        # builds llm-bridge-coordinator:latest
docker compose -f container/compose.yaml run --rm coordinator init
docker compose -f container/compose.yaml up -d                                   # listens on 127.0.0.1:8443 only
docker compose -f container/compose.yaml cp coordinator:/data/ca.pem .           # certificate authority: import into the browser
docker compose -f container/compose.yaml cp coordinator:/data/setup-token .
```

Open <https://localhost:8443>, [trust `ca.pem`](./install.md#trusting-the-certificate)
and create the administrator with the contents of `setup-token`. Then enrol a
worker:

```bash
docker compose -f container/compose.yaml exec coordinator bridge-coordinator worker add build-1   # prints the worker token once; save it as token.txt
llm-bridge worker enroll --name build-1 --coordinator wss://localhost:8443 --token-file token.txt --ca-file ca.pem
llm-bridge worker install-service
```

In your project folder run `llm-bridge`, press `N`, type the task and choose
Start. The mission appears on the web interface's Missions page.

To control the worker from a terminal on another machine:

```bash
docker compose -f container/compose.yaml exec coordinator bridge-coordinator token create laptop --scope read --scope operate --scope terminal:view   # prints token once; save as api-token.txt
llm-bridge remote login --coordinator https://localhost:8443 --token-file api-token.txt --ca-file ca.pem
llm-bridge --target build-1 mission list
```

`--name` is optional; without it, enrolment uses the machine's short host name.
The coordinator's Workers page and `llm-bridge worker list` show the host name
and the current connection address.

When an idle native Codex or Claude Code session asks a structured question,
Bridge shows its question and choices in `needs_you` and the web console. Open
the mission terminal and take control to answer in the provider's own interface.

A worker is read-only for remote clients by default. `--allow-terminal-view` at
enrolment also shares mission terminals for viewing, and `--allow-control` allows
changes and terminal input. `--target local` (the default) runs on this host; an
unknown or offline target fails and never falls back to local execution.
The same command line is shown by `llm-bridge help distributed`.

Forgot the web password? In an SSH session on the coordinator host run
`llm-bridge-coordinator reset-password` (container and native installs; add
`--temporary` to force a change at the next sign-in). See
[Locked out or forgot the password](./install.md#locked-out-or-forgot-the-password).

Remote mission creation, machine power operations and restore each require the
separate `--allow-create`, `--allow-power` and `--allow-restore` enrolment flags.
Creation and restore also require repeatable `--allow-root DIR` entries. Each
root must be an existing directory; enrolment stores its resolved real path,
and the worker checks requested paths after resolving symlinks. All four opt-ins
default off, and the worker enforces them even for coordinator administrators.

See [platforms](../reference.md#platforms) for what each operating system supports.

## Documentation

Documentation: [install](./install.md) (container and native
install, certificate trust, backup, recovery, Raspberry Pi Zero 2 W target profile),
[operations](./operations.md) (worker service, audit log, backup,
troubleshooting), [coordinator](./coordinator.md) (configuration,
HTTP API, limits), [API examples and reference](./api.md),
[protocol](./protocol.md),
[threat model](./threat-model.md),
[safe defaults](./safe-defaults.md),
[uninstall and moving to another host](../llm-bridge/uninstall.md),
[benchmarks](./benchmarks.md) and
[soak and fault-injection tests](./soak-and-chaos.md) (`scripts/bridge_soak.py`, `scripts/bridge_chaos.py`).
