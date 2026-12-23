"""Shared test setup: every test writes to a temporary folder, never to the real data/ or state/."""

from tests import shifted_clock

shifted_clock.shift()  # before anything below imports datetime (CLOCK_AT: the suite at another date)

import pytest  # noqa: E402

from pa_bailar import config  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "FLYERS_DIR", tmp_path / "data" / "flyers")
    monkeypatch.setattr(config, "PREVIEWS_DIR", tmp_path / "data" / "previews")
    monkeypatch.setattr(config, "ARCHIVE_DIR", tmp_path / "data" / "archive")
    monkeypatch.setattr(config, "ARCHIVE_FLYERS_DIR", tmp_path / "data" / "archive" / "flyers")
    monkeypatch.setattr(config, "EVENTS_FILE", tmp_path / "data" / "events.json")
    monkeypatch.setattr(config, "META_FILE", tmp_path / "data" / "meta.json")
    monkeypatch.setattr(config, "PROCESSED_POSTS_FILE", tmp_path / "state" / "processed_posts.json")
    monkeypatch.setattr(config, "ACCOUNT_STATE_FILE", tmp_path / "state" / "accounts.json")
    monkeypatch.setattr(config, "GEMINI_USAGE_FILE", tmp_path / "state" / "gemini_usage.json")
    monkeypatch.setattr(config, "EXTERNAL_USAGE_FILE", tmp_path / "state" / "external_usage.json")
    monkeypatch.setattr(config, "RUN_HISTORY_FILE", tmp_path / "state" / "run_history.json")
    monkeypatch.setattr(config, "HIDDEN_EVENTS_FILE", tmp_path / "state" / "hidden_events.json")
    monkeypatch.setattr(config, "ADMIN_RUNS_FILE", tmp_path / "state" / "admin_runs.json")
    monkeypatch.setattr(config, "STORIES_FILE", tmp_path / "state" / "stories.json")
    monkeypatch.setattr(config, "ACCOUNTS_FILE", tmp_path / "accounts.txt")
    for key in ("RAPIDAPI_KEY", "APIFY_TOKEN"):  # from a local .env: no test may reach the story readers
        monkeypatch.delenv(key, raising=False)
    for provider in config.EXTERNAL_PROVIDERS:  # keys from a local .env: no test may reach Groq or OpenRouter
        monkeypatch.delenv(provider.key_env, raising=False)
    return tmp_path
