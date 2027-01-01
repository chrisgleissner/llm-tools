"""Recognize a native provider's usage-limit notice in the text of its station screen.

A native Claude Code or Codex session that runs out of quota keeps its pane open and only prints a
notice, so the process never exits and no exit status reaches the controller. The controller reads
the pane through the existing station activity read (``TmuxTerminalBackend.pane_activity_screen``)
and passes the text here.

The notice has a fixed shape: a line that *begins* with the provider's limit phrase (after any
decoration glyphs), optionally followed on the same or the next lines by a reset time. A sentence
that merely mentions a usage limit, such as source code or prose the provider is editing, does not
begin that way and is ignored. Standard library only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import takewhile
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

from . import bridge_providers

# Only the last lines of the screen are searched: the notice sits just above the input box.
SCREEN_TAIL_LINES = 40
# Lines after the notice that may continue a wrapped sentence.
CONTINUATION_LINES = 2
# The longest paragraph that can be one notice in a narrow pane.
NOTICE_LINES = 5
# A reset further away than this is a misparse, not a quota window.
MAX_RESET_SECONDS = 8 * 24 * 3600
NOTICE_CHARS = 240
# After a provider has exited, its notice is among the last lines it printed.
EXIT_TAIL_LINES = 6
# A stated time of day that passed this recently means "now", not tomorrow: the provider was slow to print it.
PASSED_RESET_SECONDS = 600
# What may follow the limit phrase: nothing, a reset time, or the advice the provider prints with it.
# "Session limit reached for user 42" and "Usage limit reached: I fixed it" are sentences about the work.
_NOTICE_END = re.compile(
    r"[.!]?\s*$|\|\d{10}\b"
    r"| for (?P<model>(?=\S*[\d-])[\w.-]+?)[.!]?(?:\s*$|\s+(?:switch to|try again|upgrade to|visit)\b)"  # Codex: one model is at its limit
    r"|[\s.·∙•,;:(—–-]*(?:(?:(?:your )?limit (?:will )?)?resets?\s+(?:(?:at|in|on)\s+)?(?:\d|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|mon|tue|wed|thu|fri|sat|sun)[a-z]*\b)"
    r"|(?:please )?try again (?:at|in|later)\b|upgrade to \w|visit https?://|to (?:get more|continue)\b|/upgrade\b)",
    re.IGNORECASE,
)
# A command prints its errors behind a prefix, sometimes with a time stamp.
_ERROR_PREFIX = re.compile(r"^\s*(?:\[?\d{4}-\d\d-\d\d[T ][\d:.,+]+Z?\]?\s+)?(?:(?:stream )?error|fatal)\s*:\s*", re.IGNORECASE)
_EPOCH = re.compile(r"limit reached\|(\d{10})\b", re.IGNORECASE)  # `claude --print`: "Claude AI usage limit reached|1786000000"

# What may stand between the notice and the input prompt while the notice is still the last thing that happened:
# borders, the provider's advice, its menu and the line that says how long the turn took.
_AFTER_NOTICE = re.compile(r"^[^\w]*$|^[\s•⎿]*/[a-z-]+ |^\s*what do you want to do\?\s*$|^\s*✻ \w+ for [\dhms ]+$", re.IGNORECASE)
_NOT_NOTICE = re.compile(r"^\s*(?:[╭│╰─━┃]|llm-scheduler:)")  # the input box, or what the scheduler added to the log
_INPUT_PROMPT = re.compile(r"^[\s│┃|]*[›❯>▌](?:\s|$)")
_WORKING = re.compile(r"\besc to interrupt\b|^\s*[•·] working\b", re.IGNORECASE)

_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_DURATION = re.compile(
    r"\b(?:try again|retry|resets?)\s+in\s+((?:\d+\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b[\s,]*(?:and\s+)?)+)",
    re.IGNORECASE,
)
_DURATION_PART = re.compile(r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_ABSOLUTE = re.compile(
    r"\b(?:resets?|try again)\s+(?:at\s+)?"
    r"(?:(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?(?:\s+(?P<year>\d{4}))?,?\s*(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<zone>[A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)*)\))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class UsageLimitNotice:
    """A provider's usage-limit notice: the provider, the matched text and the reset time if it states one."""

    provider: str
    notice: str
    reset_text: str | None
    reset_epoch: int | None
    model: str = ""  # the only model the notice is about


def _duration_seconds(text: str) -> int:
    return sum(int(number) * _UNITS[unit[0].lower()] for number, unit in _DURATION_PART.findall(text))


def _zone(name: str | None, fallback: tzinfo) -> tzinfo:
    if not name:
        return fallback
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return fallback


def _absolute_epoch(match: re.Match[str], now: float, local: tzinfo) -> int | None:
    zone = _zone(match["zone"], local)
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    meridiem = (match["ampm"] or "").lower().replace(".", "")
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    elif match["minute"] is None:
        return None  # a bare number is not a time of day
    if hour > 23 or minute > 59:
        return None
    current = datetime.fromtimestamp(now, zone)
    try:
        if match["month"]:
            month_name = match["month"][:3].lower()
            if month_name not in _MONTHS:
                return None
            month, day = _MONTHS.index(month_name) + 1, int(match["day"])
            year = int(match["year"]) if match["year"] else current.year
            target = datetime(year, month, day, hour, minute, tzinfo=zone)
            if (current - target).total_seconds() > PASSED_RESET_SECONDS and not match["year"]:
                target = target.replace(year=year + 1)
        else:
            target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if (current - target).total_seconds() > PASSED_RESET_SECONDS:
                target = target + timedelta(days=1)
    except ValueError:
        return None
    passed = now - target.timestamp()
    return int(now) if 0 <= passed <= PASSED_RESET_SECONDS else int(target.timestamp())


def parse_reset(text: str, now: float, tz: tzinfo | None = None) -> tuple[str | None, int | None]:
    """The reset time a notice states, as ``(text as written, epoch)``; ``(None, None)`` when it states none."""
    local = tz if tz is not None else datetime.fromtimestamp(now).astimezone().tzinfo or ZoneInfo("UTC")
    stamp = _EPOCH.search(text)
    if stamp:
        reset = int(stamp.group(1))
        return stamp.group(1), (reset if 0 < reset - now <= MAX_RESET_SECONDS else None)
    duration = _DURATION.search(text)
    if duration:
        seconds = _duration_seconds(duration.group(1))
        return duration.group(0).strip(), (int(now) + seconds if 0 < seconds <= MAX_RESET_SECONDS else None)
    absolute = _ABSOLUTE.search(text)
    if absolute is None:
        return None, None
    epoch = _absolute_epoch(absolute, now, local)
    if epoch is not None and not 0 <= epoch - int(now) <= MAX_RESET_SECONDS:
        epoch = None
    return absolute.group(0).strip(), epoch


def _notice_line(provider: str, line: str) -> re.Match[str] | None:
    """The end of the notice when ``line`` as a whole is one, not a table row, a quote, a diff or code that mentions one."""
    spec = bridge_providers.get(provider)
    start = spec.limit_notice_pattern if spec is not None else None
    match = start.match(line) if start is not None else None
    end = _NOTICE_END.match(line, match.end()) if match is not None else None
    return end if "|" not in line or _EPOCH.search(line) is not None else None


def _detect(provider: str, lines: list[str], now: float, tz: tzinfo | None) -> UsageLimitNotice | None:
    for index in range(len(lines) - 1, -1, -1):
        end = _notice_line(provider, lines[index])
        if end is None:
            continue
        block = takewhile(lambda line: not _NOT_NOTICE.match(line), lines[index:index + 1 + CONTINUATION_LINES])
        sentence = " ".join(re.sub(bridge_providers._DECORATION, "", line) for line in block)
        reset_text, reset_epoch = parse_reset(sentence, now, tz)
        return UsageLimitNotice(provider, sentence[:NOTICE_CHARS], reset_text, reset_epoch, end["model"] or "")
    return None


def waits_at_notice(provider: str, screen: str) -> bool:
    """Whether the notice is the last thing that happened on ``screen``, and the provider waits at its input prompt."""
    lines = [line.rstrip() for line in screen.splitlines()]
    start = next((index for index in range(len(lines) - 1, -1, -1) if _notice_line(provider, lines[index])), None)
    if start is None:
        return False
    rest = lines[start + 1:]
    wrapped = next((index for index, line in enumerate(rest) if not line.strip()), 0)
    rest = rest[min(wrapped, NOTICE_LINES - 1):]  # the rest of a wrapped sentence
    prompt = next((index for index in range(len(rest) - 1, -1, -1) if _INPUT_PROMPT.match(rest[index])), None)
    return prompt is not None and not any(_WORKING.search(line) for line in rest) and all(_AFTER_NOTICE.match(line) for line in rest[:prompt])


def detect_usage_limit(provider: str, screen: str, *, now: float, tz: tzinfo | None = None) -> UsageLimitNotice | None:
    """The usage-limit notice at the bottom of ``screen`` for ``provider``, or ``None``; the most recent one wins."""
    return _detect(provider, [line.rstrip() for line in screen.splitlines() if line.strip()][-SCREEN_TAIL_LINES:], now, tz)


def detect_limit_at_exit(provider: str, output: str, *, now: float, tz: tzinfo | None = None) -> UsageLimitNotice | None:
    """The usage-limit notice a provider printed just before it exited with a failure, or ``None``.

    ``output`` is the cleaned log of the run. It also holds what the agent wrote about its work, so only the
    last few lines count, and the caller compares the notice with the provider's usage.
    """
    return _detect(provider, [_ERROR_PREFIX.sub("", line) for line in _last_lines(output)], now, tz)


def _last_lines(output: str) -> list[str]:
    return [line for line in output[-16384:].splitlines() if line.strip()][-EXIT_TAIL_LINES:]


def bare_429_at_exit(provider: str, output: str, *, now: float) -> UsageLimitNotice | None:
    """An HTTP 429 in the provider's own words just before it exited with a failure, as a notice for the same comparison."""
    spec = bridge_providers.REGISTRY.get(provider)
    pattern = spec.http_429_pattern if spec is not None else None
    line = next((line for line in reversed(_last_lines(output)) if pattern.match(line)), None) if pattern is not None else None
    return UsageLimitNotice(provider, line.strip()[:NOTICE_CHARS], *parse_reset(line, now)) if line is not None else None
