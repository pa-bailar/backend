"""stories: publish the events the accounts announce only in their stories (pipeline/story_night.py).

Usage (from the repository root):
    .venv\\Scripts\\python -m pa_bailar stories                      # tonight's accounts, if it's a night for it
    .venv\\Scripts\\python -m pa_bailar stories elbar otracuenta     # only these accounts, whatever the day
    .venv\\Scripts\\python -m pa_bailar stories --tonight            # says if it's a night for it; reads nothing

The sweep workflow runs it in a job of its own (`stories`), after the evening sweep's has published: in the same run, so
nothing else has to start it. It does nothing on the other nights, or without a reader's key (RAPIDAPI_KEY,
APIFY_TOKEN). RUN_STARTED_AT (ISO): when that run started, which says how long the night may take
(story_turns.reading_ends).
"""

import argparse
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from pa_bailar import changes, config, storage
from pa_bailar.commands.sweep import run_url
from pa_bailar.extraction import EventExtractor
from pa_bailar.logs import setup_logging
from pa_bailar.models import StoryNightRecord
from pa_bailar.pipeline import Sweep
from pa_bailar.story_readers import readers_from_env
from pa_bailar.story_turns import reading_ends, story_night

log = logging.getLogger(__name__)


def night_counts(night: StoryNightRecord) -> str:
    """What the night did, in short: the log's last line and the run page's summary."""
    readers = ", ".join(f"{count} by {name}" for name, count in night.read.items()) or "none"
    return " · ".join(
        [
            f"{night.due} accounts ({readers}; {night.unread} left for the next night)",
            f"{sum(night.lost.values())} stories without an answer",
            f"{night.stories} stories, {night.announcing} announce an event",
            f"{night.known} already on the site",
            f"{night.events_new} new events",
            f"{night.events_merged} merged into existing events",
            f"{night.left_out} not published",
        ]
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m pa_bailar stories", description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "accounts", nargs="*", help="only these accounts, whatever the day (they must be in accounts.txt)"
    )
    parser.add_argument(
        "--tonight", action="store_true", help="only print stories=true or stories=false (a step's output on GitHub)"
    )
    args = parser.parse_args(argv)
    if args.tonight:
        print(f"stories={'true' if story_night(config.now_bogota()) else 'false'}")
        return
    setup_logging()

    readers = readers_from_env()
    if not readers or (not args.accounts and story_night(config.now_bogota()) is None):
        log.info("Stories: %s", "no reader's key is set" if not readers else "not one of their nights")
        return
    accounts = [account.lstrip("@").lower() for account in args.accounts]
    if unknown := [account for account in accounts if account not in storage.read_accounts()]:
        raise SystemExit(f"Not in accounts.txt: {', '.join(unknown)}")

    started = config.optional_env("RUN_STARTED_AT")
    now = config.now_bogota()
    ends = reading_ends(now, datetime.fromisoformat(started) if started else None)
    log.info("Stories: until %s at the latest", f"{ends.astimezone(config.BOGOTA_TZ):%H:%M}")
    deadline = time.monotonic() + (ends - now).total_seconds()
    extractor = EventExtractor(config.require_env("GEMINI_API_KEY"), deadline=deadline)
    extractor.pool.busy_pauses = dict.fromkeys(config.LITE_MODELS, config.STORY_LITE_PAUSE_SECONDS)
    sweep = Sweep(lookback_days=config.DEFAULT_LOOKBACK_DAYS, extractor=extractor)
    night = sweep.read_stories(readers, accounts)
    if night is None:
        return
    night.run_url = run_url()
    state = storage.load_stories_state()
    state.nights[-1].run_url = night.run_url
    storage.save_stories_state(state)
    changes.record_admin_run("stories", None, sweep.stats.changes.values(), night.run_url)
    log.info("\nStories: %s. Gemini requests: %s", night_counts(night), sweep.stats.gemini_requests or "none")
    log.info("   minutes: %s", night.minutes)
    if night.lost:
        log.info("   without an answer: %s", ", ".join(f"@{name} ({count})" for name, count in night.lost.items()))
    for problem in night.problems:
        log.info("   problem: %s", problem)
    if summary_file := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_file).open("a", encoding="utf-8") as file:
            file.write(f"## Stories\n\n{night_counts(night)}\n\n" + "".join(f"- {p}\n" for p in night.problems))


if __name__ == "__main__":
    main()
