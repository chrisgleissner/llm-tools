"""Usage-limit notices in a native provider's screen: wording, reset parsing and false positives."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from llm_tools.bridge_limit_notice import UsageLimitNotice, detect_limit_at_exit, detect_usage_limit, parse_reset

FIXTURES = Path(__file__).parent / "fixtures" / "usage_limit"
BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 6, 21, 15, tzinfo=BERLIN).timestamp()  # Friday 21:15 local


def _at(*args: int) -> int:
    return int(datetime(*args, tzinfo=BERLIN).timestamp())


def screen(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("provider", "fixture", "reset_epoch"),
    [
        ("claude", "claude_usage_limit_reached.txt", _at(2026, 11, 6, 23, 40)),
        ("claude", "claude_five_hour_limit.txt", _at(2026, 11, 7, 15, 0)),  # 3pm has passed today: next day
        ("claude", "claude_legacy_limit_with_zone.txt", _at(2026, 11, 7, 16, 0)),
        ("codex", "codex_try_again_in.txt", int(NOW) + 2 * 3600 + 13 * 60),
        ("codex", "codex_try_again_at.txt", _at(2026, 11, 6, 23, 40)),
        ("codex", "codex_try_again_at_date.txt", _at(2026, 11, 8, 23, 40)),
    ],
)
def test_notice_wording_and_reset_time(provider: str, fixture: str, reset_epoch: int) -> None:
    found = detect_usage_limit(provider, screen(fixture), now=NOW, tz=BERLIN)
    assert isinstance(found, UsageLimitNotice)
    assert found.provider == provider and found.reset_epoch == reset_epoch and found.reset_text


# Every notice that was recognized before the end of the phrase was checked, with the model it is about.
RECOGNIZED = [
    *((path.name.split("_")[0], path.read_text(encoding="utf-8"), "") for path in sorted(FIXTURES.glob("*.txt")) if "editing_code" not in path.name),
    ("codex", "■ You've hit your usage limit for GPT-5.3-Codex-Spark. Switch to another model now, or try again in 3 days.\n", "GPT-5.3-Codex-Spark"),
    ("codex", "■ You've hit your usage limit for GPT-5.3-Codex-Spark. Switch to another model now,\nor try again in 3 days.\n", "GPT-5.3-Codex-Spark"),
    ("codex", "■ You've hit your usage limit for GPT-5.3-Codex-Spark.\n", "GPT-5.3-Codex-Spark"),
]


@pytest.mark.parametrize(("provider", "text", "model"), RECOGNIZED)
def test_no_known_notice_is_lost(provider: str, text: str, model: str) -> None:
    on_screen = detect_usage_limit(provider, text, now=NOW, tz=BERLIN)
    at_exit = detect_limit_at_exit(provider, text.split("╭")[0], now=NOW, tz=BERLIN)
    assert on_screen is not None and at_exit is not None
    assert on_screen.model == at_exit.model == model and "╭" not in on_screen.notice


@pytest.mark.parametrize("text", ["You've hit your usage limit for user 42", "You've hit your usage limit for GPT-5.3. I fixed the handler"])
def test_a_sentence_about_the_work_is_no_limit_of_a_model(text: str) -> None:
    assert detect_usage_limit("codex", text, now=NOW, tz=BERLIN) is None


def test_a_notice_without_a_reset_time_is_recognized_with_an_unknown_reset() -> None:
    found = detect_usage_limit("claude", screen("claude_limit_without_reset.txt"), now=NOW, tz=BERLIN)
    assert found is not None and found.reset_epoch is None and found.reset_text is None


def test_prose_and_code_that_mention_a_usage_limit_are_not_a_notice() -> None:
    text = screen("claude_editing_code_that_mentions_limits.txt")
    assert detect_usage_limit("claude", text, now=NOW, tz=BERLIN) is None
    assert detect_usage_limit("codex", text, now=NOW, tz=BERLIN) is None


def test_a_notice_for_another_provider_or_an_unknown_provider_is_ignored() -> None:
    assert detect_usage_limit("codex", screen("claude_usage_limit_reached.txt"), now=NOW, tz=BERLIN) is None
    assert detect_usage_limit("copilot", screen("claude_usage_limit_reached.txt"), now=NOW, tz=BERLIN) is None
    assert detect_usage_limit("claude", "", now=NOW, tz=BERLIN) is None


def test_only_the_bottom_of_the_screen_is_searched() -> None:
    old = "  ⎿  Usage limit reached · limit resets 11:40pm\n" + "output line\n" * 60
    assert detect_usage_limit("claude", old, now=NOW, tz=BERLIN) is None


def test_the_most_recent_notice_wins() -> None:
    text = "Usage limit reached · limit resets 9pm\nmore\nUsage limit reached · limit resets 11:40pm\n"
    found = detect_usage_limit("claude", text, now=NOW, tz=BERLIN)
    assert found is not None and found.reset_epoch == _at(2026, 11, 6, 23, 40)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resets 9:14pm", int(NOW)),  # just passed: now, not tomorrow
        ("resets 9:05pm", int(NOW)),
        ("resets 9:04pm", _at(2026, 11, 7, 21, 4)),
        ("resets Nov 6 at 9:10pm", int(NOW)),
        ("resets 12am", _at(2026, 11, 7, 0, 0)),
        ("resets 12pm", _at(2026, 11, 7, 12, 0)),
        ("resets Nov 9 at 3pm", _at(2026, 11, 9, 15, 0)),
        ("resets Dec 1 at 3pm", None),  # beyond any quota window
        ("try again in 45 minutes", int(NOW) + 45 * 60),
        ("resets in 1 day 3 hours", int(NOW) + 27 * 3600),
        ("resets in 400 days", None),  # not a quota window: a misparse
        ("resets 13pm", None),
        ("resets 25:00", None),
        ("resets 5", None),  # a bare number is not a time of day
        ("resets Foo 3 at 3pm", None),
        ("resets Feb 30 at 3pm", None),
    ],
)
def test_reset_parsing(text: str, expected: int | None) -> None:
    assert parse_reset(text, NOW, BERLIN)[1] == expected


def test_a_named_time_zone_overrides_the_local_zone_and_an_unknown_one_falls_back() -> None:
    utc = ZoneInfo("UTC")
    named = parse_reset("resets 3pm (America/New_York)", NOW, utc)[1]
    assert named == int(datetime(2026, 11, 7, 15, 0, tzinfo=ZoneInfo("America/New_York")).timestamp())
    assert parse_reset("resets 3pm (Nowhere/Land)", NOW, BERLIN)[1] == _at(2026, 11, 7, 15, 0)


def test_default_zone_is_the_local_one() -> None:
    epoch = parse_reset("resets 11:40pm", NOW)[1]
    assert epoch is not None and 0 < epoch - NOW <= 24 * 3600


@pytest.mark.parametrize(
    ("provider", "output", "reset_epoch"),
    [
        ("claude", f"Claude AI usage limit reached|{int(NOW) + 3600}\n", int(NOW) + 3600),
        ("claude", "Working.\nYou've hit your limit · resets 11:40pm (Europe/Berlin)\n", _at(2026, 11, 6, 23, 40)),
        ("claude", "5-hour limit reached ∙ resets 11:40pm\n", _at(2026, 11, 6, 23, 40)),
        ("claude", "Usage limit reached\nstopping\n", None),
        ("claude", "You've hit your Opus limit · resets 11:40pm\n", _at(2026, 11, 6, 23, 40)),
        ("claude", "You've reached your weekly limit · resets Nov 8 at 3pm\n", _at(2026, 11, 8, 15, 0)),
        ("claude", "You're out of extra usage · resets 11:40pm\n", _at(2026, 11, 6, 23, 40)),
        ("claude", "  ✗ 5-hour limit reached · resets 11:40pm\n", _at(2026, 11, 6, 23, 40)),
        ("codex", "2026-11-06T20:15:00.123Z ERROR: You've hit your usage limit.\n", None),
        ("codex", "stream error: You've hit your usage limit.\n", None),
        ("codex", "ERROR: You've hit your usage limit. Upgrade to Pro or try again in 2 hours.\n", int(NOW) + 7200),
    ],
)
def test_the_notice_of_a_provider_that_exited_is_recognized(provider: str, output: str, reset_epoch: int | None) -> None:
    found = detect_limit_at_exit(provider, output, now=NOW, tz=BERLIN)
    assert found is not None and found.reset_epoch == reset_epoch


@pytest.mark.parametrize(
    "output",
    [
        "Usage limit reached handler is fixed, the tests still fail\n",
        "The API answers with: usage limit reached.\n",
        "I hit your usage limit check in api.py\n",
        "FAILED tests/test_limits.py::test_usage_limit_reached - AssertionError\n",
        "+    raise Error('5-hour limit reached')\n",
        "Usage limit reached · resets 9pm\n" + "later output\n" * 6,
        "Error: connection reset\n",
        "| Weekly limit reached · resets Jan 6 at 3pm | claude |\nThe parser test still fails.\n",
        "Weekly limit reached · resets Jan 6 at 3pm | claude\n",
        "Session limit reached for user 42\n",
        "Session limit reached: max 10 concurrent sessions per user\n",
        "Monthly limit reached, so the invoice job now stops\n",
        "Usage limit reached: I added a test for that message but it fails.\n",
        "Usage limit reached · resets are parsed in limits.py\n",
        "> 5-hour limit reached · resets 11:40pm\n",
        "* Weekly limit reached (handled in limits.py)\n",
        "",
    ],
)
def test_output_that_only_mentions_a_limit_is_not_a_notice_at_exit(output: str) -> None:
    assert detect_limit_at_exit("claude", output, now=NOW, tz=BERLIN) is None
    assert detect_limit_at_exit("codex", output, now=NOW, tz=BERLIN) is None


@pytest.mark.parametrize(("provider", "line"), [
    ("claude", 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}'),
    ("claude", "API Error: Request rejected (429)"),
    ("claude", "API Error: Request rejected (429) · this may be a temporary capacity issue"),
    ("codex", "stream error: exceeded retry limit, last status: 429 Too Many Requests"),
    ("codex", "ERROR: exceeded retry limit, last status: 429 Too Many Requests, request id: 1234"),
    ("codex", "■ exceeded retry limit, last status: 429 Too Many Requests"),
])
def test_the_error_line_of_the_provider_itself_is_a_429(provider: str, line: str) -> None:
    from llm_tools.bridge_limit_notice import bare_429_at_exit

    found = bare_429_at_exit(provider, f"working\n{line}\n", now=0)
    assert found is not None and found.provider == provider
    for other in {"claude", "codex", "copilot", "kilo"} - {provider}:
        assert bare_429_at_exit(other, line, now=0) is None


@pytest.mark.parametrize("line", [
    "FAILED tests/test_client.py::test_retry - AssertionError: HTTP 429 expected 200",
    "HTTP 429 Too Many Requests",
    "Error: 429",
    "429 Too Many Requests",
    "status: 429",
    '{"type":"error","error":{"type":"rate_limit_error"}}',
    '+    raise ApiError("API Error: Request rejected (429)")',
    "+API Error: Request rejected (429)",
    "-API Error: Request rejected (429)",
    "> API Error: Request rejected (429)",
    "    API Error: Request rejected (429)",
    "`API Error: Request rejected (429)`",
    '"API Error: Request rejected (429)"',
    "| API Error: Request rejected (429) |",
    "log/app.log:12:API Error: Request rejected (429)",
    "2026-12-31T10:00:00Z worker API Error: Request rejected (429)",
    "The run ended with API Error: Request rejected (429)",
    "API Error: 429 is now handled in client.py",
    "src/net.rs:8:stream error: exceeded retry limit, last status: 429 Too Many Requests",
    "+stream error: exceeded retry limit, last status: 429 Too Many Requests",
    "> ERROR: exceeded retry limit, last status: 429 Too Many Requests",
    "ERROR: unexpected status 429 Too Many Requests in test_client",
    "API Error: 529 Overloaded",
])
def test_a_429_in_the_output_of_the_work_is_not_one_of_the_provider(line: str) -> None:
    from llm_tools.bridge_limit_notice import bare_429_at_exit

    assert [bare_429_at_exit(provider, f"working\n{line}\n", now=0) for provider in ("claude", "codex", "copilot", "kilo", "opencode", "minimax")] == [None] * 6
