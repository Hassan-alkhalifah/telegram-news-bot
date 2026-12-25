from dataclasses import replace
from datetime import timedelta

import pytest

from newsbot.state import (
    BotState,
    PostedRecord,
    StateCorruptError,
    load_state,
    merge_states,
    save_state,
    set_aside,
    without_removed,
)
from tests.helpers import NOW


def record(title="Title", topic="AI", status="posted", at=NOW):
    return PostedRecord(at=at, title=title, topic=topic, status=status)


def test_missing_file_gives_empty_state(tmp_path):
    state = load_state(tmp_path / "data" / "posted.json")
    assert not state.has("anything")
    assert state.recent_titles() == ()


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "data" / "posted.json"
    state = (
        BotState.empty()
        .with_record("k1", record("Title one"))
        .with_record("k2", record("Dup", status="duplicate"))
    )
    save_state(path, state)
    loaded = load_state(path)
    assert loaded.has("k1") and loaded.has("k2")
    assert loaded.recent_titles() == ("Title one", "Dup")
    assert loaded.topic_last_posted == {"AI": NOW}
    assert dict(loaded.records) == dict(state.records)


def test_with_record_leaves_original_unchanged():
    original = BotState.empty()
    updated = original.with_record("k1", record())
    assert not original.has("k1")
    assert updated.has("k1")


def test_other_sites_versions_count_as_known_titles_but_not_as_posts():
    state = BotState.empty().with_record("k", record("Dup", status="duplicate"))
    assert state.topic_last_posted == {}
    assert state.recent_titles() == ("Dup",)


def test_pruned_drops_old_records():
    state = (
        BotState.empty()
        .with_record("old", record("Old", at=NOW - timedelta(days=8)))
        .with_record("new", record("New", at=NOW - timedelta(days=1)))
    )
    pruned = state.pruned(NOW, retention_days=7)
    assert not pruned.has("old")
    assert pruned.has("new")
    assert state.has("old")


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        '{"posted": {"k": {"title": "missing fields"}}}',
        "[1, 2]",
        '{"posted": {"k": {"at": "2026-10-31T12:00:00+00:00", "title": "T", "topic": "AI", "status": "posted",'
        ' "score": Infinity}}}',
        "[" * 100_000 + "]" * 100_000,
        '{"posted": {"k": {"at": "2026-10-31T12:00:00+00:00", "title": "\\ud800", "topic": "AI",'
        ' "status": "posted"}}}',
    ],
)
def test_unreadable_file_raises_and_stays_in_place(tmp_path, content):
    path = tmp_path / "posted.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(StateCorruptError):
        load_state(path)
    assert path.read_text(encoding="utf-8") == content


def test_set_aside_moves_the_file(tmp_path):
    path = tmp_path / "posted.json"
    path.write_text("{not json", encoding="utf-8")
    backup = set_aside(path)
    assert backup == tmp_path / "posted.json.corrupt"
    assert backup.read_text(encoding="utf-8") == "{not json"
    assert not path.exists()


@pytest.mark.parametrize("status", ["seeded", "failed"])
def test_other_statuses_do_not_count_as_posts(status):
    state = BotState.empty().with_record("k", record("Not posted", status=status))
    assert state.has("k")
    assert state.topic_last_posted == {}
    assert state.recent_titles() == ()


def test_file_is_readable_utf8(tmp_path):
    path = tmp_path / "posted.json"
    save_state(path, BotState.empty().with_record("k", record("Kimetsu no Yaiba 鬼滅")))
    assert "鬼滅" in path.read_text(encoding="utf-8")


def test_link_score_sources_and_digest_day_are_saved(tmp_path):
    path = tmp_path / "posted.json"
    full = PostedRecord(
        at=NOW,
        title="T",
        topic="AI",
        status="posted",
        url="https://e.com/1",
        score=5,
        sources=3,
        summary="First sentence.",
    )
    save_state(path, BotState.empty().with_record("k", full).with_digest_day("2026-10-31"))
    loaded = load_state(path)
    assert loaded.records["k"] == full
    assert loaded.digest_day == "2026-10-31"


def test_files_from_the_first_version_still_load(tmp_path):
    path = tmp_path / "posted.json"
    path.write_text(
        '{"version": 1, "posted": {"k": {"at": "2026-10-31T12:00:00+00:00", "title": "T", "topic": "AI",'
        ' "status": "posted"}}, "topic_last_posted": {}}',
        encoding="utf-8",
    )
    loaded = load_state(path)
    assert (loaded.records["k"].url, loaded.records["k"].score, loaded.records["k"].sources) == ("", 0, 1)
    assert loaded.digest_day == ""


def test_digest_day_survives_other_changes():
    empty = BotState.empty()
    marked = empty.with_digest_day("2026-10-31")
    assert empty.digest_day == ""
    assert marked.pruned(NOW, retention_days=7).digest_day == "2026-10-31"
    assert marked.with_record("k", record()).digest_day == "2026-10-31"


def test_arabic_title_and_weekly_day_are_saved(tmp_path):
    path = tmp_path / "posted.json"
    rec = PostedRecord(at=NOW, title="T", topic="AI", status="posted", title_ar="عنوان")
    save_state(path, BotState.empty().with_record("k", rec).with_weekly_day("2026-10-30"))
    loaded = load_state(path)
    assert loaded.records["k"].title_ar == "عنوان"
    assert loaded.weekly_day == "2026-10-30"
    assert loaded.with_digest_day("2026-10-31").weekly_day == "2026-10-30"


def test_merge_keeps_every_story_either_run_knew():
    first = BotState.empty().with_record("a", record("A", at=NOW - timedelta(minutes=15)))
    second = BotState.empty().with_record("b", record("B", topic="Tech"))
    merged = merge_states(first, second)
    assert set(merged.records) == {"a", "b"}
    assert merged.topic_last_posted == {"AI": NOW - timedelta(minutes=15), "Tech": NOW}
    assert set(first.records) == {"a"} and set(second.records) == {"b"}


def test_merge_keeps_a_posted_story_posted_and_its_arabic_title():
    seeded = record("Same", status="seeded", at=NOW + timedelta(minutes=1))
    posted = replace(record("Same"), title_ar="عنوان")
    for first, second in ((seeded, posted), (posted, seeded)):
        merged = merge_states(
            BotState.empty().with_record("k", first), BotState.empty().with_record("k", second)
        )
        assert merged.records["k"] == posted


def test_merge_prefers_the_newer_record_when_both_have_the_same_status():
    older, newer = record("Old", at=NOW - timedelta(minutes=5)), record("New")
    first, second = BotState.empty().with_record("k", older), BotState.empty().with_record("k", newer)
    assert merge_states(first, second).records["k"] == newer
    assert merge_states(second, first).records["k"] == newer


def test_merge_keeps_the_latest_topic_times_and_digest_days():
    first = (
        BotState.empty()
        .with_record("a", record(topic="AI", at=NOW))
        .with_record("g", record(topic="Games", at=NOW - timedelta(hours=2)))
        .with_digest_day("2026-10-31")
        .with_weekly_day("2026-10-23")
    )
    second = (
        BotState.empty()
        .with_record("a2", record(topic="AI", at=NOW - timedelta(hours=1)))
        .with_record("g2", record(topic="Games", at=NOW - timedelta(minutes=30)))
        .with_digest_day("2026-10-30")
        .with_weekly_day("2026-10-30")
    )
    merged = merge_states(first, second)
    assert merged.topic_last_posted == {"AI": NOW, "Games": NOW - timedelta(minutes=30)}
    assert (merged.digest_day, merged.weekly_day) == ("2026-10-31", "2026-10-30")


def test_merge_keeps_the_arabic_title_even_from_the_older_record():
    with_arabic = replace(record("Same", at=NOW - timedelta(seconds=30)), title_ar="عنوان")
    without = record("Same")
    first, second = BotState.empty().with_record("k", with_arabic), BotState.empty().with_record("k", without)
    assert merge_states(first, second).records["k"] == with_arabic
    assert merge_states(second, first).records["k"] == with_arabic


def test_without_removed_drops_only_what_the_run_dropped():
    started = BotState.empty().with_record("old", record("Old")).with_record("kept", record("Kept"))
    after_run = BotState.empty().with_record("kept", record("Kept")).with_record("new", record("New"))
    saved = started.with_record("other_run", record("Other"))
    result = without_removed(saved, before=started, after=after_run)
    assert set(result.records) == {"kept", "other_run"}
    assert set(saved.records) == {"old", "kept", "other_run"}
