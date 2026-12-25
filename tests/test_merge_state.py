import subprocess
import sys
from datetime import timedelta

from newsbot.merge_state import main
from newsbot.state import BotState, PostedRecord, load_state, save_state
from tests.helpers import NOW


def state_with(*keys, topic="AI", at=NOW):
    state = BotState.empty()
    for key in keys:
        state = state.with_record(key, PostedRecord(at=at, title=key, topic=topic, status="posted"))
    return state


def files(tmp_path):
    return tmp_path / "started_from.json", tmp_path / "this_run.json", tmp_path / "posted.json"


def merge(base, ours, saved):
    return main([str(base), str(ours), str(saved)])


def test_this_runs_stories_are_added_to_the_saved_list(tmp_path):
    base, ours, saved = files(tmp_path)
    save_state(base, state_with("old_news"))
    save_state(ours, state_with("old_news", "new", topic="Tech"))
    save_state(saved, state_with("old_news", "other_run"))
    assert merge(base, ours, saved) == 0
    merged = load_state(saved)
    assert set(merged.records) == {"old_news", "new", "other_run"}
    assert set(merged.topic_last_posted) == {"AI", "Tech"}
    assert set(load_state(ours).records) == {"old_news", "new"}


def test_stories_this_run_dropped_for_being_old_stay_dropped(tmp_path):
    base, ours, saved = files(tmp_path)
    started = state_with("recent").with_record(
        "old", PostedRecord(at=NOW - timedelta(days=30), title="old", topic="AI", status="posted")
    )
    save_state(base, started)
    save_state(saved, started)
    this_run = load_state(base).pruned(NOW, retention_days=7)
    save_state(ours, this_run.with_record("new", state_with("new").records["new"]))
    assert merge(base, ours, saved) == 0
    assert set(load_state(saved).records) == {"recent", "new"}


def test_without_the_starting_list_nothing_is_dropped(tmp_path):
    base, ours, saved = files(tmp_path)
    save_state(ours, state_with("new"))
    save_state(saved, state_with("other_run"))
    assert merge(base, ours, saved) == 0
    assert set(load_state(saved).records) == {"new", "other_run"}


def test_an_unreadable_starting_list_drops_nothing(tmp_path, caplog):
    base, ours, saved = files(tmp_path)
    base.write_text("{broken", encoding="utf-8")
    save_state(ours, state_with("new"))
    save_state(saved, state_with("other_run"))
    assert merge(base, ours, saved) == 0
    assert set(load_state(saved).records) == {"new", "other_run"}
    assert "could not be read" in caplog.text


def test_a_missing_saved_list_becomes_this_runs_list(tmp_path):
    base, ours, _ = files(tmp_path)
    saved = tmp_path / "data" / "posted.json"
    save_state(ours, state_with("new"))
    assert merge(base, ours, saved) == 0
    assert set(load_state(saved).records) == {"new"}


def test_an_unreadable_saved_list_is_replaced_by_this_runs_list(tmp_path, caplog):
    base, ours, saved = files(tmp_path)
    save_state(ours, state_with("new"))
    saved.write_text("<<<<<<< not json", encoding="utf-8")
    assert merge(base, ours, saved) == 0
    assert set(load_state(saved).records) == {"new"}
    assert "could not be read" in caplog.text


def test_an_unreadable_list_from_this_run_changes_nothing(tmp_path, caplog):
    base, ours, saved = files(tmp_path)
    ours.write_text("{broken", encoding="utf-8")
    save_state(saved, state_with("kept"))
    before = saved.read_bytes()
    assert merge(base, ours, saved) == 2
    assert saved.read_bytes() == before
    assert "could not be read" in caplog.text


def test_a_missing_list_from_this_run_changes_nothing(tmp_path, caplog):
    base, ours, saved = files(tmp_path)
    save_state(saved, state_with("kept"))
    before = saved.read_bytes()
    assert merge(base, ours, saved) == 2
    assert saved.read_bytes() == before
    assert "not found" in caplog.text


def test_wrong_arguments_change_nothing(tmp_path, caplog):
    assert main([str(tmp_path / "a.json"), str(tmp_path / "b.json")]) == 2
    assert "Usage" in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_it_loads_no_outside_packages():
    """The save job holds a token that can push to the repository, so this imports nothing from PyPI."""
    code = (
        "import sys, newsbot.merge_state; "
        "print(sorted(m for m in ('requests', 'feedparser', 'PIL', 'yaml', 'dotenv') if m in sys.modules))"
    )
    result = subprocess.run(  # noqa: S603 - fixed code, run with this test's own Python
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    assert result.stdout.strip() == "[]"
