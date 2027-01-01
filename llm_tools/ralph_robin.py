from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import common
from . import config as toolconfig
from . import routes
from . import scheduler


APP_NAME = "ralph-robin"

# A provider that "succeeds" this many times in a row faster than the minimum
# iteration floor is not doing real work (instant no-op / misconfiguration). The
# orchestrator stops rather than spin or burn quota forever.
FAST_SUCCESS_ABORT_STREAK = 5

# A hard provider failure (non-zero, non-abort exit) rotates to the next provider
# instead of killing the persistent loop. Only a sustained streak with no
# successful increment in between — a permanently broken setup — is fatal.
HARD_FAIL_ABORT_STREAK = 6
# How long, in awake time, launches may end at a usage limit that usage data cannot confirm before the run stops for the operator.
UNKNOWN_LIMIT_SECONDS = 24 * 3600


USAGE = """Usage: ralph-robin
  ralph-robin (-p TEXT | -f FILE) [options]

Round-robin prompt submission across local LLM CLIs. By default it prefers the
provider with the highest remaining daily capacity (reset-window or budget
remaining broken down over the days until reset) among providers that are
currently usable, so weekly/budget quotas burn down more evenly without
idling on a rate-limited provider. Disable this with
--no-even-burn to keep using the current provider until it is exhausted.

ralph-robin runs a persistent loop and owns the orchestration: it picks a
provider, submits the prompt for one increment, and when that provider's CLI
exits cleanly it makes a fresh routing decision and submits again (e.g. Claude
-> ralph-robin -> Claude). When every configured provider is rate-limited it
does not stop; it suspends the computer with an RTC wake-up timer set to the
earliest provider window renewal, then on wake resumes this same loop and
re-evaluates the rotation (falling back to an in-process wait when suspend is
unavailable). The loop ends only after --max-duration (default 24h) or
--max-iterations increments, on a non-recoverable failure, or if a provider
keeps returning instant successes without doing work. Use --max-iterations 1
for the legacy single-shot behavior.

By default the selected CLI uses llm-scheduler's autonomous headless adapter
even from an interactive terminal. This avoids provider prompts blocking the
rotation. Use llm-scheduler directly for an attached interactive run.

Examples:
  ralph-robin --prompt-file task.md
  ralph-robin --prompt "Continue until tests pass"
  ralph-robin --providers claude,codex,copilot,kilo,opencode,minimax --prompt-file task.md
  ralph-robin --routes codex,claude,kilo-minimax-m3,kilo-zai-glm-52 --prompt-file task.md
  ralph-robin --prompt-file task.md --tmux llm-work
  ralph-robin --prompt-file task.md --dry-run

Options:
  -P, --providers LIST                     Providers in rotation (default: claude,codex,opencode).
      --routes LIST                        Route ids and/or bare provider names in rotation. Use this (with
                                            [routes.<id>] entries) when one launch CLI serves several models,
                                            e.g. kilo-minimax-m3 and kilo-zai-glm-52 both launch kilo but
                                            pin different --model values and gate on different capacity.
  -p, --prompt TEXT                        Prompt text.
  -f, --prompt-file FILE                   Read prompt from FILE, preserving content.
  -s, --scope SCOPE                        Capacity scope to gate on (default: auto).
  -W, --window SCOPE                       Deprecated alias for --scope.
  -m, --min-remaining PERCENT              Minimum required remaining percentage (default: 1).
  -i, --poll-interval SECONDS              Poll interval passed to llm-scheduler (default: 60).
  -u, --max-unavailable-wait SECONDS       Bound inconclusive usage waits before optimistic launch.
  -r, --retry-delays LIST                  Comma-separated retry delays (default: 60,180,600).
  -R, --no-retry                           Disable retries after failed submission.
  -e, --even-burn                          Prefer highest remaining daily capacity (default).
  -E, --no-even-burn                       Keep using current provider until exhausted.
  -n, --max-iterations N                   Stop after N successful increments (0 means no limit).
  -D, --max-duration DURATION              Stop after duration like 24h, 90m, 30s (default: 24h).
  -I, --min-iteration-seconds N            Floor on successive increment runtime (default: 5).
  -x, --prefix LIST                        Prefix relayed lines with fields: time, provider, usage.
  -X, --prefix-usage-interval SECONDS      Refresh interval for cached prefix usage field.
  -C, --cwd DIR                            Working directory for target CLI.
  -F, --fresh                              Launch a fresh CLI process through llm-scheduler.
  -H, --headless                           Use non-interactive provider command on captured PTY.
  -T, --tmux SESSION[:WINDOW]              Execute through tmux via llm-scheduler.
  -g, --command-template TEMPLATE          Override provider command; placeholders: {provider}, {prompt}, {prompt_file}, {cwd}.
      --command-template-providers LIST    Providers the template is for (default: the one its executable names, else all).
  -y, --auto-confirm                       Acknowledge only known safe prompts (default).
  -Y, --no-auto-confirm                    Disable automatic prompt acknowledgement.
  -q, --headless-idle-timeout SECONDS      Abort headless runs with no output progress (0 disables).
  -Q, --headless-question-timeout SECONDS  Abort headless runs that ask a question then stall.
  -L, --log-dir DIR                        Log directory.
  -S, --state-file FILE                    Rotation state file.
  -k, --wake                               Pass best-effort wake scheduling to llm-scheduler.
  -U, --suspend-until-ready                Suspend even for selected provider wait gates.
      --watchdog                           Arm a hardware watchdog across suspend to recover a wedged resume.
  -d, --dry-run                            Resolve rotation and usage state without submitting.
  -h, --help                               Show this help.

Providers: codex, claude, copilot, kilo, opencode, minimax.
Scopes: auto, 5h, weekly, monthly, balance, budget, byok, ungated.
"""


@dataclass
class RalphConfig:
    providers_spec: str = "claude,codex,opencode"
    providers: list[str] = field(default_factory=list)
    # Route mode. When ``routes`` is non-empty, ``ralph-robin`` rotates
    # over RoutePolicy entries (parsed from the config) instead of
    # provider names. The legacy ``providers`` field is then empty.
    routes_spec: str = ""
    routes: list[str] = field(default_factory=list)
    route_policies: dict[str, toolconfig.RoutePolicy] = field(default_factory=dict)
    prompt_text: str = ""
    prompt_file: str = ""
    prompt_source: str = ""
    scope: str = "auto"
    min_remaining: str = "1"
    poll_interval: str = "60"
    max_unavailable_wait: str = "900"
    retry_delays: str = "60,180,600"
    cwd: str = field(default_factory=lambda: str(Path.cwd()))
    exec_mode: str = "fresh"
    tmux_target: str = ""
    command_template: str = ""
    # Providers the command template was written for; empty means "infer from the template".
    command_template_providers: tuple[str, ...] = ()
    auto_confirm: bool = True
    headless: bool = True
    log_dir: Path = field(default_factory=common.ralph_log_dir)
    state_file: Path = field(default_factory=common.ralph_state_file)
    wake: bool = False
    suspend_until_ready: bool = False
    watchdog: bool = False
    dry_run: bool = False
    even_burn: bool = True
    max_iterations: str = "0"
    max_duration: str = "24h"
    min_iteration_seconds: str = "5"
    prefix_spec: str = "time,provider"
    prefix_fields: list[str] = field(default_factory=list)
    prefix_usage_interval: str = "15"
    completed_counts: dict[str, int] = field(default_factory=dict)
    # Per-provider routing policies (model + allow_fallback) resolved from the
    # shared config file, keyed by provider name.
    policies: dict[str, toolconfig.ProviderPolicy] = field(default_factory=dict)
    # CLI flags the user passed explicitly, so config-file values never clobber
    # them (precedence: built-in defaults < config file < CLI flags).
    explicit: set[str] = field(default_factory=set)


def trim(value: str) -> str:
    return value.strip()


def parse_duration(text: str) -> int | None:
    """Parse a duration like 24h, 90m, 30s, 1d, 1.5h, or bare seconds.

    Returns the number of seconds (0 means "no limit"), or None if invalid.
    """
    s = text.strip().lower()
    if s == "":
        return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    mult = 1
    if s[-1] in units:
        mult = units[s[-1]]
        s = s[:-1]
    try:
        value = float(s)
    except ValueError:
        return None
    if value < 0:
        return None
    return int(value * mult)


def monotonic() -> float:
    return time.monotonic()


def sleep_seconds(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def suspend_wait_chunk_seconds() -> float:
    """Max length of a single sleep while waiting out a suspend window.

    Bounded so the wall clock is re-checked soon after the machine resumes; also
    overridable (mainly for tests) via LLM_RALPH_WAIT_POLL_SECONDS.
    """
    raw = os.environ.get("LLM_RALPH_WAIT_POLL_SECONDS", "")
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    return value if value > 0 else 15.0


def wait_until_epoch(target_epoch: int, should_interrupt: Any | None = None) -> bool:
    """Block until the wall clock reaches target_epoch, polling in short chunks.

    This must survive a system suspend that happens during the wait. time.sleep()
    counts CLOCK_MONOTONIC, which the kernel freezes while suspended, so a single
    sleep would keep running for its full duration *after* the machine resumes
    (the renewal would pass unnoticed and the loop would hang). Re-reading the
    wall clock between bounded chunks ends the wait as soon as real time catches
    up to the target, no matter how long the machine was actually asleep.
    """
    chunk = suspend_wait_chunk_seconds()
    while True:
        if callable(should_interrupt) and should_interrupt():
            return False
        remaining = target_epoch - common.now_epoch()
        if remaining <= 0:
            return True
        sleep_seconds(min(float(remaining), 1.0 if callable(should_interrupt) else chunk))


def color_enabled() -> bool:
    return bool(
        sys.stderr.isatty()
        and os.environ.get("TERM") != "dumb"
        and not os.environ.get("NO_COLOR")
        and not os.environ.get("LLM_USAGE_NO_COLOR")
    )


def style(text: str, role: str) -> str:
    return common.ansi_wrap(text, role) if color_enabled() else text


def status_line(message: str, *, level: str = "info") -> None:
    role = level if level in common.ANSI_COLOR_ROLES else "info"
    stamp = time.strftime("[%H:%M:%S] ")
    prefix = style(f"{common.symbol_prefix('brand')}ralph-robin", "brand")
    marker = common.symbol_prefix(role).rstrip()
    marker_text = f"{style(marker, role)} " if marker else ""
    print(f"{style(stamp, 'dim')}{prefix}: {marker_text}{message}", file=sys.stderr)


def decision_summary(decision: dict[str, Any]) -> str:
    reason = str(decision.get("reason", "unknown"))
    windows = decision.get("windows")
    parts: list[str] = []
    if isinstance(windows, list):
        for window in windows:
            if not isinstance(window, dict):
                continue
            name = window.get("name", "?")
            kind = window.get("kind") or "reset_window"
            if kind == "balance":
                amount = window.get("remaining_amount")
                currency = window.get("currency") or ""
                if amount is not None:
                    if currency:
                        parts.append(f"{name} {currency}{common.fmt_number(amount)} left")
                    else:
                        parts.append(f"{name} {common.fmt_number(amount)} left")
                continue
            if kind == "ungated":
                text = window.get("label") or name
                parts.append(f"{name} {text}")
                continue
            remaining = window.get("remaining")
            if isinstance(remaining, (int, float)):
                parts.append(f"{name} {common.fmt_pct(remaining)}% left")
    wait_until = decision.get("wait_until")
    if reason == "rate-limited" and isinstance(wait_until, int):
        parts.append(f"until {common.format_local_epoch(wait_until)}")
    elif reason == "budget-exhausted" and isinstance(wait_until, int):
        parts.append(f"reset at {common.format_local_epoch(wait_until)}")
    elif reason == "insufficient-balance":
        parts.append("add balance")
    detail = ", ".join(parts) if parts else "-"
    return f"{reason} ({detail})"


def print_usage_summary(selection: dict[str, Any]) -> None:
    decisions = selection.get("decisions")
    if not isinstance(decisions, list):
        return
    rendered: list[str] = []
    for item in decisions:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider", "?"))
        # In route mode the route id is the user-facing unit; the
        # provider is just the launch CLI. Show the route id when set
        # so the live status line ties back to the configured route.
        rid = item.get("route")
        label = f"{rid} ({provider})" if isinstance(rid, str) and rid else provider
        summary = decision_summary(item)
        if item.get("usable") is True:
            rendered.append(f"{style(label, 'ok')}: {summary}")
        elif item.get("reason") == "rate-limited":
            rendered.append(f"{style(label, 'error')}: {summary}")
        else:
            rendered.append(f"{style(provider, 'warn')}: {summary}")
    status_line("usage " + " | ".join(rendered), level="dim")


def ralph_runtime_context(cfg: RalphConfig, selected_provider: str, selection: dict[str, Any]) -> str:
    decisions = selection.get("decisions")
    summaries: list[str] = []
    if isinstance(decisions, list):
        for item in decisions:
            if isinstance(item, dict):
                rid = item.get("route") or ""
                if rid and rid in getattr(cfg, "route_policies", {}):
                    label = f"{rid} (provider={item.get('provider', '?')})"
                else:
                    label = str(item.get("provider", "?"))
                summaries.append(f"- {label}: {decision_summary(item)}")
    decision_text = "\n".join(summaries) if summaries else "- unavailable"
    selected_route = ""
    if isinstance(selection, dict):
        rid = selection.get("route")
        if isinstance(rid, str) and rid and rid in getattr(cfg, "route_policies", {}):
            selected_route = rid
    rotation_text = ", ".join(cfg.routes) if cfg.routes else ", ".join(cfg.providers)
    route_line = f"- Current selected route: {selected_route}\n" if selected_route else ""
    return (
        "RALPH ROBIN RUNTIME CONTEXT\n"
        "This block is injected by ralph-robin and takes precedence for scheduling, handoff, and capacity decisions.\n"
        f"- Current selected provider: {selected_provider}\n"
        f"{route_line}"
        f"- Configured provider rotation: {rotation_text}\n"
        "- Treat any original prompt instruction to check or schedule a different provider as stale unless Ralph's latest decisions show the current provider is unusable.\n"
        f"- For stop thresholds such as session window, credits, balance, budget, or below 25%, evaluate the current selected provider ({selected_provider}) and its current scopes (balance, budget, ungated, or reset window), not a previously-used provider named in the prompt.\n"
        "- Do not run provider-specific llm-scheduler --suspend-until-ready commands from the original prompt while the current selected provider is usable; Ralph owns cross-provider rotation and suspend decisions.\n"
        "- Latest Ralph capacity decisions:\n"
        f"{decision_text}\n"
        "END RALPH ROBIN RUNTIME CONTEXT\n"
    )


def provider_prompt_for(cfg: RalphConfig, selected_provider: str, selection: dict[str, Any], prompt: str) -> str:
    return f"{ralph_runtime_context(cfg, selected_provider, selection)}\n{prompt}"


def parse_providers(raw: str) -> list[str]:
    providers: list[str] = []
    for part in raw.split(","):
        provider = trim(part)
        if not provider:
            continue
        if provider not in {"codex", "claude", "copilot", "kilo", "opencode", "minimax", "zai"}:
            common.err(f"invalid provider in --providers: {provider}")
            raise SystemExit(2)
        providers.append(provider)
    if not providers:
        common.err("--providers must name at least one provider")
        raise SystemExit(2)
    return providers


def parse_routes_spec(raw: str) -> list[str]:
    """Parse the ``--routes`` value into a list of route ids.

    Returns an empty list for empty / off-style tokens; a non-empty
    list preserves order and de-duplicates while keeping the first
    occurrence.
    """
    raw = (raw or "").strip()
    if not raw or raw.lower() in {"none", "off"}:
        return []
    out: list[str] = []
    for part in raw.split(","):
        rid = trim(part)
        if rid and rid not in out:
            out.append(rid)
    return out


# Tokens that disable the per-line prefix entirely (no fields, no brackets).
PREFIX_OFF_TOKENS = {"none", "off"}


def parse_prefix_fields(raw: str) -> list[str]:
    """Parse the --prefix value into an ordered list of prefix fields.

    Accepts a comma-separated combination of common.LINE_PREFIX_FIELDS, in any
    order, de-duplicated while preserving first occurrence. An empty value or a
    "none"/"off" token turns the prefix off entirely.
    """
    fields: list[str] = []
    for part in raw.split(","):
        token = trim(part).lower()
        if not token:
            continue
        if token in PREFIX_OFF_TOKENS:
            return []
        if token not in common.LINE_PREFIX_FIELDS:
            common.err(f"invalid field in --prefix: {token} (choose from {', '.join(common.LINE_PREFIX_FIELDS)}, or none)")
            raise SystemExit(2)
        if token not in fields:
            fields.append(token)
    return fields


def parse_args(argv: list[str]) -> RalphConfig:
    cfg = RalphConfig()
    i = 0
    while i < len(argv):
        arg = argv[i]
        def need_value(msg: str) -> str:
            nonlocal i
            if i + 1 >= len(argv):
                common.err(msg)
                raise SystemExit(2)
            value = argv[i + 1]
            i += 2
            return value

        if arg in ("-P", "--providers"):
            cfg.providers_spec = need_value("--providers requires a value")
            cfg.explicit.add("providers")
        elif arg in ("--routes"):
            cfg.routes_spec = need_value("--routes requires a value")
            cfg.explicit.add("routes")
        elif arg in ("-p", "--prompt"):
            cfg.prompt_text = need_value("--prompt requires text")
            cfg.prompt_source = "inline"
        elif arg in ("-f", "--prompt-file"):
            cfg.prompt_file = need_value("--prompt-file requires a file")
            cfg.prompt_source = f"file:{cfg.prompt_file}"
        elif arg in ("-s", "--scope", "-W", "--window"):  # --window is a deprecated alias for --scope
            cfg.scope = need_value("--scope requires a value")
            cfg.explicit.add("scope")
        elif arg in ("-m", "--min-remaining"):
            cfg.min_remaining = need_value("--min-remaining requires a value")
            cfg.explicit.add("min_remaining")
        elif arg in ("-i", "--poll-interval"):
            cfg.poll_interval = need_value("--poll-interval requires seconds")
            cfg.explicit.add("poll_interval")
        elif arg in ("-u", "--max-unavailable-wait"):
            cfg.max_unavailable_wait = need_value("--max-unavailable-wait requires seconds")
            cfg.explicit.add("max_unavailable_wait")
        elif arg in ("-r", "--retry-delays"):
            cfg.retry_delays = need_value("--retry-delays requires a list")
            cfg.explicit.add("retry_delays")
        elif arg in ("-R", "--no-retry"):
            cfg.retry_delays = ""
            cfg.explicit.add("retry_delays")
            i += 1
        elif arg in ("-e", "--even-burn"):
            cfg.even_burn = True
            cfg.explicit.add("even_burn")
            i += 1
        elif arg in ("-E", "--no-even-burn"):
            cfg.even_burn = False
            cfg.explicit.add("even_burn")
            i += 1
        elif arg in ("-n", "--max-iterations"):
            cfg.max_iterations = need_value("--max-iterations requires a count")
            cfg.explicit.add("max_iterations")
        elif arg in ("-D", "--max-duration"):
            cfg.max_duration = need_value("--max-duration requires a duration")
            cfg.explicit.add("max_duration")
        elif arg in ("-I", "--min-iteration-seconds"):
            cfg.min_iteration_seconds = need_value("--min-iteration-seconds requires seconds")
            cfg.explicit.add("min_iteration_seconds")
        elif arg in ("-x", "--prefix"):
            cfg.prefix_spec = need_value("--prefix requires a value")
            cfg.explicit.add("prefix")
        elif arg in ("-X", "--prefix-usage-interval"):
            cfg.prefix_usage_interval = need_value("--prefix-usage-interval requires seconds")
            cfg.explicit.add("prefix_usage_interval")
        elif arg in ("-C", "--cwd"):
            cfg.cwd = need_value("--cwd requires a directory")
        elif arg in ("-F", "--fresh"):
            cfg.exec_mode = "fresh"
            cfg.tmux_target = ""
            i += 1
        elif arg in ("-H", "--headless"):
            cfg.headless = True
            i += 1
        elif arg in ("-T", "--tmux"):
            cfg.exec_mode = "tmux"
            cfg.tmux_target = need_value("--tmux requires SESSION[:WINDOW]")
        elif arg in ("-g", "--command-template"):
            cfg.command_template = need_value("--command-template requires a template")
        elif arg == "--command-template-providers":
            cfg.command_template_providers = tuple(
                name.strip() for name in need_value("--command-template-providers requires a provider list").split(",") if name.strip()
            )
        elif arg in ("-y", "--auto-confirm"):
            cfg.auto_confirm = True
            i += 1
        elif arg in ("-Y", "--no-auto-confirm"):
            cfg.auto_confirm = False
            i += 1
        elif arg in ("-q", "--headless-idle-timeout"):
            os.environ["LLM_SCHEDULER_IDLE_TIMEOUT"] = need_value("--headless-idle-timeout requires seconds")
        elif arg in ("-Q", "--headless-question-timeout"):
            os.environ["LLM_SCHEDULER_QUESTION_IDLE_TIMEOUT"] = need_value("--headless-question-timeout requires seconds")
        elif arg in ("-L", "--log-dir"):
            cfg.log_dir = Path(need_value("--log-dir requires a directory"))
        elif arg in ("-S", "--state-file"):
            cfg.state_file = Path(need_value("--state-file requires a file"))
        elif arg in ("-k", "--wake"):
            cfg.wake = True
            i += 1
        elif arg in ("-U", "--suspend-until-ready"):
            cfg.suspend_until_ready = True
            cfg.wake = True
            i += 1
        elif arg == "--watchdog":
            cfg.watchdog = True
            i += 1
        elif arg in ("-d", "--dry-run"):
            cfg.dry_run = True
            i += 1
        elif arg in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(0)
        else:
            common.err(f"unknown option: {arg}")
            print(USAGE, end="", file=sys.stderr)
            raise SystemExit(2)
    return cfg


# Config keys (merged [defaults] + [ralph]) mapped to (RalphConfig attr, kind).
_RALPH_CONFIG_FIELDS: dict[str, tuple[str, str]] = {
    "providers": ("providers_spec", "list"),
    "routes": ("routes_spec", "list"),
    "scope": ("scope", "str"),
    "min_remaining": ("min_remaining", "str"),
    "poll_interval": ("poll_interval", "str"),
    "max_unavailable_wait": ("max_unavailable_wait", "str"),
    "retry_delays": ("retry_delays", "str"),
    "even_burn": ("even_burn", "bool"),
    "max_iterations": ("max_iterations", "str"),
    "max_duration": ("max_duration", "str"),
    "min_iteration_seconds": ("min_iteration_seconds", "str"),
    "prefix": ("prefix_spec", "str"),
    "prefix_usage_interval": ("prefix_usage_interval", "str"),
}


def apply_config(cfg: RalphConfig, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Fill config-file values for flags not passed explicitly; return the config.

    Precedence: built-in defaults < config file < CLI flags. Per-provider
    policies are resolved later (in :func:`main`) once the provider list is
    parsed.
    """
    conf = toolconfig.load_config(env)
    if not conf:
        return conf
    tool = toolconfig.merged_tool_config(conf, "ralph")
    for key, (attr, kind) in _RALPH_CONFIG_FIELDS.items():
        if key in cfg.explicit or tool.get(key) is None:
            continue
        # ``--providers`` explicitly selects legacy provider rotation.  A
        # configured ``[ralph].routes`` list must not silently switch that
        # invocation into route mode (and launch a different CLI/model).
        # ``--routes`` remains the explicit way to opt into route mode.
        if key == "routes" and "providers" in cfg.explicit:
            continue
        value = tool[key]
        if kind == "bool":
            setattr(cfg, attr, bool(value))
        elif kind == "list":
            setattr(cfg, attr, ",".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value))
        else:
            setattr(cfg, attr, "true" if value is True else "false" if value is False else str(value))
    return conf


def resolve_policies(cfg: RalphConfig, conf: dict[str, Any]) -> None:
    """Resolve a per-provider :class:`ProviderPolicy` for each rotation member."""
    policies: dict[str, toolconfig.ProviderPolicy] = {}
    for provider in cfg.providers:
        policy = toolconfig.provider_policy(conf, provider)
        if policy.model and provider not in scheduler.MODEL_FLAG_PROVIDERS:
            common.err(f"warning: model pinning is not supported for provider '{provider}'; ignoring model={policy.model}")
            policy = toolconfig.ProviderPolicy(model=None, allow_fallback=policy.allow_fallback, scope=policy.scope, min_remaining=policy.min_remaining, capacity_provider=policy.capacity_provider)
        elif scheduler.model_missing_slash(provider, policy.model):
            common.err(f"warning: {provider} requires model pins in 'provider/model' format (e.g. 'zai/glm-4.7'); model={policy.model!r} is missing the '/' and the launch CLI will likely reject it")
        policies[provider] = policy
    cfg.policies = policies


def drop_disabled_rotation_entries(cfg: RalphConfig) -> None:
    """Remove rotation entries whose launch CLI is not an enabled provider.

    The enabled set comes from ``[usage].providers`` / ``LLM_USAGE_PROVIDERS``
    (see ``config.enabled_providers``); without it every provider is enabled.
    A route is kept or dropped by its launch CLI, not by the provider its
    capacity is delegated to. The spec strings are rewritten to the remaining
    entries so the saved rotation state matches the rotation actually used.
    An empty rotation after filtering is a configuration error.
    """
    enabled = toolconfig.enabled_providers()
    if enabled is None:
        return
    if cfg.routes:
        dropped = [rid for rid in cfg.routes if cfg.route_policies[rid].provider not in enabled]
        cfg.routes = [rid for rid in cfg.routes if rid not in dropped]
        if dropped:
            cfg.routes_spec = ",".join(cfg.routes)
        remaining = cfg.routes
    else:
        dropped = [provider for provider in cfg.providers if provider not in enabled]
        cfg.providers = [provider for provider in cfg.providers if provider not in dropped]
        if dropped:
            cfg.providers_spec = ",".join(cfg.providers)
        remaining = cfg.providers
    if dropped:
        common.err(f"warning: skipping {', '.join(dropped)}: not in [usage].providers / LLM_USAGE_PROVIDERS")
    if not remaining:
        common.err("no rotation entries left: every configured provider or route is disabled by [usage].providers / LLM_USAGE_PROVIDERS")
        raise SystemExit(2)


def validate_args(cfg: RalphConfig) -> None:
    cfg.providers = parse_providers(cfg.providers_spec)
    cfg.routes = parse_routes_spec(cfg.routes_spec)
    common.validate_prompt_args(cfg.prompt_text, cfg.prompt_file)
    # The scope must be valid for whichever provider's windows are actually read:
    # a provider with capacity_provider set is gated on that other provider's
    # scopes (e.g. opencode->minimax makes 5h/weekly valid for the opencode slot).
    conf = toolconfig.load_config()
    if cfg.routes:
        # --routes overrides any [ralph].routes. Entries may be declared
        # route ids or known provider names; anything else is a hard
        # error so a typo in a CLI flag never silently picks an unrelated
        # implicit route.
        from . import routes as _routes

        cfg.route_policies = {}
        for rid in cfg.routes:
            policy = _routes.route_or_implicit_provider(conf, rid)
            if policy is None:
                common.err(f"--routes references unknown route id or provider: {rid!r}")
                raise SystemExit(2)
            cfg.route_policies[rid] = policy
        # Also resolve any [ralph].routes that the config carries so a
        # user who set both flags gets the union (the --routes flag
        # wins on order, and any config-only routes are appended).
        from .routes import resolve_routes

        for policy in resolve_routes(conf):
            cfg.route_policies.setdefault(policy.route_id, policy)
        # The selected scope must be valid for the launch provider each
        # route is bound to. Most routes default to "auto", which is
        # always valid; only flag a hard mismatch.
        for rid in cfg.routes:
            route = cfg.route_policies.get(rid)
            if route is None:
                common.err(f"--routes references unknown route id: {rid!r}")
                raise SystemExit(2)
            if scheduler.model_missing_slash(route.provider, route.model):
                common.err(f"warning: route '{rid}' pins model={route.model!r} for provider '{route.provider}', which requires 'provider/model' format (e.g. 'zai/glm-4.7'); the launch CLI will likely reject this model")
            try:
                common.validate_provider_scope(route.provider, cfg.scope)
            except SystemExit:
                if cfg.scope != "auto":
                    raise
    drop_disabled_rotation_entries(cfg)
    if not cfg.routes:
        for provider in cfg.providers:
            capacity_provider = toolconfig.provider_policy(conf, provider).capacity_provider or provider
            common.validate_provider_scope(capacity_provider, cfg.scope)
    common.validate_gate_args(cfg.cwd, cfg.min_remaining, cfg.poll_interval, cfg.max_unavailable_wait, cfg.retry_delays)
    if not common.is_integer(cfg.max_iterations) or int(cfg.max_iterations) < 0:
        common.err("--max-iterations must be a non-negative integer")
        raise SystemExit(2)
    if parse_duration(cfg.max_duration) is None:
        common.err("--max-duration must be a duration like 24h, 90m, 30s, or seconds")
        raise SystemExit(2)
    if not common.is_integer(cfg.min_iteration_seconds) or int(cfg.min_iteration_seconds) < 0:
        common.err("--min-iteration-seconds must be a non-negative integer")
        raise SystemExit(2)
    cfg.prefix_fields = parse_prefix_fields(cfg.prefix_spec)
    if not common.is_integer(cfg.prefix_usage_interval) or int(cfg.prefix_usage_interval) < 0:
        common.err("--prefix-usage-interval must be a non-negative integer")
        raise SystemExit(2)
    if not common.is_integer(os.environ.get("LLM_SCHEDULER_IDLE_TIMEOUT", "600")):
        common.err("LLM_SCHEDULER_IDLE_TIMEOUT must be integer seconds")
        raise SystemExit(2)
    if not common.is_integer(os.environ.get("LLM_SCHEDULER_QUESTION_IDLE_TIMEOUT", "30")):
        common.err("LLM_SCHEDULER_QUESTION_IDLE_TIMEOUT must be integer seconds")
        raise SystemExit(2)


def reload_rotation(cfg: RalphConfig, providers_spec: str, routes_spec: str) -> str:
    """Switch a running loop to a new rotation; return an error text or ``""``.

    The new rotation goes through the same validation and policy resolution as
    the one given at startup. When it is invalid, ``cfg`` keeps the rotation it
    had before the call.
    """
    names = ("providers_spec", "routes_spec", "providers", "routes", "route_policies", "policies")
    saved = {name: getattr(cfg, name) for name in names}
    cfg.providers_spec, cfg.routes_spec = providers_spec, routes_spec
    try:
        validate_args(cfg)
        resolve_policies(cfg, toolconfig.load_config())
    except SystemExit:
        for name, value in saved.items():
            setattr(cfg, name, value)
        return "rotation is not valid for this mission's configuration"
    return ""


def safe_args_json(cfg: RalphConfig) -> dict[str, Any]:
    return {
        "providers_spec": cfg.providers_spec,
        "providers": cfg.providers,
        "policies": {p: {"model": pol.model, "allow_fallback": pol.allow_fallback, "capacity_provider": pol.capacity_provider} for p, pol in cfg.policies.items()},
        "scope": cfg.scope,
        "min_remaining": float(cfg.min_remaining),
        "poll_interval": int(cfg.poll_interval),
        "max_unavailable_wait": int(cfg.max_unavailable_wait),
        "retry_delays": cfg.retry_delays,
        "cwd": cfg.cwd,
        "mode": cfg.exec_mode,
        "tmux": cfg.tmux_target,
        "prompt_source": cfg.prompt_source,
        "log_dir": str(cfg.log_dir),
        "state_file": str(cfg.state_file),
        "headless_idle_timeout": int(os.environ.get("LLM_SCHEDULER_IDLE_TIMEOUT", "600")),
        "headless_question_timeout": int(os.environ.get("LLM_SCHEDULER_QUESTION_IDLE_TIMEOUT", "30")),
        "auto_confirm": cfg.auto_confirm,
        "headless": cfg.headless,
        "dry_run": cfg.dry_run,
        "wake": cfg.wake,
        "suspend_until_ready": cfg.suspend_until_ready,
        "watchdog": cfg.watchdog,
        "even_burn": cfg.even_burn,
        "max_iterations": int(cfg.max_iterations),
        "max_duration_seconds": parse_duration(cfg.max_duration) or 0,
        "min_iteration_seconds": int(cfg.min_iteration_seconds),
        "prefix_fields": list(cfg.prefix_fields),
        "prefix_usage_interval": int(cfg.prefix_usage_interval),
    }


def current_index_from_state(cfg: RalphConfig) -> int:
    if cfg.state_file.is_file() and cfg.state_file.stat().st_size > 0:
        try:
            obj = json.loads(cfg.state_file.read_text(encoding="utf-8"))
            expected = rotation_state_spec(cfg)
            legacy_expected = cfg.providers_spec
            actual = obj.get("rotation_spec")
            if not isinstance(actual, str):
                actual = obj.get("providers_spec")
            if actual == expected or (not cfg.routes and actual == legacy_expected):
                index = int(obj.get("current_index", 0))
            else:
                index = 0
        except (OSError, ValueError, json.JSONDecodeError):
            index = 0
    else:
        index = 0
    rotation_size = len(cfg.routes) if cfg.routes else len(cfg.providers)
    return index if 0 <= index < rotation_size else 0


def rotation_keys(cfg: RalphConfig) -> list[str]:
    return list(cfg.routes) if cfg.routes else list(cfg.providers)


def rotation_state_spec(cfg: RalphConfig) -> str:
    if cfg.routes:
        return cfg.routes_spec or ",".join(cfg.routes)
    return cfg.providers_spec


def completed_counts_from_state(cfg: RalphConfig) -> dict[str, int]:
    keys = rotation_keys(cfg)
    counts = {key: 0 for key in keys}
    if not cfg.state_file.is_file() or cfg.state_file.stat().st_size <= 0:
        return counts
    try:
        obj = json.loads(cfg.state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return counts
    expected = rotation_state_spec(cfg)
    actual = obj.get("rotation_spec")
    if not isinstance(actual, str):
        actual = obj.get("providers_spec")
    if actual != expected and (cfg.routes or actual != cfg.providers_spec):
        return counts
    raw = obj.get("completed_counts")
    if not isinstance(raw, dict):
        return counts
    for key in keys:
        try:
            value = int(raw.get(key, 0))
        except (TypeError, ValueError):
            value = 0
        counts[key] = max(0, value)
    return counts


def save_state(
    cfg: RalphConfig,
    selected_index: int,
    selected_provider: str,
    completed_counts: dict[str, int] | None = None,
) -> None:
    if cfg.dry_run:
        return
    common.ensure_private_cache_dir(cfg.state_file.parent)
    obj = {
        "providers_spec": cfg.providers_spec,
        "providers": cfg.providers,
        "routes_spec": cfg.routes_spec,
        "routes": cfg.routes,
        "rotation_spec": rotation_state_spec(cfg),
        "current_provider": selected_provider,
        "current_index": selected_index,
        "updated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).astimezone().isoformat(),
    }
    if completed_counts is not None:
        obj["completed_counts"] = {key: int(max(0, completed_counts.get(key, 0))) for key in rotation_keys(cfg)}
    common.write_private_text(cfg.state_file, json.dumps(obj, separators=(",", ":")) + "\n")


def rotation_order_indices(length: int, current_index: int) -> list[int]:
    return [(current_index + i) % length for i in range(length)]


WEEKLY_WINDOW_DAYS = common.REMAINING_TIME_WINDOW_SECONDS["weekly"] / 86400.0

# Total period in days for known scope names (mirrors capacity._PERIOD_DAYS).
_SCOPE_PERIOD_DAYS: dict[str, float] = {
    "5h": 5.0 / 24.0,
    "weekly": 7.0,
    "monthly": 30.0,
    "budget": 30.0,  # kilo / opencode budget resets monthly
}

# Scopes that gate usability but must NOT drive the even-burn *surplus* ranking.
# The 5h session window is a short, fast-resetting throttle: its pace deviation
# swings wildly between near-full (just reset) and exhausted (mid-burst), so
# folding it into the surplus score lets a momentarily-healthy 5h window mask a
# draining weekly/budget plan. That is exactly what kept ralph-robin pinned to
# one provider (codex especially) and burned a single plan to the floor without
# ever handing over. The 5h window still gates usability through
# :func:`capacity.decide`; it is only excluded from the headroom *comparison*.
_NON_PLAN_RANKING_SCOPES: frozenset[str] = frozenset({"5h"})


def _binding_plan_pace(windows: Any, env: dict[str, str] | None = None) -> float | None:
    """Binding (lowest) pace deviation across a decision's *plan* scopes.

    A provider is gated by its most-constrained scope, so the surplus it can
    safely absorb before it stops being usable is the **minimum** pace across
    its pace-rankable plan scopes — never the maximum. Taking the maximum let a
    fast-resetting 5h window mask a draining weekly window, which kept the
    selector pinned to the incumbent (the codex never-hands-over bug).

    Scopes are filtered twice:

    * ``balance`` / ``ungated`` / ``unknown`` / ``opaque`` scopes are not
      pace-rankable and are dropped by :func:`_scope_pace_remaining` (returns
      ``None``).
    * The 5h session throttle (:data:`_NON_PLAN_RANKING_SCOPES`) is dropped
      here: it gates usability but is too volatile to rank plan surplus by.

    Returns the binding (minimum) pace across the surviving plan scopes, or
    ``None`` when none remain so even-burn falls back to plain rotation.
    """
    if not isinstance(windows, list):
        return None
    binding: float | None = None
    for window in windows:
        if not isinstance(window, dict):
            continue
        if window.get("name") in _NON_PLAN_RANKING_SCOPES:
            continue
        score = _scope_pace_remaining(window, env)
        if score is None:
            continue
        if binding is None or score < binding:
            binding = score
    return binding


def _scope_pace_remaining(window: dict[str, Any], env: dict[str, str] | None = None) -> float | None:
    """Pace deviation (remaining − expected) for a single decision-window dict.

    Mirrors :func:`llm_tools.capacity.scope_pace` but consumes the legacy
    ``window`` shape (``name``, ``remaining``, ``reset_epoch``, ``kind``).
    Higher = more underused (headroom). Reset-window and budget scopes are
    rankable; balance and ungated are not.

    When the reset epoch is known, returns ``remaining − expected_remaining``
    where ``expected_remaining = days_left / total_period_days × 100``.  This
    matches the ``↑ headroom / = on pace / ↓ conserve`` guidance shown by
    llm-usage so ralph-robin's even-burn picks the most underused provider.
    Falls back to ``remaining / 7`` when the reset epoch is unknown.
    """
    kind = window.get("kind") or "reset_window"
    if kind in ("balance", "ungated", "unknown"):
        return None
    rem = window.get("remaining")
    if not isinstance(rem, (int, float)):
        return None
    env = env or os.environ
    reset_epoch = window.get("reset_epoch")
    if isinstance(reset_epoch, int) and reset_epoch > common.now_epoch(env):
        days_left = max((reset_epoch - common.now_epoch(env)) / 86400.0, 0.0)
        name = str(window.get("name") or "")
        total_days = (
            common.copilot_monthly_window_days(env) if name == "monthly" else _SCOPE_PERIOD_DAYS.get(name)
        )
        if total_days is not None and total_days > 0:
            return float(rem) - days_left / total_days * 100.0
        return float(rem) / max(days_left, 1.0)
    else:
        return float(rem) / 7.0


def remaining_daily_capacity(decision: dict[str, Any], env: dict[str, str] | None = None) -> float | None:
    """Binding remaining-per-day surplus across the decision's plan scopes.

    Reset-window (weekly/monthly) and budget scopes are ranked; the 5h session
    throttle and balance/ungated scopes are not. The score is the **binding
    (minimum)** pace across the rankable plan scopes, so a provider whose weekly
    is draining ranks below a peer with weekly headroom even while its 5h window
    looks healthy. A provider that exposes no rankable plan scope (balance /
    ungated only) returns ``None`` so even-burn falls back to plain rotation.
    See :func:`_binding_plan_pace`.
    """
    return _binding_plan_pace(decision.get("windows"), env)


def weekly_window_exhausted(decision: dict[str, Any]) -> bool:
    exhausted = decision.get("exhausted")
    if not isinstance(exhausted, list):
        return False
    return any(isinstance(window, dict) and window.get("name") == "weekly" for window in exhausted)


def decision_has_blocked_scope(decision: dict[str, Any], scope_name: str) -> bool:
    exhausted = decision.get("exhausted")
    if not isinstance(exhausted, list):
        return False
    return any(isinstance(window, dict) and window.get("name") == scope_name for window in exhausted)


def even_burn_candidate(decision: dict[str, Any]) -> bool:
    if decision.get("usable") is True:
        return True
    # A rate-limited or budget-exhausted decision can still be ranked
    # against the rest of the rotation by how much budget/weekly percent
    # remains per day, so even-burn can prefer the gentler provider.
    reason = decision.get("reason")
    if reason == "rate-limited" and not weekly_window_exhausted(decision):
        return True
    if reason == "budget-exhausted" and not decision_has_blocked_scope(decision, "budget"):
        return True
    return False


def even_burn_index(cfg: RalphConfig, decisions: list[dict[str, Any]], current_index: int, skipped: set[str]) -> int | None:
    # Build the rankable set from candidates whose decision carries a
    # numeric daily-capacity score. An unrankable-but-usable route
    # (opaque, ungated, balance-only) is intentionally excluded: it
    # cannot anchor even-burn, but it does NOT collapse the ranking
    # for the rest of the rotation. The previous implementation
    # short-circuited this whole function to ``None`` whenever a
    # single unrankable candidate existed, leaving every other
    # rankable candidate with no even-burn decision at all — that
    # was the rank-collapse bug fixed in the route model work.
    rankable: list[int] = []
    for i, decision in enumerate(decisions):
        if cfg.providers[i] in skipped:
            continue
        if remaining_daily_capacity(decision) is None:
            continue
        if not even_burn_candidate(decision):
            continue
        rankable.append(i)
    if len(rankable) < 2:
        return None
    ready = [i for i in rankable if decisions[i].get("usable") is True]
    # Need at least two *ready* rankable candidates to make an
    # even-burn choice. With only one ready rankable candidate the
    # caller falls through to the "current-usable" branch and stays
    # on the ready provider (the original behaviour the test suite
    # pins: a single ready rankable beats a blocked higher-headroom
    # peer).
    if len(ready) < 2:
        return None
    scored: list[tuple[float, int, int, int]] = []
    rotation_rank = {idx: rank for rank, idx in enumerate(rotation_order_indices(len(cfg.providers), current_index))}
    for i in ready:
        score = remaining_daily_capacity(decisions[i])
        if score is None:
            continue
        usable = 1 if decisions[i].get("usable") is True else 0
        scored.append((score, usable, -rotation_rank[i], i))
    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][3]


def _count_for(completed_counts: dict[str, int] | None, key: str) -> int:
    if not completed_counts:
        return 0
    try:
        return max(0, int(completed_counts.get(key, 0)))
    except (TypeError, ValueError):
        return 0


def mixed_capacity_fair_index(
    decisions: list[dict[str, Any]],
    keys: list[str],
    current_index: int,
    skipped: set[str],
    completed_counts: dict[str, int] | None,
    capacity_fn: Any,
) -> int | None:
    """Fair selector for rotations that mix measurable and opaque capacity.

    Reset-window/budget providers can be ranked by remaining daily capacity.
    Opaque/ungated providers cannot, but they are still real providers that
    should receive turns while they are usable. For mixed rotations, select
    among the least-completed usable candidates first; when that cohort contains
    multiple measurable candidates, use the existing even-burn score as the
    tie-break. This keeps opaque routes from starving without inventing a fake
    quota for them.
    """
    if not decisions or not keys:
        return None
    usable: list[int] = []
    rankable: set[int] = set()
    unrankable: set[int] = set()
    for i, key in enumerate(keys):
        if key in skipped:
            continue
        if i >= len(decisions) or decisions[i].get("usable") is not True:
            continue
        usable.append(i)
        if capacity_fn(decisions[i]) is None:
            unrankable.add(i)
        else:
            rankable.add(i)
    if not rankable or not unrankable:
        return None

    min_count = min(_count_for(completed_counts, keys[i]) for i in usable)
    tied = [i for i in usable if _count_for(completed_counts, keys[i]) == min_count]
    tied_rankable = [i for i in tied if i in rankable]
    if len(tied_rankable) >= 2:
        rotation_rank = {idx: rank for rank, idx in enumerate(rotation_order_indices(len(keys), current_index))}
        scored: list[tuple[float, int, int]] = []
        for i in tied_rankable:
            score = capacity_fn(decisions[i])
            if score is None:
                continue
            scored.append((score, -rotation_rank[i], i))
        if scored:
            scored.sort(reverse=True)
            return scored[0][2]

    tied_set = set(tied)
    for i in rotation_order_indices(len(keys), current_index):
        if i in tied_set:
            return i
    return tied[0] if tied else None


# --- Route-mode selection -----------------------------------------------------


def _route_decision_for_index(cfg: RalphConfig, route_id: str) -> dict[str, Any]:
    """Build a single route's decision dict in the same shape
    :func:`select_provider` consumes for providers.

    The decision's ``provider`` field is the launch provider; the
    route id is exposed via ``route``. ``windows`` mirrors the per-scope
    list that the provider decision path produces so
    :func:`remaining_daily_capacity` keeps working for any rankable
    scopes.
    """
    from .routes import usage_snapshot_and_decision_for_route

    route = cfg.route_policies.get(route_id)
    if route is None:
        return {
            "route": route_id,
            "provider": "",
            "usable": False,
            "reason": "unknown-route",
            "wait_until": common.now_epoch() + max(1, int(cfg.poll_interval)),
            "windows": [],
        }
    snapshot, decision = usage_snapshot_and_decision_for_route(
        route,
        cfg.scope,
        cfg.min_remaining,
        cfg.poll_interval,
        allow_fallback=route.allow_fallback,
    )
    out = dict(decision)
    out["route"] = route_id
    out["selected_model"] = route.model or snapshot.get("selected_model")
    out["route_snapshot"] = snapshot
    return out


def _route_remaining_daily_capacity(decision: dict[str, Any], env: dict[str, str] | None = None) -> float | None:
    """Binding daily-capacity surplus for a route decision.

    Routes whose only scope is opaque / ungated / balance return ``None`` so
    even-burn falls back to the rotation logic. Routes that mix an opaque scope
    with a rankable budget / reset-window scope use the binding (minimum) pace
    across the rankable plan scopes, excluding the 5h session throttle, exactly
    like :func:`remaining_daily_capacity`.
    """
    return _binding_plan_pace(decision.get("windows"), env)


def _even_burn_route_index(
    decisions: list[dict[str, Any]],
    route_ids: list[str],
    current_index: int,
    skipped: set[str],
) -> int | None:
    """Even-burn ranking over route decisions.

    Mirrors :func:`even_burn_index`: only ready rankable routes compete,
    so the existing test-suite guarantee that a single ready rankable
    beats a blocked higher-headroom peer is preserved. An unrankable
    ready route (opaque, ungated) is excluded from the rankable set
    here too — it cannot anchor even-burn but it does NOT collapse
    ranking for the rest of the rotation (the rank-collapse fix).
    Returns the index of the best candidate, or ``None`` when fewer
    than two ready rankable candidates exist.
    """
    rankable: list[int] = []
    for i, rid in enumerate(route_ids):
        if rid in skipped:
            continue
        if _route_remaining_daily_capacity(decisions[i]) is None:
            continue
        rankable.append(i)
    if len(rankable) < 2:
        return None
    ready = [i for i in rankable if decisions[i].get("usable") is True]
    if len(ready) < 2:
        return None
    rotation_rank = {idx: rank for rank, idx in enumerate(rotation_order_indices(len(route_ids), current_index))}
    scored: list[tuple[float, int, int, int]] = []
    for i in ready:
        score = _route_remaining_daily_capacity(decisions[i])
        if score is None:
            continue
        usable = 1 if decisions[i].get("usable") is True else 0
        scored.append((score, usable, -rotation_rank[i], i))
    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][3]


def select_route(
    cfg: RalphConfig,
    logs: common.RunLogs,
    current_index: int,
    skipped: set[str],
    completed_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Route-mode selection. Mirrors :func:`select_provider` but iterates
    over configured routes.

    The decision log is enriched with ``route`` and ``selected_model``
    keys so downstream rendering and runtime-context injection know
    what was actually chosen. Each route is resolved through
    :func:`_route_decision_for_index` which routes opaque / delegate /
    provider / provider_model / balance / budget / ungated capacity
    policies through the same plumbing as provider mode.
    """
    route_ids = list(cfg.routes)
    decisions: list[dict[str, Any]] = []
    for rid in route_ids:
        decision = _route_decision_for_index(cfg, rid)
        decisions.append(decision)
        common.log_event(logs, "route_decision", decision)
    if completed_counts is None:
        completed_counts = getattr(cfg, "completed_counts", None)
    if cfg.even_burn:
        fair = mixed_capacity_fair_index(
            decisions,
            route_ids,
            current_index,
            skipped,
            completed_counts,
            _route_remaining_daily_capacity,
        )
        if fair is not None:
            return {
                "index": fair,
                "route": route_ids[fair],
                "provider": decisions[fair].get("provider", ""),
                "rotation_reason": "fair-rotation",
                "all_rate_limited": False,
                "decision": decisions[fair],
                "decisions": decisions,
            }
        balanced = _even_burn_route_index(decisions, route_ids, current_index, skipped)
        if balanced is not None:
            return {
                "index": balanced,
                "route": route_ids[balanced],
                "provider": decisions[balanced].get("provider", ""),
                "rotation_reason": "even-burn",
                "all_rate_limited": False,
                "decision": decisions[balanced],
                "decisions": decisions,
            }
    # 1. Current route still usable.
    if 0 <= current_index < len(route_ids) and decisions[current_index].get("usable") is True and route_ids[current_index] not in skipped:
        return {
            "index": current_index,
            "route": route_ids[current_index],
            "provider": decisions[current_index].get("provider", ""),
            "rotation_reason": "current-usable",
            "all_rate_limited": False,
            "decision": decisions[current_index],
            "decisions": decisions,
        }
    # 2. Advance in rotation order to the next usable route.
    for i in range(1, len(route_ids)):
        nxt = (current_index + i) % len(route_ids)
        if decisions[nxt].get("usable") is True and route_ids[nxt] not in skipped:
            return {
                "index": nxt,
                "route": route_ids[nxt],
                "provider": decisions[nxt].get("provider", ""),
                "rotation_reason": "advanced-to-usable",
                "all_rate_limited": False,
                "decision": decisions[nxt],
                "decisions": decisions,
            }
    # 3. No usable route. Pick the soonest blocked-but-recoverable
    #    route (waiting until its wait_until), or fall back to the
    #    first non-skipped route as a last resort.
    active = [(i, d) for i, d in enumerate(decisions) if route_ids[i] not in skipped]
    blocked_reasons = {"rate-limited", "budget-exhausted", "insufficient-balance", "blocked", "missing-cli"}
    best_index = -1
    best_wait: int | None = None
    for i, d in active:
        wait_until = d.get("wait_until")
        if d.get("reason") in blocked_reasons and isinstance(wait_until, int):
            if best_wait is None or wait_until < best_wait:
                best_wait = wait_until
                best_index = i
    if best_index == -1:
        for i in range(len(route_ids)):
            fallback = (current_index + i) % len(route_ids)
            if route_ids[fallback] not in skipped:
                best_index = fallback
                break
    if best_index == -1:
        return {
            "index": -1,
            "route": "",
            "provider": "",
            "rotation_reason": "all-skipped",
            "all_rate_limited": False,
            "decision": {"usable": False, "reason": "all-skipped"},
            "decisions": decisions,
        }
    return {
        "index": best_index,
        "route": route_ids[best_index],
        "provider": decisions[best_index].get("provider", ""),
        "rotation_reason": "all-unusable",
        "all_rate_limited": bool(best_wait is not None),
        "decision": decisions[best_index],
        "decisions": decisions,
    }


def select_provider(
    cfg: RalphConfig,
    logs: common.RunLogs,
    current_index: int,
    skipped: set[str],
    completed_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    if cfg.routes:
        return select_route(cfg, logs, current_index, skipped, completed_counts)
    decisions: list[dict[str, Any]] = []
    for provider in cfg.providers:
        policy = cfg.policies.get(provider)
        capacity_provider = policy.capacity_provider if policy else None
        snapshot, decision = common.usage_snapshot_and_decision(
            provider,
            capacity_provider,
            cfg.scope,
            cfg.min_remaining,
            cfg.poll_interval,
            model=policy.model if policy else None,
            allow_fallback=policy.allow_fallback if policy else True,
        )
        # A usage-limit notice seen on a native provider screen is recorded as a local block.
        snapshot, decision = routes.apply_local_block_to_provider_decision(provider, snapshot, decision)
        decisions.append(decision)
        common.log_event(logs, "usage_snapshot", {"provider": provider, "capacity_provider": capacity_provider, "snapshot": snapshot})
        common.log_event(logs, "usage_decision", decision)
    if completed_counts is None:
        completed_counts = getattr(cfg, "completed_counts", None)
    if cfg.even_burn:
        fair_index = mixed_capacity_fair_index(
            decisions,
            cfg.providers,
            current_index,
            skipped,
            completed_counts,
            remaining_daily_capacity,
        )
        if fair_index is not None:
            return {
                "index": fair_index,
                "provider": cfg.providers[fair_index],
                "rotation_reason": "fair-rotation",
                "all_rate_limited": False,
                "decision": decisions[fair_index],
                "decisions": decisions,
            }
        balanced_index = even_burn_index(cfg, decisions, current_index, skipped)
        if balanced_index is not None:
            return {
                "index": balanced_index,
                "provider": cfg.providers[balanced_index],
                "rotation_reason": "even-burn",
                "all_rate_limited": False,
                "decision": decisions[balanced_index],
                "decisions": decisions,
            }
    if decisions[current_index].get("usable") is True and cfg.providers[current_index] not in skipped:
        return {"index": current_index, "provider": cfg.providers[current_index], "rotation_reason": "current-usable", "all_rate_limited": False, "decision": decisions[current_index], "decisions": decisions}
    for i in range(1, len(cfg.providers)):
        nxt = (current_index + i) % len(cfg.providers)
        if decisions[nxt].get("usable") is True and cfg.providers[nxt] not in skipped:
            return {"index": nxt, "provider": cfg.providers[nxt], "rotation_reason": "advanced-to-usable", "all_rate_limited": False, "decision": decisions[nxt], "decisions": decisions}

    for i in range(len(cfg.providers)):
        fallback = (current_index + i) % len(cfg.providers)
        if cfg.providers[fallback] in skipped:
            continue
        reason = decisions[fallback].get("reason")
        if reason not in ("rate-limited", "budget-exhausted", "insufficient-balance"):
            return {
                "index": fallback,
                "provider": cfg.providers[fallback],
                "rotation_reason": "advanced-to-undetermined",
                "all_rate_limited": False,
                "decision": decisions[fallback],
                "decisions": decisions,
            }

    active_decisions = [(i, decision) for i, decision in enumerate(decisions) if cfg.providers[i] not in skipped]
    blocked_reasons = {"rate-limited", "budget-exhausted", "insufficient-balance"}
    all_active_blocked = bool(active_decisions) and all(
        decision.get("reason") in blocked_reasons and isinstance(decision.get("wait_until"), int)
        for _i, decision in active_decisions
    )
    best_index = -1
    best_wait: int | None = None
    for i, decision in active_decisions:
        wait_until = decision.get("wait_until")
        if decision.get("reason") in blocked_reasons and isinstance(wait_until, int):
            if best_wait is None or wait_until < best_wait:
                best_wait = wait_until
                best_index = i
    if best_index == -1:
        for i in range(len(cfg.providers)):
            fallback = (current_index + i) % len(cfg.providers)
            if cfg.providers[fallback] not in skipped:
                best_index = fallback
                break
    if best_index == -1:
        return {"index": -1, "provider": "", "rotation_reason": "all-skipped", "all_rate_limited": False, "decision": {"usable": False, "reason": "all-skipped"}, "decisions": decisions}
    return {
        "index": best_index,
        "provider": cfg.providers[best_index],
        "rotation_reason": "all-unusable",
        "all_rate_limited": all_active_blocked and best_wait is not None,
        "decision": decisions[best_index],
        "decisions": decisions,
    }


def effective_model_for(cfg: RalphConfig, provider: str, decision: dict[str, Any], route_id: str = "") -> str:
    """The model ralph should pin for ``provider`` on this iteration.

    In route mode (``route_id`` names a resolved route policy) the route's own
    model pin is used: that is what makes two routes sharing the same launch
    provider (e.g. ``kilo``) select different underlying models (``minimax-m3``
    vs ``zai/glm-5.2``). Without this the launch command would carry no
    ``--model`` flag and the provider CLI would fall back to its configured
    default model regardless of the route.

    In legacy provider mode (no route) returns the provider policy's pinned
    model, except when fallback is allowed and the pinned model's own limit is
    exhausted — then it drops the pin (empty string) so the provider CLI picks
    an available model. A runtime credit exhaustion recorded by the scheduler
    (:func:`llm_tools.scheduler._record_model_runtime_block`) is treated the
    same way: while that model's block is active and fallback is allowed, the
    pin is dropped so the CLI does not keep launching a model the gateway has
    already rejected for insufficient prepaid credit.
    """
    if route_id and route_id in cfg.route_policies:
        route = cfg.route_policies[route_id]
        if not route.model:
            return ""
        if route.allow_fallback and decision.get("model_exhausted"):
            return ""
        return route.model
    policy = cfg.policies.get(provider)
    if policy is None or not policy.model:
        return ""
    if policy.allow_fallback and (decision.get("model_exhausted") or _model_pin_blocked(provider, policy.model)):
        return ""
    return policy.model


def _model_pin_blocked(provider: str, model: str) -> bool:
    """Whether a provider+model pin has an active runtime credit block."""
    from . import routes

    return routes.is_model_blocked(provider, model)


def prefix_fields_for_scheduler(cfg: RalphConfig, selected_model: str) -> list[str]:
    fields = [] if os.environ.get("LLM_TOOLS_RALPH_NO_TIMESTAMPS", "0") == "1" else list(cfg.prefix_fields)
    if not selected_model or "provider" not in fields or "model" in fields:
        return fields
    idx = fields.index("provider") + 1
    return [*fields[:idx], "model", *fields[idx:]]


def command_template_for(cfg: RalphConfig, provider: str) -> str:
    """The command template to launch ``provider`` with, or ``""`` for its own default.

    A template is written for specific providers (the ones the mission was
    created with, or the one its executable names). Applying it to another
    provider would run the wrong CLI under that provider's name, so a rotation
    that selects a provider outside that set launches the provider's default
    command. A template that names no provider (a test or custom script), or
    that takes the provider as a ``{provider}`` placeholder, applies to every
    provider.
    """
    if not cfg.command_template:
        return ""
    if "{provider}" in cfg.command_template:
        return cfg.command_template
    owners = set(cfg.command_template_providers)
    if not owners:
        try:
            executable = Path(shlex.split(cfg.command_template)[0]).name.lower()
        except (ValueError, IndexError):
            executable = ""
        owners = {executable} if executable in common.KNOWN_PROVIDERS else set()
    return cfg.command_template if not owners or provider in owners else ""


def scheduler_config_for(
    cfg: RalphConfig,
    selected_provider: str,
    logs: common.RunLogs,
    provider_prompt: str,
    iteration: int,
    model: str = "",
    route_id: str = "",
) -> scheduler.SchedulerConfig:
    policy = cfg.policies.get(selected_provider)
    if route_id and route_id in cfg.route_policies:
        route = cfg.route_policies[route_id]
        cap_provider = route.provider if route.capacity.policy == "provider" else (route.capacity.provider or "")
        allow_fallback = bool(route.allow_fallback)
    else:
        cap_provider = (policy.capacity_provider or "") if policy else ""
        allow_fallback = policy.allow_fallback if policy else False
    return scheduler.SchedulerConfig(
        provider=selected_provider,
        model=model,
        allow_fallback=allow_fallback,
        capacity_provider=cap_provider,
        prompt_text=provider_prompt,
        prompt_source=f"ralph-runtime:{selected_provider}",
        route_id=route_id,
        scope=cfg.scope,
        min_remaining=cfg.min_remaining,
        poll_interval=cfg.poll_interval,
        max_unavailable_wait=cfg.max_unavailable_wait,
        retry_delays=cfg.retry_delays,
        cwd=cfg.cwd,
        exec_mode=cfg.exec_mode,
        tmux_target=cfg.tmux_target,
        command_template=command_template_for(cfg, selected_provider),
        auto_confirm=cfg.auto_confirm,
        headless=cfg.headless,
        log_dir=logs.run_dir,
        # Each iteration gets its own subdir so per-iteration provider logs
        # (attempt output, status, events) are preserved instead of overwritten.
        run_dir=common.RunPath(logs.run_dir, f"iter-{iteration:03d}-{selected_provider}"),
        dry_run=cfg.dry_run,
        wake=cfg.wake,
        # Ralph owns cross-provider suspend (see suspend_machine_until); it never
        # delegates the all-blocked suspend to llm-scheduler, whose resume would
        # wake into a single configured provider instead of the rotation.
        suspend_until_ready=cfg.suspend_until_ready,
        exact_stdout=True,
        claude_stream_json=selected_provider == "claude" and not command_template_for(cfg, selected_provider),
        ralph_robin_active=True,
        ralph_robin_providers=",".join(cfg.providers),
        # Stamp every relayed provider line with the configured marker (default
        # time + provider name) so a long, quiet increment is visibly distinguishable
        # from a wedged one and the active provider is always clear. See --prefix.
        # LLM_TOOLS_RALPH_NO_TIMESTAMPS=1 forces the marker off entirely (e.g. for
        # byte-exact piping), regardless of --prefix.
        output_prefix_fields=prefix_fields_for_scheduler(cfg, model),
        output_prefix_usage_ttl=float(int(cfg.prefix_usage_interval)),
    )


def _command_could_not_execute(status_file: Path) -> bool:
    """True when the shell reported the provider command as not executable or not found."""
    try:
        return status_file.read_text(encoding="utf-8").strip() in {"126", "127"}
    except OSError:
        return False


def _attempt_exit_status(status_file: Path) -> int:
    """The exit status an attempt recorded; 1 when it cannot be read."""
    try:
        return int(status_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 1


def run_scheduler_inline(scfg: scheduler.SchedulerConfig) -> int:
    scheduler.resolve_attach_mode(scfg)
    child_logs = common.setup_run_logs(scfg.log_dir, scfg.provider or "wake", scfg.provider or "", scfg.run_dir)
    scfg.run_dir = child_logs.run_dir
    prompt, prompt_sha = common.load_prompt(scfg.prompt_text, scfg.prompt_file, child_logs)
    scfg.prompt_text = prompt
    common.log_text(child_logs, f"start provider={scfg.provider} cwd={scfg.cwd} attached={1 if scfg.attached else 0}")
    common.log_event(child_logs, "start", scheduler.safe_args_json(scfg))
    common.log_event(child_logs, "prompt", {"source": scfg.prompt_source, "sha256": prompt_sha, "prompt": prompt})
    try:
        scheduler.wait_until_usable(scfg, child_logs)
    except SystemExit as exc:
        return int(exc.code or 0)
    argv = scheduler.command_argv(scfg, child_logs, prompt)
    common.log_event(child_logs, "resolved_command", {"argv": argv})
    violation = common.command_line_limit_violation(argv)
    if violation and not scfg.dry_run:
        # exec would fail with E2BIG (exit 126) on every attempt. Refuse before
        # launching, leave the reason where the operation log is read, and skip
        # the retry schedule: the same command cannot succeed later.
        attempt_out = child_logs.run_dir / "attempt-1.out"
        common.write_private_text(attempt_out, violation + "\n")
        common.write_private_text(child_logs.run_dir / "attempt-1.status", str(common.LAUNCH_REFUSED_STATUS))
        common.log_text(child_logs, f"launch refused: {violation}")
        common.log_event(child_logs, "launch_refused", {"reason": violation, "argv_bytes": sum(len(os.fsencode(a)) for a in argv)})
        common.log_event(child_logs, "final", {"status": "launch-refused"})
        return common.LAUNCH_REFUSED_STATUS
    if scfg.dry_run:
        common.log_text(child_logs, "dry-run complete")
        common.log_event(child_logs, "final", {"status": "dry-run"})
        print("dry-run: no prompt submitted", file=sys.stderr)
        return 0
    delays = [int(x) for x in scfg.retry_delays.split(",") if x] if scfg.retry_delays else []
    attempt = 1
    result = scheduler.submit_once(scfg, child_logs, attempt, argv)
    if scfg.usage_limit is not None:
        common.log_event(child_logs, "final", {"status": "usage-limit"})
        return result  # a retry before the reset would hit the same limit; the rotation decides what runs next
    if result == 0:
        common.log_event(child_logs, "final", {"status": "success"})
        return 0
    if result == common.AUTONOMY_ABORT_STATUS:
        common.log_event(child_logs, "final", {"status": "autonomy-abort"})
        return common.AUTONOMY_ABORT_STATUS
    if result == common.OPERATOR_DECLINED_STATUS:
        common.log_event(child_logs, "final", {"status": "operator-declined"})
        return common.OPERATOR_DECLINED_STATUS
    for delay in delays:
        if _command_could_not_execute(child_logs.run_dir / f"attempt-{attempt}.status"):
            break  # exit 126/127: the command itself cannot run, so a retry fails identically
        common.log_event(child_logs, "retry", {"after_attempt": attempt, "delay": delay})
        retry_at = common.now_epoch() + delay
        if scfg.on_retry_wait is not None:
            scfg.on_retry_wait(_attempt_exit_status(child_logs.run_dir / f"attempt-{attempt}.status"), attempt, delay, retry_at)
        if not scheduler._sleep_interruptibly(scfg, retry_at):
            return 143
        attempt += 1
        result = scheduler.submit_once(scfg, child_logs, attempt, argv)
        if scfg.usage_limit is not None:
            common.log_event(child_logs, "final", {"status": "usage-limit"})
            return result
        if result == 0:
            common.log_event(child_logs, "final", {"status": "success"})
            return 0
        if result == common.AUTONOMY_ABORT_STATUS:
            common.log_event(child_logs, "final", {"status": "autonomy-abort"})
            return common.AUTONOMY_ABORT_STATUS
        if result == common.OPERATOR_DECLINED_STATUS:
            common.log_event(child_logs, "final", {"status": "operator-declined"})
            return common.OPERATOR_DECLINED_STATUS
    common.log_event(child_logs, "final", {"status": "failed"})
    return 1


def soonest_wait_until(selection: dict[str, Any], env: dict[str, str] | None = None) -> int | None:
    """Earliest future reset epoch across the providers in this selection."""
    decisions = selection.get("decisions")
    if not isinstance(decisions, list):
        return None
    now = common.now_epoch(env)
    waits = [
        int(d["wait_until"])
        for d in decisions
        if isinstance(d, dict) and isinstance(d.get("wait_until"), int) and int(d["wait_until"]) > now
    ]
    return min(waits) if waits else None


def suspend_until_available(
    cfg: RalphConfig,
    logs: common.RunLogs,
    selection: dict[str, Any],
    start_monotonic: float,
    max_duration: int,
    reason: str,
    should_interrupt: Any | None = None,
    *,
    state: "SuspendState | None" = None,
    suspend_allowed: Any | None = None,
    suspend_event: Any | None = None,
    suspend_plan: Any | None = None,
    refresh_selection: Any | None = None,
) -> bool:
    """Wait for a blocked provider to free up instead of giving up.

    A known future recovery time goes through :func:`suspend_machine_until`, the
    same central path the all-rate-limited branch uses, with the same safety,
    interrupt, event and wake-plan callbacks: the wake is armed before the
    machine sleeps, and the awake fallbacks keep their recorded reasons. With no
    known recovery time, or no suspend state to track churn, this is an explicit
    awake wait for one poll interval that logs why. It never reports a suspend
    that did not happen.

    ``refresh_selection`` re-reads capacity. It is used when ``selection`` was
    taken before a provider launch (every reason except ``all-providers-skipped``),
    because the failed run may have exhausted capacity since then.

    Returns True when the loop should retry, or False when the time budget is
    exhausted.
    """
    if callable(refresh_selection) and reason != "all-providers-skipped":
        try:
            selection = refresh_selection()
            common.log_event(logs, "all_blocked_refresh", {"reason": reason, "recovery_known": soonest_wait_until(selection) is not None})
        except Exception as exc:  # a failed re-read must not strand the loop; keep the earlier view
            common.log_event(logs, "all_blocked_refresh_failed", {"reason": reason, "error": type(exc).__name__})
    target = soonest_wait_until(selection)
    now = common.now_epoch()
    if target is not None and state is not None:
        common.log_event(logs, "all_blocked_suspend_request", {"reason": reason, "target_epoch": target})
        return suspend_machine_until(
            cfg, logs, target, start_monotonic, max_duration, state,
            should_interrupt, suspend_allowed, suspend_event, suspend_plan,
        )
    if target is not None:
        wait_until = target
        reason_code = "no-suspend-state"
        wait_msg = f"until {common.format_local_epoch(target)} (epoch {target})"
    else:
        wait_until = now + int(cfg.poll_interval)
        reason_code = "unknown-recovery-time"
        wait_msg = f"{int(cfg.poll_interval)}s before retrying (recovery time unknown)"
    if max_duration:
        remaining = max_duration - (monotonic() - start_monotonic)
        if remaining <= 0:
            return False
        wait_until = min(wait_until, now + int(remaining))
    common.log_event(logs, "all_blocked_wait", {
        "reason": reason, "reason_code": reason_code, "wait_seconds": max(0, wait_until - now),
        "wait_until": wait_until, "awake_for_control": callable(should_interrupt),
    })
    status_line(f"all configured providers blocked ({reason}); waiting awake {wait_msg}", level="warn")
    # Wall-clock poll so the wait still ends on time if the machine is suspended
    # (e.g. a closed lid) while we idle -- time.sleep alone freezes across that.
    if callable(should_interrupt):
        wait_until_epoch(wait_until, should_interrupt)
    else:
        wait_until_epoch(wait_until)
    return True


@dataclass
class SuspendState:
    """Machine-suspend churn tracking for one ralph-robin run.

    Flaky suspend/resume hardware must not be hit repeatedly while nobody is
    watching: once a wake comes back unreliable (or the backend cannot arm a
    wake at all) we stop suspending and wait awake for the rest of the run --
    staying on is always safe, hanging is not.
    """
    suspends: int = 0
    last_resume_monotonic: float | None = None
    disabled: bool = False
    disabled_reason: str = ""


def min_awake_seconds() -> int:
    raw = os.environ.get("LLM_RALPH_MIN_AWAKE_SECONDS", "60") or "60"
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return 60


def max_suspends_per_run() -> int:
    raw = os.environ.get("LLM_RALPH_MAX_SUSPENDS", "0") or "0"
    try:
        return max(0, int(float(raw)))  # 0 == unlimited
    except ValueError:
        return 0


def suspend_block_reason(state: SuspendState) -> str:
    """Why we should wait awake instead of suspending right now (empty = suspend)."""
    if state.disabled:
        return state.disabled_reason or "suspend-disabled"
    cap = max_suspends_per_run()
    if cap and state.suspends >= cap:
        return f"max-suspends-reached({cap})"
    min_awake = min_awake_seconds()
    if state.last_resume_monotonic is not None and min_awake:
        awake = monotonic() - state.last_resume_monotonic
        if awake < min_awake:
            return f"min-awake({int(awake)}s<{min_awake}s)"
    machine = common.seconds_since_resume()  # the suspend may have been another controller's
    if machine is not None and machine < min_awake:
        return f"min-awake({machine}s<{min_awake}s)"
    return ""


def suspend_machine_until(
    cfg: RalphConfig,
    logs: common.RunLogs,
    target_epoch: int,
    start_monotonic: float,
    max_duration: int,
    state: SuspendState,
    should_interrupt: Any | None = None,
    suspend_allowed: Any | None = None,
    suspend_event: Any | None = None,
    suspend_plan: Any | None = None,
) -> bool:
    """Wait out the earliest provider renewal, suspending the machine when it is
    safe to and waiting awake otherwise.

    Ralph owns this cross-provider sleep: when every provider is rate-limited it
    sleeps the whole machine via a verified RTC wake (see
    :func:`common.suspend_with_wake`) and, on resume, continues its rotation. It
    falls back to an in-process wall-clock wait whenever suspend is unavailable,
    churn caps say "stay awake", or a previous wake proved unreliable. Returns
    True when the loop should continue, or False when --max-duration is spent.
    """
    now = common.now_epoch()
    wait_s: float = max(0, target_epoch - now)
    if max_duration:
        remaining = max_duration - (monotonic() - start_monotonic)
        if remaining <= 0:
            return False
        if wait_s > remaining:
            wait_s = remaining
            target_epoch = now + int(remaining)
    common.log_event(logs, "suspend_until_renewal", {"target_epoch": target_epoch, "wait_seconds": int(wait_s)})

    def record_decision(branch: str, reason_code: str, reason: str = "") -> None:
        if callable(suspend_event):
            suspend_event("suspend-decision", {
                "branch": branch,
                "reason_code": reason_code,
                "reason": reason[:256],
                "target_epoch": target_epoch,
                **common.diagnostic_clock_fields(),
            })

    if callable(should_interrupt):
        if should_interrupt():
            record_decision("awake", "operator-boundary")
            return True
        if not callable(suspend_allowed) or not suspend_allowed():
            # Bridge operator requests are polled through the owning controller.
            # Keep the default awake wait responsive; opted-in missions may sleep
            # only after their Bridge hook confirms there is no active operation.
            owner = getattr(suspend_allowed, "__self__", None)
            reason = str(getattr(owner, "_suspend_block_reason", "mission-policy-or-safety"))
            record_decision("awake", "bridge-suspend-not-eligible", reason)
            common.log_event(logs, "bridge_wait_awake", {"target_epoch": target_epoch, "reason": reason})
            wait_until_epoch(target_epoch, should_interrupt)
            return True

    block = suspend_block_reason(state)
    if block:
        record_decision("awake", "suspend-churn-guard", block)
        status_line(
            f"all providers rate-limited; staying awake ({block}) until earliest renewal {common.format_local_epoch(target_epoch)}",
            level="warn",
        )
        common.log_event(logs, "suspend_deferred_awake", {"reason": block, "target_epoch": target_epoch})
        if callable(should_interrupt):
            wait_until_epoch(target_epoch, should_interrupt)
        else:
            wait_until_epoch(target_epoch)
        return True

    status_line(
        f"all providers rate-limited; suspending until earliest renewal {common.format_local_epoch(target_epoch)} (epoch {target_epoch})",
        level="warn",
    )
    wake_arm: common.WakeArm | None = None
    if callable(suspend_plan):
        planned = suspend_plan(target_epoch)
        if isinstance(planned, tuple) and len(planned) == 2 and isinstance(planned[0], int) and isinstance(planned[1], common.WakeArm):
            target_epoch, wake_arm = planned
        else:
            record_decision("awake", "shared-wake-unavailable", "wake request did not produce the earliest verified shared target")
            common.log_event(logs, "suspend_fallback_awake", {"reason": "shared-wake-unavailable", "target_epoch": target_epoch})
            wait_until_epoch(target_epoch, should_interrupt)
            return True
    cycle_id = f"ralph-robin-{target_epoch}-{int(time.time() * 1000)}-{os.getpid()}"
    cycle_data = {
        "cycle_id": cycle_id,
        "wake_owner": getattr(getattr(suspend_allowed, "__self__", None), "mission_id", None),
        "wake_plan_id": f"{getattr(getattr(suspend_allowed, '__self__', None), 'mission_id', 'ralph-robin')}:{target_epoch}",
        "target_epoch": target_epoch,
        "wake_armed": bool(wake_arm and wake_arm.armed),
        "wake_method": wake_arm.method if wake_arm else "",
        "wake_unit": wake_arm.unit if wake_arm else "",
        "wake_confirmed": bool(wake_arm and wake_arm.confirmed),
        "wake_result": (
            "retained-prior" if wake_arm and "retained prior" in wake_arm.detail
            else "armed" if wake_arm and wake_arm.armed
            else "unavailable" if wake_arm else "not-provided"
        ),
        **common.diagnostic_clock_fields(),
    }
    if callable(suspend_event):
        record_decision("suspend", "wake-armed-and-safety-clear")
        suspend_event("suspend-intent", cycle_data)

    def recheck_suspend_safety() -> str:
        if callable(suspend_allowed) and not suspend_allowed():
            return "Bridge suspend eligibility changed before sleep"
        return suspend_block_reason(state)

    outcome = common.suspend_with_wake(
        target_epoch, who="ralph-robin", logs=logs, watchdog=cfg.watchdog,
        cycle_id=cycle_id, wake_arm=wake_arm,
        pre_suspend_check=recheck_suspend_safety,
        should_interrupt=should_interrupt if callable(should_interrupt) else None,
    )
    outcome_data = {
        **cycle_data,
        "woke_epoch": outcome.woke_epoch,
        "drift_seconds": outcome.drift_seconds,
        "reliable": outcome.reliable,
        "method": outcome.method,
        "reason": outcome.reason,
        "suspended": outcome.suspended,
        "actual_sleep": outcome.sleep_observed,
        "simulated": outcome.reason == "simulated",
        "wake_armed": bool(wake_arm and wake_arm.armed) if wake_arm else outcome.suspended,
        "wake_method": wake_arm.method if wake_arm else outcome.method,
        "wake_confirmed": bool(wake_arm and wake_arm.confirmed) if wake_arm else None,
        **common.diagnostic_clock_fields(),
    }
    if callable(suspend_event):
        suspend_event("suspend-outcome", outcome_data)
    if outcome.suspended:
        state.suspends += 1
        state.last_resume_monotonic = monotonic()
        if callable(suspend_event):
            suspend_event("suspend-work-resumed", outcome_data)
        if not outcome.reliable:
            state.disabled = True
            state.disabled_reason = f"unreliable-wake(drift={outcome.drift_seconds}s)"
            status_line("wake came back unreliable; staying awake for the rest of this run", level="warn")
            common.log_event(logs, "suspend_unreliable", {"drift_seconds": outcome.drift_seconds, "method": outcome.method})
    else:
        # Never sleep with no guaranteed wake: fall back to an awake wait. If the
        # backend simply cannot arm a wake here, disable further suspends too.
        record_decision("awake", outcome.reason, outcome.detail)
        common.log_event(logs, "suspend_fallback_awake", {"reason": outcome.reason, "detail": outcome.detail[:256], "cycle_id": cycle_id})
        if outcome.reason in ("arm-failed", "missing-backend"):
            state.disabled = True
            state.disabled_reason = outcome.reason
        wait_until_epoch(target_epoch, should_interrupt)
    return True


def guard_against_auto_suspend(cfg: RalphConfig, logs: common.RunLogs) -> common.IdleSuspendInhibitor:
    """Hold an OS idle inhibitor for the whole run so a desktop idle timer (KDE
    PowerDevil, GNOME, logind ``IdleAction``) cannot suspend the machine out from
    under an active session with no wake armed. An ``idle`` inhibitor still lets
    ralph's own deliberate ``systemctl suspend`` through, so it keeps full control
    of when the box actually sleeps. Warns when the inhibitor cannot be taken."""
    inhibitor = common.IdleSuspendInhibitor("ralph-robin", "autonomous ralph-robin session in progress", os.environ)
    if cfg.dry_run:
        return inhibitor
    acquired = inhibitor.acquire()
    common.log_event(logs, "idle_inhibit", {"acquired": acquired, "backend": common.power_backend()})
    if acquired:
        status_line("holding OS idle inhibitor; auto-suspend deferred while working", level="dim")
    elif os.environ.get("LLM_TOOLS_NO_INHIBIT", "0") != "1":
        status_line(
            "could not inhibit OS auto-suspend (no systemd-inhibit); a desktop idle "
            "auto-suspend could interrupt this run mid-work -- extend or disable it for long sessions",
            level="warn",
        )
    return inhibitor


def report_prior_suspend_failures(logs: common.RunLogs) -> None:
    """Surface a suspend cycle after which the machine never resumed -- a start in
    the ledger followed by a different boot ID, the fingerprint of a wake that
    wedged the machine. A start with no resume record from this boot only means the
    waiting process ended after a normal resume; that is closed in the ledger
    without a warning (``common.reconcile_suspend_ledger``)."""
    ledger = common.suspend_ledger_path()
    report = common.reconcile_suspend_ledger(ledger)
    if report.recovered:
        common.log_event(logs, "suspend_cycles_recovered", {"count": len(report.recovered), "cycles": [str(c.get("cycle_id")) for c in report.recovered[-5:]]})
    if report.wedged or report.unverified:
        common.log_event(logs, "prior_suspend_failures", {
            "count": len(report.wedged), "cycles": report.wedged[-5:], "unverified": len(report.unverified),
        })
    for level, text in common.suspend_ledger_messages(report, ledger):
        status_line(text, level=level)


def main(argv: list[str] | None = None, *, bridge_hooks: Any | None = None) -> int:
    common.migrate_legacy_cache_dirs()
    cfg = parse_args(list(sys.argv[1:] if argv is None else argv))
    conf = apply_config(cfg)
    validate_args(cfg)
    resolve_policies(cfg, conf)
    logs = common.setup_run_logs(cfg.log_dir, "ralph-robin")
    prompt, prompt_sha = common.load_prompt(cfg.prompt_text, cfg.prompt_file, logs)
    cfg.prompt_text = prompt
    common.log_text(logs, f"start providers={cfg.providers_spec} cwd={cfg.cwd}")
    common.log_text(logs, f"run directory: {logs.run_dir}")
    common.log_event(logs, "start", safe_args_json(cfg))
    common.log_event(logs, "prompt", {"source": cfg.prompt_source, "sha256": prompt_sha, "prompt": prompt})
    current_index = current_index_from_state(cfg)
    completed_counts = completed_counts_from_state(cfg)
    cfg.completed_counts = completed_counts
    status_line(f"logs: {logs.run_dir}", level="dim")
    suspend_state = SuspendState()
    report_prior_suspend_failures(logs)
    # Held for the whole run; the pipe-backed lock auto-releases on process exit.
    inhibitor = guard_against_auto_suspend(cfg, logs)
    _ = inhibitor  # keep referenced so the inhibitor is not dropped mid-run
    skipped: set[str] = set()
    max_iterations = int(cfg.max_iterations)
    max_duration = parse_duration(cfg.max_duration) or 0
    min_iteration_seconds = int(cfg.min_iteration_seconds)
    start_monotonic = monotonic()
    completed = 0
    fast_streak = 0
    hard_fail_streak = 0
    # Awake time in which every launch ended at a limit with unknown usage; Bridge keeps it with the mission.
    unknown_limit_seconds = float(getattr(bridge_hooks, "unknown_limit_seconds", lambda: 0.0)())
    unknown_limit_mark: float | None = None
    save_unknown_limit = getattr(bridge_hooks, "save_unknown_limit_seconds", lambda _seconds: None)
    limit_waited: set[str] = set()  # entries whose next launch has already waited for an unknown limit
    iteration = 0
    backoff = common.FailureBackoff(common.failure_backoff_policy(toolconfig.merged_tool_config(conf, "ralph")))

    def wait_for_failure_backoff(selection: dict[str, Any], release: int) -> bool:
        """Wait, interruptibly, until the earliest failed provider or route may launch again.

        Returns False when the time budget ends first. An operator stop or pause
        ends the wait early; the next pass of the loop then handles it.
        """
        now = common.now_epoch()
        wait_until = release
        if max_duration:
            remaining = max_duration - (monotonic() - start_monotonic)
            if remaining <= 0:
                return False
            wait_until = min(wait_until, now + int(remaining))
        common.log_event(logs, "failure_backoff_wait", {"wait_seconds": max(0, wait_until - now), "wait_until": wait_until, "blocked": sorted(backoff.blocked(now))})
        status_line(f"waiting {max(0, wait_until - now)}s before launching a failed provider again", level="warn")
        observe_wait = getattr(bridge_hooks, "on_wait", None) if bridge_hooks is not None else None
        if callable(observe_wait):
            observe_wait({**selection, "rotation_reason": "failure-backoff", "all_rate_limited": False, "decision": {"usable": False, "reason": "failure-backoff"}}, release)
        wait_until_epoch(wait_until, bridge_wait_interrupted if bridge_hooks is not None else None)
        return True

    def record_backoff(key: str) -> None:
        delay = backoff.record_failure(key, common.now_epoch())
        common.log_event(logs, "failure_backoff", {"key": key, "consecutive_failures": backoff.failures.get(key, 0), "delay_seconds": delay})

    def backoff_only_wait(key: str, *, failed: bool = True) -> bool:
        """True when failure backoff, not a capacity limit, is what the rotation waits for.

        A re-read of capacity that shows the failed provider unusable, or any
        known reset, means the failure was a rate limit: its backoff is cleared
        and the existing capacity wait applies. ``failed`` is False when this run
        of ``key`` recorded no failure, so an older entry does not count.
        """
        if not (failed and key in backoff.not_before) and not backoff.blocked(common.now_epoch()):
            return False  # no delay applies; a delay that has already expired still counts as a failure backoff
        try:
            fresh = refresh_blocked_selection()
        except Exception:  # a failed re-read keeps the existing wait path
            return False
        decision = fresh.get("decision") if isinstance(fresh.get("decision"), dict) else {}
        limited = (
            int(fresh.get("index", -1)) == -1
            or bool(fresh.get("all_rate_limited"))
            or soonest_wait_until(fresh) is not None
            or decision.get("usable") is False
        )
        if limited:
            backoff.record_success(key)
            return False
        return True

    def out_of_time() -> bool:
        return bool(max_duration) and (monotonic() - start_monotonic) >= max_duration

    def stop_timed_out() -> int:
        # Stopping on the time budget is success when we made progress, but an
        # autonomy-abort when every provider stayed blocked the whole time.
        code = 0 if completed else common.AUTONOMY_ABORT_STATUS
        common.log_event(logs, "final", {"status": "success" if completed else "autonomy-abort", "completed": completed, "reason": "max-duration"})
        status_line(f"reached max duration after {completed} iteration(s); stopping", level="ok" if completed else "warn")
        return code

    def bridge_wait_interrupted() -> bool:
        callback = getattr(bridge_hooks, "wait_interrupted", None) if bridge_hooks is not None else None
        return bool(callback()) if callable(callback) else False

    def bridge_suspend_allowed() -> bool:
        callback = getattr(bridge_hooks, "suspend_allowed", None) if bridge_hooks is not None else None
        return bool(callback()) if callable(callback) else False

    def suspend_kwargs() -> dict[str, Any]:
        return {
            "state": suspend_state,
            "suspend_allowed": bridge_suspend_allowed if bridge_hooks is not None else None,
            "suspend_event": getattr(bridge_hooks, "on_suspend_event", None) if bridge_hooks is not None else None,
            "suspend_plan": getattr(bridge_hooks, "prepare_suspend", None) if bridge_hooks is not None else None,
            "refresh_selection": refresh_blocked_selection,
        }

    def refresh_blocked_selection() -> dict[str, Any]:
        """Re-read capacity after a failed run: the pre-launch view is stale."""
        fresh = select_provider(cfg, logs, current_index, set())
        common.log_event(logs, "selection", {**fresh, "skipped": [], "refreshed_after": "provider-failure"})
        observe_wait = getattr(bridge_hooks, "on_wait", None) if bridge_hooks is not None else None
        if callable(observe_wait):
            observe_wait(fresh, soonest_wait_until(fresh))
        return fresh

    while True:
        if out_of_time():
            return stop_timed_out()
        bridge_context: dict[str, Any] | None = None
        iteration_prompt = prompt
        if bridge_hooks is not None:
            bridge_context = bridge_hooks.before_iteration()
            action = str(bridge_context.get("action", "run"))
            if action == "stop":
                code = int(bridge_context.get("exit_code", 0))
                common.log_event(logs, "bridge_stop", {"reason": bridge_context.get("reason", "operator stop"), "exit_code": code})
                common.log_event(logs, "final", {"status": "stopped", "completed": completed})
                return code
            if action == "wait":
                continue
            if action != "run" or not isinstance(bridge_context.get("prompt"), str):
                raise ValueError("Bridge before_iteration must return run, wait, or stop with a prompt for run")
            iteration_prompt = str(bridge_context["prompt"])
            pending_rotation = getattr(bridge_hooks, "rotation_update", lambda: None)()
            if pending_rotation:
                rotation_error = reload_rotation(cfg, *pending_rotation)
                if not rotation_error:
                    current_index = 0
                    skipped = set()
                    completed_counts.clear()
                    completed_counts.update({key: 0 for key in rotation_keys(cfg)})
                    common.log_event(logs, "rotation", {"providers_spec": cfg.providers_spec, "routes_spec": cfg.routes_spec})
                getattr(bridge_hooks, "rotation_applied", lambda *_args: None)(pending_rotation, rotation_error)
        common.log_event(logs, "state", {"state_file": str(cfg.state_file), "current_index": current_index, "completed_counts": completed_counts})
        backed_off = backoff.blocked(common.now_epoch())
        selection = select_provider(cfg, logs, current_index, skipped | backed_off if backed_off else skipped)
        if bridge_hooks is not None:
            apply_handoff = getattr(bridge_hooks, "apply_handoff_preference", None)
            if callable(apply_handoff):
                selection = apply_handoff(selection)
            busy = getattr(bridge_hooks, "busy_providers", lambda _selection: set())(selection)
            if busy:
                rest = select_provider(cfg, logs, current_index, skipped | backed_off | busy)
                if (rest.get("decision") or {}).get("usable") is not True:
                    now = common.now_epoch()
                    bridge_hooks.wait_for_busy_provider(selection, busy, min(soonest_wait_until(rest) or now + int(cfg.poll_interval), now + int(cfg.poll_interval)))
                    skipped = set()
                    continue
                selection = rest
        common.log_event(logs, "selection", {**selection, "skipped": sorted(skipped)})
        if bridge_hooks is not None:
            observe_selection = getattr(bridge_hooks, "on_selection", None)
            if callable(observe_selection):
                observe_selection(selection)
        selected_index = int(selection.get("index", -1))
        selected_provider = str(selection.get("provider", ""))
        if selected_index == -1 or not selected_provider:
            # Every provider is blocked. Do not stop: wait for one to free up.
            if backed_off - backoff.blocked(common.now_epoch()):
                skipped = set()  # a backoff ended while the selection ran: select again at once
                continue
            release = backoff.earliest_release(backed_off, common.now_epoch())
            if release is not None:
                # Failure backoff alone exhausts the rotation: wait for the
                # earliest failed provider to become eligible again.
                if not wait_for_failure_backoff(selection, release):
                    return stop_timed_out()
                skipped = set()
                continue
            if bridge_hooks is not None:
                observe_wait = getattr(bridge_hooks, "on_wait", None)
                if callable(observe_wait):
                    observe_wait(selection, soonest_wait_until(selection))
            if not suspend_until_available(cfg, logs, selection, start_monotonic, max_duration, "all-providers-skipped", bridge_wait_interrupted if bridge_hooks is not None else None, **suspend_kwargs()):
                return stop_timed_out()
            skipped = set()
            continue
        reason = str(selection.get("rotation_reason"))
        all_rate_limited = bool(selection.get("all_rate_limited"))
        selected_route_id = ""
        if isinstance(selection, dict):
            rid = selection.get("route")
            if isinstance(rid, str) and rid:
                selected_route_id = rid
        selected_model = effective_model_for(cfg, selected_provider, selection.get("decision") or {}, route_id=selected_route_id)
        provider_label = f"{selected_provider}[{selected_model}]" if selected_model else selected_provider
        if selected_route_id and selected_route_id != selected_provider:
            provider_label = f"{selected_route_id} ({provider_label})"
        common.log_text(logs, f"selected route={selected_route_id or '-'} provider={selected_provider} model={selected_model or '-'} reason={reason} all_rate_limited={str(all_rate_limited).lower()}")
        print_usage_summary(selection)
        level = "warn" if all_rate_limited else "ok"
        status_line(f"selected {provider_label} ({reason})", level=level)
        if all_rate_limited:
            # Every provider is rate-limited. Ralph owns the suspend: sleep the
            # machine until the EARLIEST window renews across the rotation, then
            # resume this loop and re-evaluate which provider to use. Do not run a
            # provider or count this as an increment.
            target = soonest_wait_until(selection) or (common.now_epoch() + int(cfg.poll_interval))
            if bridge_hooks is not None:
                observe_wait = getattr(bridge_hooks, "on_wait", None)
                if callable(observe_wait):
                    observe_wait(selection, target)
            save_state(cfg, selected_index, selected_provider, completed_counts)
            if cfg.dry_run:
                common.log_event(logs, "final", {"status": "dry-run"})
                print("dry-run: no prompt submitted", file=sys.stderr)
                return 0
            if not suspend_machine_until(
                cfg, logs, target, start_monotonic, max_duration, suspend_state,
                bridge_wait_interrupted if bridge_hooks is not None else None,
                bridge_suspend_allowed if bridge_hooks is not None else None,
                getattr(bridge_hooks, "on_suspend_event", None) if bridge_hooks is not None else None,
                getattr(bridge_hooks, "prepare_suspend", None) if bridge_hooks is not None else None,
            ):
                return stop_timed_out()
            skipped = set()
            continue
        save_state(cfg, selected_index, selected_provider, completed_counts)
        if cfg.dry_run:
            common.log_event(logs, "final", {"status": "dry-run"})
            print("dry-run: no prompt submitted", file=sys.stderr)
            return 0
        provider_prompt = provider_prompt_for(cfg, selected_provider, selection, iteration_prompt)
        iteration += 1
        selected_route_id = str(selection.get("route") or "")
        scfg = scheduler_config_for(cfg, selected_provider, logs, provider_prompt, iteration, model=selected_model, route_id=selected_route_id)
        launch_key = selected_route_id or selected_provider
        scfg.unavailable_wait_done = launch_key in limit_waited
        if bridge_hooks is not None and bridge_context is not None:
            if bridge_hooks.before_launch(bridge_context, selection, scfg, iteration) is False:
                continue
        common.log_event(logs, "scheduler_command", {"argv": ["llm-scheduler", "--provider", selected_provider, *(["--model", selected_model] if selected_model else [])], "iteration": iteration, "run_dir": str(scfg.run_dir)})
        iter_start = monotonic()
        status = run_scheduler_inline(scfg)
        iter_seconds = monotonic() - iter_start
        if bridge_hooks is not None and bridge_context is not None:
            bridge_hooks.after_iteration(bridge_context, selection, scfg, iteration, status, iter_seconds)
        common.log_event(logs, "scheduler_result", {"status": status, "seconds": round(iter_seconds, 3)})
        limit = scfg.usage_limit
        if limit is not None and limit.usage == "unknown" and not limit.is_failure:
            limit_waited.add(launch_key)
            unknown_limit_seconds += monotonic() - unknown_limit_mark if unknown_limit_mark is not None else 0.0
            unknown_limit_mark = monotonic()  # stands still while the machine sleeps
            save_unknown_limit(unknown_limit_seconds)
            if unknown_limit_seconds >= UNKNOWN_LIMIT_SECONDS:
                text = f"no launch got further for 24 hours: {limit.why}"
                common.log_event(logs, "usage_limit_unresolved", {"provider": selected_provider, "index": selected_index})
                print(f"error: {text}", file=sys.stderr)
                hold = getattr(bridge_hooks, "hold_at_limit", None)
                if hold is None:
                    common.log_event(logs, "final", {"status": "failed", "reason": "usage-limit-unresolved"})
                    return 1
                hold(text)
                unknown_limit_seconds, unknown_limit_mark, skipped = 0.0, None, set()
                save_unknown_limit(0.0)
                continue
        else:
            limit_waited.discard(launch_key)
            if unknown_limit_seconds:
                save_unknown_limit(0.0)
            unknown_limit_seconds, unknown_limit_mark = 0.0, None
        if status == 0:
            completed += 1
            hard_fail_streak = 0
            backoff.record_success(selected_route_id if selected_route_id else selected_provider)
            completed_key = selected_route_id if selected_route_id else selected_provider
            if completed_key:
                completed_counts[completed_key] = _count_for(completed_counts, completed_key) + 1
                cfg.completed_counts = completed_counts
                save_state(cfg, selected_index, selected_provider, completed_counts)
            common.log_event(logs, "iteration_complete", {"provider": selected_provider, "index": selected_index, "completed": completed, "seconds": round(iter_seconds, 3)})
            if max_iterations and completed >= max_iterations:
                common.log_event(logs, "final", {"status": "success", "completed": completed})
                status_line(f"completed {completed} iteration(s); stopping (--max-iterations)", level="ok")
                return 0
            # Tight-loop guard: a real increment takes time. If the provider keeps
            # "succeeding" instantly it is not doing work; pace the loop and abort
            # a sustained instant-success streak so the orchestrator stays in
            # control instead of spinning and burning quota.
            if min_iteration_seconds > 0 and iter_seconds < min_iteration_seconds:
                fast_streak += 1
                if fast_streak >= FAST_SUCCESS_ABORT_STREAK:
                    common.log_event(logs, "final", {"status": "autonomy-abort", "reason": "fast-success-loop", "completed": completed, "streak": fast_streak})
                    status_line(f"{selected_provider} returned success in under {min_iteration_seconds}s {fast_streak} times running; aborting to stay in control", level="error")
                    return common.AUTONOMY_ABORT_STATUS
                sleep_seconds(min_iteration_seconds - iter_seconds)
            else:
                fast_streak = 0
            status_line(f"{selected_provider} finished increment {completed}; re-selecting provider", level="ok")
            # Persistent Ralph loop: hand back, re-evaluate usage, and continue.
            # Stay anchored on the provider that just ran so even-burn keeps it
            # while it remains the best choice, and current-until-exhausted keeps
            # using it until a limit is hit.
            current_index = selected_index
            skipped = set()
            continue
        if status == common.OPERATOR_DECLINED_STATUS:
            common.log_event(logs, "provider_operator_declined", {"provider": selected_provider, "index": selected_index})
            if bridge_hooks is None:
                # Starting the provider again would only show the same prompt.
                status_line(f"{selected_provider} was not allowed to trust this folder; stopping", level="error")
                common.log_event(logs, "final", {"status": "operator-declined", "provider": selected_provider})
                return status
            # Bridge holds the task and shows what the operator has to do; nothing
            # is launched until the task is released.
            status_line(f"{selected_provider} was not allowed to trust this folder; waiting for the operator", level="warn")
            sleep_seconds(0.5)
            continue
        if status == common.LAUNCH_REFUSED_STATUS:
            # The command cannot be executed as built, whichever provider runs
            # it. Without a controller to pick the next task, stop with the
            # reason; a Bridge controller has already failed the task.
            common.log_event(logs, "provider_launch_refused", {"provider": selected_provider, "index": selected_index})
            status_line(f"{selected_provider} launch refused: the command line is too large", level="error")
            if bridge_hooks is None:
                common.log_event(logs, "final", {"status": "launch-refused"})
                return status
            continue
        # A limit that the usage does not contradict is no fault of the provider; any other exit counts as a failure.
        limited = limit is not None and not limit.is_failure
        if limited or (status == common.AUTONOMY_ABORT_STATUS and limit is None):
            if limited:
                # A usage limit is not a provider fault: no failure backoff and no failure streak. The
                # recorded block keeps the provider out of the rotation until its reset.
                common.log_event(logs, "provider_usage_limit", {"provider": selected_provider, "index": selected_index})
                status_line(f"{selected_provider} reached its usage limit; re-evaluating rotation", level="warn")
            else:
                common.log_text(logs, f"scheduler autonomy-abort for provider={selected_provider}; re-evaluating rotation")
                common.log_event(logs, "provider_autonomy_abort", {"provider": selected_provider, "index": selected_index})
                status_line(f"{selected_provider} blocked autonomously; re-evaluating rotation", level="warn")
                record_backoff(selected_route_id if selected_route_id else selected_provider)
            # In route mode skipped tracks route ids; in provider mode, provider names.
            skipped.add(selected_route_id if selected_route_id else selected_provider)
            rotation_size = len(cfg.routes) if cfg.routes else len(cfg.providers)
            if len(skipped) >= rotation_size:
                # All providers aborted this pass. Do not stop: wait and retry.
                if backoff_only_wait(selected_route_id if selected_route_id else selected_provider, failed=not limited):
                    skipped = set()
                    continue
                if not suspend_until_available(cfg, logs, selection, start_monotonic, max_duration, "all-providers-autonomy-abort", bridge_wait_interrupted if bridge_hooks is not None else None, **suspend_kwargs()):
                    return stop_timed_out()
                skipped = set()
                continue
            current_index = (selected_index + 1) % max(rotation_size, 1)
            continue
        # A non-zero, non-abort exit is a hard provider failure (crash, broken
        # CLI, exhausted submission retries). For a persistent loop this must not
        # terminate the whole run: rotate to the next provider exactly like an
        # autonomy abort. Only a sustained failure streak with no successful
        # increment in between — a permanently broken setup — is fatal.
        hard_fail_streak += 1
        common.log_text(logs, f"scheduler hard failure for provider={selected_provider} exit={status} streak={hard_fail_streak}; re-evaluating rotation")
        common.log_event(logs, "provider_failed", {"provider": selected_provider, "index": selected_index, "exit_code": status, "streak": hard_fail_streak})
        status_line(f"{selected_provider} failed (exit {status}); re-evaluating rotation", level="error")
        if hard_fail_streak >= (getattr(bridge_hooks, "hard_fail_limit", 0) or HARD_FAIL_ABORT_STREAK):
            common.log_event(logs, "final", {"status": "failed", "exit_code": status, "reason": "hard-fail-streak", "streak": hard_fail_streak})
            status_line(f"{hard_fail_streak} provider failures in a row with no progress; stopping", level="error")
            if limit is not None:
                print(f"error: {limit.why}; stopped after {hard_fail_streak} failures in a row", file=sys.stderr)
            return status
        skipped.add(selected_route_id if selected_route_id else selected_provider)
        record_backoff(selected_route_id if selected_route_id else selected_provider)
        rotation_size = len(cfg.routes) if cfg.routes else len(cfg.providers)
        if len(skipped) >= rotation_size:
            # Every provider hard-failed this pass. Do not stop: wait and retry.
            if backoff_only_wait(selected_route_id if selected_route_id else selected_provider):
                skipped = set()
                continue
            if not suspend_until_available(cfg, logs, selection, start_monotonic, max_duration, "all-providers-failed", bridge_wait_interrupted if bridge_hooks is not None else None, **suspend_kwargs()):
                return stop_timed_out()
            skipped = set()
            continue
        current_index = (selected_index + 1) % max(rotation_size, 1)
        continue


if __name__ == "__main__":
    raise SystemExit(main())
