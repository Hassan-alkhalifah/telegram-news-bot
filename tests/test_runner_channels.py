"""Runs with banners, the Arabic channel, and the weekly top 10."""

import io
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
import requests
import responses
from PIL import Image

from newsbot.models import ArabicSettings, Filters, PostStyle, WeeklySettings
from newsbot.runner import run_once
from newsbot.state import BotState, PostedRecord, load_state, save_state
from newsbot.telegram import TelegramClient
from newsbot.translate import GeminiTranslator
from newsbot.web import make_session
from tests.helpers import (
    API,
    GEMINI_KEY,
    GEMINI_URL,
    NOW,
    TOKEN,
    gemini_answer,
    gemini_error,
    make_config,
    rss,
    rss_item,
    unique_title,
)

ARABIC_TITLE = "عنوان الخبر"
THUMB = '<media:thumbnail url="https://cdn.example.com/{n}.jpg"/>'


def no_sleep(_seconds):
    return None


def run(config, state_path, now=NOW, arabic=True, **extra):
    session = make_session()
    return run_once(
        config=config,
        session=session,
        client=TelegramClient(TOKEN, session, timeout=5, sleep=no_sleep),
        chat_id="@chan",
        arabic_chat_id="@chan_ar" if arabic else None,
        translator=GeminiTranslator(GEMINI_KEY, session, timeout=5, sleep=no_sleep) if arabic else None,
        state_path=state_path,
        now=now,
        sleep=no_sleep,
        out=lambda _text: None,
        **extra,
    )


def telegram_calls(method=None):
    calls = [c for c in responses.calls if c.request.url.startswith(API)]
    return [c for c in calls if method is None or c.request.url.endswith("/" + method)]


def body(call):
    return json.loads(call.request.body)


def register_stories(config, count=1):
    items = [
        rss_item(unique_title(f"story{n}x"), f"https://ai.example.com/{n}", extra=THUMB.format(n=n))
        for n in range(count)
    ]
    responses.get(config.topics[0].feeds[0].url, body=rss(*items))


def arabic_config(**settings):
    return make_config(topics=("AI",), arabic=ArabicSettings(enabled=True), **settings)


@responses.activate
def test_banner_is_uploaded_with_buttons(tmp_path):
    config = make_config(topics=("AI",), style=PostStyle(banner=True, channel_signature="@chan"))
    register_stories(config)
    picture = io.BytesIO()
    Image.new("RGB", (800, 450), (10, 120, 200)).save(picture, "PNG")
    responses.get("https://cdn.example.com/0.jpg", body=picture.getvalue(), content_type="image/png")
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {"message_id": 1}})

    result = run(config, tmp_path / "posted.json", arabic=False)

    assert result.posted == 1
    [call] = telegram_calls("sendPhoto")
    assert b'filename="banner.jpg"' in call.request.body
    assert b"inline_keyboard" in call.request.body and b"https://ai.example.com/0" in call.request.body


@responses.activate
def test_story_is_posted_in_english_then_in_arabic(tmp_path):
    config = arabic_config()
    register_stories(config)
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {"message_id": 1}})
    state_path = tmp_path / "posted.json"

    result = run(config, state_path)

    assert (result.posted, result.arabic_posted, result.fatal_error) == (1, 1, None)
    english, arabic = telegram_calls("sendPhoto")
    assert body(english)["chat_id"] == "@chan" and unique_title("story0x") in body(english)["caption"]
    assert body(arabic)["chat_id"] == "@chan_ar" and ARABIC_TITLE in body(arabic)["caption"]
    assert body(arabic)["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://ai.example.com/0"
    assert load_state(state_path).records["ai.example.com/0"].title_ar == ARABIC_TITLE


@responses.activate
def test_used_up_translations_pause_arabic_but_english_goes_on(tmp_path):
    config = arabic_config()
    register_stories(config, count=2)
    responses.post(
        GEMINI_URL,
        json=gemini_error(
            429,
            "RESOURCE_EXHAUSTED",
            "quota",
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
            },
        ),
        status=429,
    )
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})

    result = run(config, tmp_path / "posted.json")

    assert (result.posted, result.arabic_posted, result.fatal_error) == (2, 0, None)
    assert len([c for c in responses.calls if c.request.url == GEMINI_URL]) == 1  # not tried again this run
    assert {body(c)["chat_id"] for c in telegram_calls("sendPhoto")} == {"@chan"}


@responses.activate
def test_gemini_outage_pauses_arabic_for_the_run(tmp_path):
    config = arabic_config()
    register_stories(config, count=2)
    responses.post(GEMINI_URL, json=gemini_error(503, "UNAVAILABLE"), status=503)
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})

    result = run(config, tmp_path / "posted.json")

    assert (result.posted, result.arabic_posted, result.fatal_error) == (2, 0, None)
    assert len([c for c in responses.calls if c.request.url == GEMINI_URL]) == 3  # one story's tries


@responses.activate
def test_arabic_setup_problem_turns_the_run_red_but_english_goes_on(tmp_path):
    config = arabic_config()
    register_stories(config, count=2)
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))

    def answer(request):
        if json.loads(request.body)["chat_id"] == "@chan_ar":
            return (
                403,
                {},
                json.dumps({"ok": False, "error_code": 403, "description": "Forbidden: bot is not a member"}),
            )
        return 200, {}, json.dumps({"ok": True, "result": {}})

    responses.add_callback(responses.POST, f"{API}/sendPhoto", callback=answer)

    result = run(config, tmp_path / "posted.json")

    assert result.posted == 2 and result.arabic_posted == 0
    assert result.fatal_error.startswith("Arabic channel")
    assert len([c for c in telegram_calls("sendPhoto") if body(c)["chat_id"] == "@chan_ar"]) == 1


@responses.activate
def test_wrong_gemini_key_turns_the_run_red(tmp_path):
    config = arabic_config()
    register_stories(config)
    responses.post(
        GEMINI_URL,
        json=gemini_error(
            400,
            "INVALID_ARGUMENT",
            "API key not valid.",
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"},
        ),
        status=400,
    )
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})

    result = run(config, tmp_path / "posted.json")

    assert result.posted == 1 and "GEMINI_API_KEY" in result.fatal_error


FRIDAY_EVENING = datetime(2026, 10, 30, 17, 30, tzinfo=timezone.utc)  # Friday 20:30 in UTC+3


def save_week(state_path):
    state = BotState.empty()
    for n in range(4):
        record = PostedRecord(
            at=FRIDAY_EVENING - timedelta(days=n + 1),
            title=f"Week story {n}",
            topic="AI",
            status="posted",
            url=f"https://e.com/{n}",
            score=10 - n,
            title_ar=f"خبر {n}",
        )
        state = state.with_record(f"e.com/{n}", record)
    save_state(state_path, state)


@responses.activate
def test_weekly_top_list_and_poll_in_both_channels(tmp_path):
    weekly = WeeklySettings(enabled=True, weekday=4, local_hour=20, size=10, poll_options=3, title="Week top")
    config = arabic_config(weekly=weekly)
    responses.get(config.topics[0].feeds[0].url, body=rss())
    responses.post(f"{API}/sendMessage", json={"ok": True, "result": {}})
    responses.post(f"{API}/sendPoll", json={"ok": True, "result": {}})
    state_path = tmp_path / "posted.json"
    save_week(state_path)

    result = run(config, state_path, now=FRIDAY_EVENING)

    assert result.weekly_sent
    lists = telegram_calls("sendMessage")
    polls = telegram_calls("sendPoll")
    assert [body(c)["chat_id"] for c in lists] == ["@chan", "@chan_ar"]
    assert "Week top" in body(lists[0])["text"] and "Week story 0" in body(lists[0])["text"]
    assert "خبر 0" in body(lists[1])["text"]
    assert [o["text"] for o in body(polls[0])["options"]] == ["Week story 0", "Week story 1", "Week story 2"]
    assert body(polls[1])["chat_id"] == "@chan_ar"
    assert load_state(state_path).weekly_day == "2026-10-30"

    again = run(config, state_path, now=FRIDAY_EVENING + timedelta(minutes=15))
    assert not again.weekly_sent and len(telegram_calls("sendPoll")) == 2


@responses.activate
def test_failed_poll_does_not_resend_the_weekly_list(tmp_path):
    weekly = WeeklySettings(enabled=True, weekday=4, local_hour=20, size=10, poll_options=3, title="Week top")
    config = make_config(topics=("AI",), weekly=weekly)
    responses.get(config.topics[0].feeds[0].url, body=rss())
    responses.post(f"{API}/sendMessage", json={"ok": True, "result": {}})
    no_rights = {
        "ok": False,
        "error_code": 400,
        "description": "Bad Request: not enough rights to send polls",
    }
    responses.post(f"{API}/sendPoll", json=no_rights, status=400)
    state_path = tmp_path / "posted.json"
    save_week(state_path)

    first = run(config, state_path, now=FRIDAY_EVENING, arabic=False)
    second = run(config, state_path, now=FRIDAY_EVENING + timedelta(minutes=15), arabic=False)

    assert first.weekly_sent and first.fatal_error is None
    assert not second.weekly_sent
    assert len(telegram_calls("sendMessage")) == 1


@responses.activate
def test_arabic_problem_does_not_stop_the_english_digest(tmp_path):
    from newsbot.models import DigestSettings

    digest = DigestSettings(
        enabled=True, local_hour=21, utc_offset_hours=3, size=5, min_stories=1, title="Top today"
    )
    config = make_config(topics=("AI",), arabic=ArabicSettings(enabled=True), digest=digest)
    register_stories(config)
    responses.post(
        GEMINI_URL,
        json=gemini_error(
            400,
            "INVALID_ARGUMENT",
            "API key not valid.",
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"},
        ),
        status=400,
    )
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})
    responses.post(f"{API}/sendMessage", json={"ok": True, "result": {}})
    state_path = tmp_path / "posted.json"
    evening = datetime(2026, 10, 31, 18, 30, tzinfo=timezone.utc)
    earlier = PostedRecord(
        at=evening - timedelta(hours=3),
        title="Earlier story",
        topic="AI",
        status="posted",
        url="https://e.com/1",
    )
    save_state(state_path, BotState.empty().with_record("e.com/1", earlier))

    result = run(config, state_path, now=evening)

    assert result.posted == 1 and result.digest_sent
    assert "GEMINI_API_KEY" in result.fatal_error


@responses.activate
def test_unexpected_arabic_error_keeps_the_english_post_remembered(tmp_path, monkeypatch):
    import newsbot.runner as runner

    def broken(*_args, **_kwargs):
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(runner, "translate_story", broken)
    config = arabic_config()
    register_stories(config)
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})
    state_path = tmp_path / "posted.json"

    result = run(config, state_path)

    assert result.posted == 1 and result.arabic_posted == 0
    assert load_state(state_path).has("ai.example.com/0")


def save_missed_arabic(
    state_path, *numbers, minutes_ago=15, sources=1, status="posted", title_ar="", now=NOW, state=None
):
    """Stories the English channel posted earlier whose Arabic version did not go out."""
    state = BotState.empty() if state is None else state
    for n in numbers:
        record = PostedRecord(
            at=now - timedelta(minutes=minutes_ago + n),
            title=unique_title(f"story{n}x"),
            topic="AI",
            status=status,
            url=f"https://ai.example.com/{n}",
            score=2,
            sources=sources,
            title_ar=title_ar,
        )
        state = state.with_record(f"ai.example.com/{n}", record)
    save_state(state_path, state)


def gemini_calls():
    return [c for c in responses.calls if c.request.url == GEMINI_URL]


@responses.activate
def test_a_missed_arabic_post_is_sent_on_the_next_run(tmp_path):
    config = arabic_config()
    register_stories(config)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0)
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {"message_id": 1}})

    result = run(config, state_path)

    assert (result.posted, result.arabic_posted, result.fatal_error) == (0, 1, None)
    [call] = telegram_calls("sendPhoto")
    assert body(call)["chat_id"] == "@chan_ar" and ARABIC_TITLE in body(call)["caption"]
    assert load_state(state_path).records["ai.example.com/0"].title_ar == ARABIC_TITLE


@responses.activate
def test_a_late_arabic_post_keeps_its_top_story_label(tmp_path):
    config = arabic_config()
    register_stories(config)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0, sources=3)
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {"message_id": 1}})

    run(config, state_path)

    [call] = telegram_calls("sendPhoto")
    assert config.arabic.top_story_label in body(call)["caption"]


@pytest.mark.parametrize(
    "record",
    [
        {"minutes_ago": 150},  # too long ago
        {"title_ar": "عنوان"},  # already in the Arabic channel
        {"status": "duplicate"},
        {"status": "failed"},
        {"status": "seeded"},
    ],
)
@responses.activate
def test_only_recent_stories_missing_from_the_arabic_channel_are_caught_up(tmp_path, record):
    config = arabic_config()
    register_stories(config)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0, **record)

    result = run(config, state_path)

    assert result.arabic_posted == 0
    assert gemini_calls() == [] and telegram_calls("sendPhoto") == []


@responses.activate
def test_no_catch_up_while_gemini_is_failing_this_run(tmp_path):
    config = arabic_config()
    register_stories(config, count=2)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0)
    responses.post(GEMINI_URL, json=gemini_error(503, "UNAVAILABLE"), status=503)
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})

    result = run(config, state_path)

    assert (result.posted, result.arabic_posted) == (1, 0)
    assert len(gemini_calls()) == 3  # only the new story's tries
    assert load_state(state_path).records["ai.example.com/0"].title_ar == ""


@responses.activate
def test_a_story_posted_this_run_is_not_tried_again_in_the_same_run(tmp_path):
    config = arabic_config()
    register_stories(config)
    responses.post(GEMINI_URL, json=gemini_answer("this answer is plain English and not Arabic at all"))
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})

    result = run(config, tmp_path / "posted.json")

    assert (result.posted, result.arabic_posted) == (1, 0)
    assert len(gemini_calls()) == 1


@responses.activate
def test_catch_up_sends_at_most_max_posts_per_run_oldest_first(tmp_path):
    config = arabic_config(max_posts_per_run=1)
    register_stories(config, count=2)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0, 1)  # story 1 was posted a minute before story 0
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})

    result = run(config, state_path)

    assert result.arabic_posted == 1
    [call] = telegram_calls("sendPhoto")
    assert "https://ai.example.com/1" in json.dumps(body(call)["reply_markup"])


@responses.activate
def test_an_unclear_arabic_delivery_is_never_sent_again(tmp_path):
    config = arabic_config()
    register_stories(config)
    state_path = tmp_path / "posted.json"
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))

    def answer(request):
        if json.loads(request.body)["chat_id"] == "@chan_ar":
            raise requests.ReadTimeout("no answer")
        return 200, {}, json.dumps({"ok": True, "result": {}})

    responses.add_callback(responses.POST, f"{API}/sendPhoto", callback=answer)

    first = run(config, state_path)
    second = run(config, state_path, now=NOW + timedelta(minutes=15))

    assert (first.posted, first.arabic_posted, second.posted, second.arabic_posted) == (1, 0, 0, 0)
    assert len([c for c in telegram_calls("sendPhoto") if body(c)["chat_id"] == "@chan_ar"]) == 1
    assert load_state(state_path).records["ai.example.com/0"].title_ar == ARABIC_TITLE


@responses.activate
def test_catch_up_stops_when_gemini_pauses(tmp_path):
    config = arabic_config()
    register_stories(config, count=2)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0, 1)
    responses.post(GEMINI_URL, json=gemini_error(503, "UNAVAILABLE"), status=503)

    result = run(config, state_path)

    assert (result.arabic_posted, result.fatal_error) == (0, None)
    assert len(gemini_calls()) == 3  # the first story's tries, then the catch-up stops


@responses.activate
def test_catch_up_reports_an_arabic_channel_problem(tmp_path):
    config = arabic_config()
    register_stories(config, count=2)
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0, 1)
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))
    responses.post(
        f"{API}/sendPhoto",
        json={"ok": False, "error_code": 403, "description": "Forbidden: bot is not a member"},
        status=403,
    )

    result = run(config, state_path)

    assert result.arabic_posted == 0 and result.fatal_error.startswith("Arabic channel")
    assert len(telegram_calls("sendPhoto")) == 1


@pytest.mark.parametrize("change", ["blocked", "topic"])
@responses.activate
def test_catch_up_skips_a_story_that_is_now_blocked_or_under_another_topic(tmp_path, change):
    """The feed can change an article after it was posted; the late Arabic post still gets the checks."""
    blocked = Filters(blocked=(re.compile(r"\bcasino\b", re.I),))
    config = make_config(topics=("AI", "Games"), arabic=ArabicSettings(enabled=True), filters=blocked)
    title = "casino " + unique_title("story0x") if change == "blocked" else unique_title("story0x")
    feed = config.topics[0 if change == "blocked" else 1].feeds[0].url
    responses.get(feed, body=rss(rss_item(title, "https://ai.example.com/0", extra=THUMB.format(n=0))))
    responses.get(config.topics[1 if change == "blocked" else 0].feeds[0].url, body=rss())
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0)  # posted under AI

    result = run(config, state_path)

    assert result.arabic_posted == 0 and gemini_calls() == []


EVENING = datetime(2026, 10, 31, 18, 30, tzinfo=timezone.utc)  # 21:30 Saudi time: the top 5 is due


def top_5_evening_with_a_missed_arabic_post(tmp_path):
    from newsbot.models import DigestSettings

    digest = DigestSettings(enabled=True, local_hour=21, utc_offset_hours=3, size=5, min_stories=1)
    config = make_config(topics=("AI",), arabic=ArabicSettings(enabled=True), digest=digest)
    register_stories(config)
    earlier = PostedRecord(
        at=EVENING - timedelta(hours=3),
        title="Earlier story",
        topic="AI",
        status="posted",
        url="https://e.com/1",
        title_ar="خبر سابق",
    )
    state_path = tmp_path / "posted.json"
    save_missed_arabic(state_path, 0, now=EVENING, state=BotState.empty().with_record("e.com/1", earlier))
    responses.post(GEMINI_URL, json=gemini_answer(ARABIC_TITLE))
    responses.post(f"{API}/sendPhoto", json={"ok": True, "result": {}})
    responses.post(f"{API}/sendMessage", json={"ok": True, "result": {}})
    return config, state_path


@responses.activate
def test_a_late_arabic_post_is_not_listed_in_the_top_5_sent_in_the_same_run(tmp_path):
    config, state_path = top_5_evening_with_a_missed_arabic_post(tmp_path)

    result = run(config, state_path, now=EVENING)

    assert result.digest_sent and result.arabic_posted == 1
    arabic = [c for c in telegram_calls() if body(c)["chat_id"] == "@chan_ar"]
    assert [c.request.url.rsplit("/", 1)[-1] for c in arabic] == ["sendMessage", "sendPhoto"]
    assert "خبر سابق" in body(arabic[0])["text"] and ARABIC_TITLE not in body(arabic[0])["text"]
    assert load_state(state_path).digest_day == "2026-10-31"


@responses.activate
def test_the_top_5_is_remembered_even_if_the_late_arabic_posts_crash(tmp_path, monkeypatch):
    import newsbot.runner as runner

    def broken(*_args, **_kwargs):
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(runner, "_with_image", broken)
    config, state_path = top_5_evening_with_a_missed_arabic_post(tmp_path)

    with pytest.raises(RuntimeError):
        run(config, state_path, now=EVENING)

    assert load_state(state_path).digest_day == "2026-10-31"
