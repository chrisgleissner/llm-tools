# llm-tools

<img src="./docs/img/logo.png" alt="LLM Tools" width="160"/>

[![Build](https://github.com/chrisgleissner/llm-tools/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/chrisgleissner/llm-tools/actions/workflows/test.yml)
[![codecov](https://codecov.io/gh/chrisgleissner/llm-tools/graph/badge.svg)](https://codecov.io/gh/chrisgleissner/llm-tools)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://www.apache.org/licenses/LICENSE-2.0)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-blue)](https://github.com/chrisgleissner/llm-tools/releases)

**Never lose an agent session to a rate limit again.**

<img src="./docs/img/llm-bridge-demo.gif" alt="LLM Bridge hand-off: Claude hits its 5-hour limit, Bridge hands the task to Codex, and Codex finishes it for you to approve"/>

You know the feeling:

- Codex hits its 5-hour wall at 3 pm, mid-refactor.
- Your weekly cap vanishes on Wednesday.
- The agent you left running at midnight stopped at 12:40.

`llm-tools` watches your limits, moves work to whichever provider still has capacity, and keeps long runs alive overnight and over SSH.

Project site: <https://chrisgleissner.github.io/llm-tools/>

## The toolbox

| Tool | What it does for you |
| --- | --- |
| [`llm-bridge`](#llm-bridge) | Supervises a task queue on Claude Code, Codex and Copilot, and also on Kilo and OpenCode. |
| [`llm-usage`](#llm-usage) | Shows what is left, and whether it will last. |
| [`llm-scheduler`](#llm-scheduler) | Starts a prompt the moment a provider has capacity. |
| [`ralph-robin`](#ralph-robin) | Hands work to the next provider when one runs dry. |
| [`llm-sleep-soak`](#ralph-robin) | Proves your machine wakes reliably. |

## Install

On a fresh Ubuntu 24.04 or Debian:

```bash
sudo apt update
sudo apt install -y pipx git tmux
pipx install git+https://github.com/chrisgleissner/llm-tools.git
pipx ensurepath
```

Open a new shell, so that `~/.local/bin` is on your `PATH`, then check the setup:

```bash
llm-bridge doctor
```

You need Python 3.11 or newer on Linux or macOS. The Bridge console and missions need Linux, `tmux` and at least one provider CLI that is installed and signed in (Claude Code, Codex, Copilot, Kilo or OpenCode). Windows runs only the coordinator, web interface and remote client (see [platforms](./docs/reference.md#platforms)). Other ways to install are in [install paths](./docs/reference.md#install-paths).

`doctor` reads local files only and starts no provider. With Claude Code and Codex signed in it prints:

```text
State directory  /home/demo/.local/state/llm-tools/llm-bridge
Database         /home/demo/.local/state/llm-tools/llm-bridge/bridge.sqlite3 · integrity ok
tmux             available
Providers        codex: installed, logged in
                 claude: installed, logged in
                 copilot: not on PATH · install its CLI to use it
                 kilo: not on PATH · install its CLI to use it
                 opencode: not on PATH · install its CLI to use it
                 minimax: not on PATH · install its CLI to use it
Next             Ready. In your project folder run llm-bridge, press N, type the task, then choose Start.
```

If something is missing, the `Next` line says what to fix. To report a problem, run `llm-bridge doctor --bundle` and read the archive before you attach it to a public issue: [diagnostic bundle](./docs/llm-bridge/operations.md#diagnostic-bundle-for-bug-reports).

To uninstall, run `pipx uninstall llm-tools`. Missions, logs and caches stay in `~/.local/state/llm-tools` and `~/.cache/llm-tools`; the [uninstall guide](./docs/llm-bridge/uninstall.md) removes those and any services.

## Your first Bridge mission

A mission is a saved objective with a list of tasks. Run this in a folder you are happy for an agent to edit, for example a new empty git repository.

1. Run `llm-bridge` and press `N`. The home screen starts no provider.
2. Type the task, for example `Create a file named hello.txt containing the word hello, then stop.`
3. The form selects the first provider that is installed and signed in, shown as `[1] claude`. Press `F5`, or `Tab` to **Start and open provider** and press `Enter`. This is the step that uses paid capacity. A provider whose usage cannot be read also starts at once.
4. The provider opens in a Bridge station: a private `tmux` session that holds the provider's own terminal and the Bridge controls. Claude Code may first ask whether you trust the folder. Choose **Yes, I trust this folder**. The first option is **No, exit**; if you pick it, Bridge holds the task until you run `/start` again.
5. When the provider says it is done, exit it with `/exit`. Bridge then shows:

   ```text
   Provider exited (status 0) · Task 1 ready for review · Ctrl-] B then /approve
   ```

6. Press `Ctrl-]`, then `B`. Type `/approve`, press `Enter`, then press `y` to confirm. The controls show `✓ COMPLETED`.
7. Press `Ctrl-]`, then `d`. You are back in your shell, and `hello.txt` is in your folder.

A task never completes on the provider's exit alone. It waits in `REVIEW` until you approve it, or until a verifier you configured passes. The [user guide](./docs/llm-bridge/guide.md) covers the form and the model setting.

The same flow from a script:

```bash
llm-bridge mission create --file task.md --name demo --mode native
llm-bridge start                       # the mission is inferred from the folder
llm-bridge finish                      # when the provider is done: asks it to exit (or type /exit in its session)
llm-bridge status                      # "Needs you" now shows the approve command
llm-bridge task output --task 1        # what the provider did (--verifier: what the verifier printed)
llm-bridge task diff --task 1          # the files it changed
llm-bridge task approve --task 1
```

Commands accept a mission's unique name; `llm-bridge wait` without one uses the current folder. Exit codes and `--json` errors are listed under [command-line conventions](./docs/llm-bridge/operations.md#command-line-conventions).

## The 60-second tour

```bash
llm-usage
```

`llm-usage` queries every installed provider at the same time, and in a terminal names the ones that are not installed in one line. On an empty cache the table appears after about 3 seconds, with any provider still being read shown as `reading…`, and it redraws in place when they finish. With the sampler service running it is instant. A spinner on stderr shows progress. Example, trimmed:

```text
Provider   Ready   Scope    Remaining        Guidance              Resets in
Codex      yes     5h       90% █████████░   ✓ lasts until reset   4h 34m
                   weekly   34% ███░░░░░░░   ↓ conserve            5d 2h
Claude     no      5h        0% ░░░░░░░░░░   × empty               36m
                   weekly   91% █████████░   ↑ headroom            5d
```

Claude is empty for 36 minutes. Queue the prompt with [`llm-scheduler`](#llm-scheduler), follow the capacity with [`ralph-robin`](#ralph-robin), or supervise a mission with `llm-bridge`.

## LLM Bridge

Your agents work. Bridge keeps the plan, the evidence and the controls. Close the laptop. The mission waits.

Bridge owns the saved mission and decides which provider runs next. The provider CLI does the work, including any agents it starts itself.

<p>
<img src="./docs/img/llm-bridge-dark.png" width="49%" alt="Overview of a demo mission in a dark terminal: task 1 awaits review"/>
<img src="./docs/img/llm-bridge-light.png" width="49%" alt="Tasks view of a demo mission in a light terminal, with the selected task previewed below the list"/>
</p>

- **Missions outlive your session.** Tasks, evidence and history live in a local database.
- **Providers keep their own interface.** In native mode the real CLI runs in the station.
- **You approve, not the exit code.** Finished work waits in `REVIEW` until you approve it, or a verifier you configured passes. A failed verifier shows as `verifier failed (exit 1)`; you can still approve.
- **Limits hand over.** When a provider reports its usage limit, Bridge reads the usage again and continues with the next ready provider. A provider is blocked until its reset only if the usage confirms the limit. A crash is retried after 60, 180 and 600 seconds, and `status` shows the next try.
- **Several agents at once.** `llm-bridge group create --issue 12,13,14 --verifier "python -m pytest -q"`, then `llm-bridge group start ID`: each issue gets its own agent, git worktree and branch, and at most three run at the same time. `llm-bridge group merge ID` combines the results on a new branch, runs the verifier after each merge, and prints the `git merge` command for you to run. See [groups of missions](./docs/llm-bridge/groups.md).
- **Worktree isolation:** `--isolate worktree` runs a mission in its own git worktree and branch. Bridge leaves the work there uncommitted, and `status` prints the command that commits and merges it. With a verifier and `--commit per-task`, Bridge commits each task after the verifier passes.
- **Capacity stays visible:** `claude · 5h 77% left, resets 4h 43m · weekly 56% left, resets 6d 5h`.
- **Capacity waits stay awake by default.** A mission can opt in to [sleeping until credits recover](./docs/llm-bridge/operations.md#suspend-until-credits-recover).
- **Reusable missions** from [TOML templates](./docs/llm-bridge/templates.md).
- **Scripts and agents** can use `llm-bridge wait` and `llm-bridge mcp`: [agent interface](./docs/llm-bridge/agent-api.md).
- **GitHub issues and pull requests:** a mission can take its objective from an issue and open a pull request. It never merges. See [GitHub](./docs/llm-bridge/github.md).
- **Notifications** are off until [configured](./docs/llm-bridge/operations.md#notifications). `llm-bridge mission delete` removes a finished mission.

In a station, `Ctrl-]` is the prefix: then `B` for the Bridge controls, `P` for the provider, `m` for the mission picker, `d` to detach (the mission keeps running) and `?` for help.

The controls have nine tabs on `F1` to `F9` (Overview, Tasks, Providers, Activity, Sessions, Health, Actions, Usage, Agents), `Ctrl-K` for actions and slash commands such as `/start` and `/approve`.

[User guide](./docs/llm-bridge/guide.md) · [Operations](./docs/llm-bridge/operations.md) · [Troubleshooting](./docs/llm-bridge/troubleshooting.md)

## Distributed use (optional)

Standalone Bridge needs none of this and opens no network connection. An optional coordinator lets you list and control missions on other machines from a browser or a terminal; the machines that run providers connect out to it. See [distributed use](./docs/distributed/overview.md).

## llm-usage

Know before you start: one row per limit, plus a forecast.

<img src="./docs/img/llm-usage.png" alt="llm-usage table showing remaining capacity per provider and scope"/>

- Reads Codex, Claude Code, Copilot, Kilo, MiniMax, OpenCode and Z.ai.
- Refreshes live.
- Offers JSON and a Claude Code statusline.

```bash
llm-usage --watch 60          # live dashboard
llm-usage --json              # scripts
llm-usage --service-install   # background sampler
```

[Go deeper →](./docs/llm-usage.md)

## llm-scheduler

Launch one prompt the moment a provider has capacity.

- Waits for the real reset time.
- Runs interactively or headless.
- Retries rate limits (60, 180, 600 seconds).
- Starts at a set time or after a wake.

```bash
llm-scheduler --provider codex --prompt-file task.md
llm-scheduler --provider codex --prompt-file task.md --at "23:05"
llm-scheduler --provider codex --prompt-file task.md --dry-run   # plan only
```

[Go deeper →](./docs/llm-scheduler.md)

## ralph-robin

Runs a prompt again and again (a [Ralph loop](https://venturebeat.com/technology/how-ralph-wiggum-went-from-the-simpsons-to-the-biggest-name-in-ai-right-now/)) and moves to the next provider when one runs dry.

- Rotates providers and burns quotas evenly. The default rotation is `claude,codex,opencode`.
- A rotation entry can be a route: one provider CLI pinned to one model.
- With every provider exhausted, suspends the machine and wakes it at the earliest reset. It never suspends without a wake alarm.
- Delays the next launch after repeated failures.

```bash
ralph-robin --prompt-file task.md
ralph-robin --providers claude,codex --prompt-file task.md
llm-sleep-soak --cycles 20 --period 2m --json   # real suspend/wake test
```

Run `llm-sleep-soak` once before an overnight job.

[Go deeper →](./docs/ralph-robin.md)

## Works the way you do

Keyboard first with mouse support, usable over SSH, light and dark themes (`llm-bridge theme`), monochrome with `NO_COLOR`, and plain ASCII symbols in `C` and `POSIX` locales.

## Privacy and safety

No telemetry and no network listener. Quota reads use your existing provider credentials. Bridge never marks work done without you, or a verifier you configured. Paid capacity is used only when you start work.

## More

- [Comparison with herdr, Agent Orchestrator and OpenIDEA](./docs/comparison.md)
- Docs: [user guide](./docs/llm-bridge/guide.md) · [llm-usage](./docs/llm-usage.md) · [llm-scheduler](./docs/llm-scheduler.md) · [ralph-robin](./docs/ralph-robin.md) · [configuration](./docs/configuration.md) · [reference](./docs/reference.md)
- Suspend and wake (`ralph-robin`, `llm-sleep-soak`, Bridge sleep) are supported on Linux with systemd only.
- [Changelog](./CHANGELOG.md) (semantic versioning) · [Contributing](./CONTRIBUTING.md) · [Decision records](./docs/adr/README.md) · [Security](./SECURITY.md) · [Code of conduct](./CODE_OF_CONDUCT.md)
- License: Apache 2.0.
