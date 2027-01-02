"""Quality control of every sweep, by rules: no AI and no quota.

After each run, `check` compares it with the previous ones (config.RUN_HISTORY_FILE, kept on the
sweep-state branch with the rest of the state) and returns what needs a look:
  - warnings: something to fix or decide. A problem repeated over several runs (an account that can't be
    read, posts that keep failing, Instagram's rate limit or the time budget cutting every run short, a Gemini
    model this key can no longer use), a backlog that doesn't go down, a week of posts without a single event, a
    scheduled sweep that stopped coming, stories no reader reads any more, an earlier sweep's data that never reached
    the site (its data PR didn't merge).
  - notices: worth knowing, nothing to do yet. This run's one-off problems, Flash's quota running out,
    accounts without posts for weeks, upcoming events worth a second look (Gemini wasn't confident, or
    doubted the date, or a congress or festival has a single day).

The sweep puts the report at the top of the run's summary on GitHub. The workflow keeps an open "Sweep
health" issue while there are warnings (commenting, so GitHub emails, only when they change) and sends
the report with the health-check ping.
"""

import hashlib
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, TypeAdapter

from . import config, storage
from .changes import EventChange, bounded, counts
from .instagram_usage import ReadsSummary, StopReason
from .merging import title_words
from .models import StoredEvent, StoryNightRecord
from .normalize import MULTI_DOUBT
from .pipeline import RunStats
from .pipeline.base import CANCELLED_PARTICIPLES
from .text import WEEKDAYS, event_dates_label, fold, parse_hhmm

RUNS_PER_DAY = len(config.SWEEP_TIMES)  # three since 9 Oct 2026 (3:00, 6:30 and 21:00)
HISTORY_RUNS = 60 * RUNS_PER_DAY  # runs kept: two months
REPEATED_RUNS = 3  # a problem in this many runs in a row is a pattern, not bad luck
STUCK_RUNS = 4  # pending posts not going down over this many runs: the backlog is stuck
QUIET_RUNS = 7 * RUNS_PER_DAY  # a week of runs...
QUIET_MIN_POSTS = 10  # ...analyzing at least this many posts without finding a single event
INACTIVE_DAYS = 45  # an account without posts for this long may be abandoned
# A scheduled sweep (config.SWEEP_TIMES) finishes within config.SWEEP_WINDOW_HOURS of its time. None finished in that
# window on MISSED_DAYS days in a row: its cron-job.org job stopped (an expired token, a job paused), which
# healthchecks.io's ping can't tell when the other sweeps still run.
MISSED_DAYS = 2
STORY_NIGHTS_FAILED = 3  # story nights in a row with most accounts unread: a reader (outside Meta) stopped working
SHOWN_RUNS = 5  # sweeps linked in the unpublished-data warning; the rest only counted
SHOWN_ACCOUNTS = 5  # named in the lost-stories one; the rest only counted
# Doubts about the date (folded text): the costliest mistake. Its words, a month or a year guessed ("mes deducido"),
# and a weekday that doesn't fit ("dice sábado, pero el 12 es domingo": stories.py).
DATE_DOUBT = re.compile(r"\b(fechas?|dias?|mes|ano|" + "|".join(fold(day) for day in WEEKDAYS) + r")\b")
# Doubts about whether it takes place at all ("cancelado", "aplazada"…: the caption rule's words, pipeline/base.py) or
# in Bogotá (folded text): as costly (normalize.CITY_DOUBT).
PLACE_DOUBT = re.compile(rf"\b(bogota|{CANCELLED_PARTICIPLES})\b")
# Several events in one post read by a lighter model (normalize.MULTI_DOUBT): times and prices may be mixed up.
MULTI_DOUBT_RULE = re.compile(re.escape(fold(MULTI_DOUBT)))
# "@name" in an issue mentions (and notifies) the GitHub user of that name. Instagram handles, and titles or
# doubts quoting them, get an invisible word joiner after the "@": they read the same but ping no one.
MENTION = re.compile(r"@(?=[\w-])")
WORD_JOINER = "⁠"


class RunRecord(BaseModel):
    """One record of state/run_history.json: what a sweep did, in short."""

    finished_at: str
    run_url: str | None = None
    # The site's data as the run found it (unpublished_runs): when it started, when the site's main was last published
    # (its data/meta.json's `generated_at`), and whether the run changed the site's events or archive (the workflow
    # opens a data PR for that). None in records from before 17 Oct 2026.
    started_at: str | None = None
    site_data_at: str | None = None
    data_changed: bool | None = None
    accounts: int
    failed_accounts: list[str]  # couldn't be read
    # Every account the run tried to read (failed ones too). Each account is read about once a day, so a run
    # that didn't try one says nothing about it. Empty in records from before this was kept.
    read_accounts: list[str] = []
    skipped_accounts: list[str]  # its turn, but not reached (its share, or Instagram's limit): first next run
    posts_analyzed: int
    events_new: int
    events_merged: int
    pending: int
    post_errors: int  # posts that failed and are retried next run (accounts that couldn't be read not counted)
    provisional: int
    rate_limited: bool
    out_of_time: bool
    gemini_requests: dict[str, int]  # per Gemini model, and per external provider (the last resort: "groq"…)
    models_unavailable: list[str] = []  # Gemini models this key couldn't use (e.g. taken out of the free tier)
    # The last resort (external.ExternalReport): what each of its models did, those set aside after failing, and
    # the providers turned off (their key, the account's credit).
    external_outcomes: dict[str, dict[str, int]] = {}
    external_quarantined: list[str] = []
    external_problems: dict[str, str] = {}
    instagram_usage: int | None = None  # the highest share of Instagram's quota used during the run
    instagram_usage_detail: dict[str, int] = {}  # its measures: call_count, total_cputime, total_time
    instagram_reads: ReadsSummary | None = None  # Meta's time and the quota's share per read (instagram_usage.py)
    instagram_stop: StopReason | None = None  # why it stopped reading early: our forecast or ceiling, or Meta's limit
    upgrade_changes: dict[str, int] = {}  # what Flash changed in lighter readings (RunStats.upgrade_changes)
    # Provisional posts Flash re-read; the accounts read beyond their turn for them (not in `accounts`, the turn's) and
    # the posts the reads for them didn't return (RunStats.upgraded…).
    upgraded: int = 0
    upgrade_reads: int = 0
    upgrade_misses: int = 0
    # Flash's second opinion on posts the triage ruled out: the posts it read, and those it found an event in
    # (RunStats.triage_checked, triage_misses). 0 in records from before 17 Oct 2026.
    triage_checked: int = 0
    triage_misses: int = 0
    # Batched extraction (config.EXTRACTION_BATCH_POSTS): shared requests answered, posts stored from them, posts read
    # again alone and recorded (RunStats.batch_requests…): what batching saved, and how often its safeguards stepped in.
    batch_requests: int = 0
    batched_posts: int = 0
    batch_rereads: int = 0
    warnings: list[str] = []  # keys of the warnings found (Finding.key)
    # What happened to which event (changes.py), the most telling first: the admin page's history. None in records
    # from before it was kept, and in those older than config.CHANGES_KEPT_RUNS (their counts stay).
    changes: list[EventChange] | None = None
    changes_left_out: int = 0  # beyond config.RUN_CHANGES_KEPT: only counted
    change_counts: dict[str, int] = {}  # how many of each kind, all of them (changes.counts)


_history_adapter = TypeAdapter(list[RunRecord])


def load_history() -> list[RunRecord]:
    return _history_adapter.validate_python(storage.read_json(config.RUN_HISTORY_FILE, []))


def save_history(history: list[RunRecord]) -> None:
    """The latest HISTORY_RUNS runs; the changes' lists only for the latest config.CHANGES_KEPT_RUNS (the history
    shows the latest few), so the file stays small."""
    kept = history[-HISTORY_RUNS:]
    older = len(kept) - config.CHANGES_KEPT_RUNS
    kept = [run.model_copy(update={"changes": None}) if i < older else run for i, run in enumerate(kept)]
    storage.write_json(config.RUN_HISTORY_FILE, _history_adapter.dump_python(kept, mode="json"))


@dataclass(frozen=True)
class SiteData:
    """The site's data around a sweep (commands/sweep.py): when the sweep started, when the data it started from was
    published (storage.published_at), and whether the sweep changed it (storage.data_fingerprint)."""

    started_at: datetime
    published_at: str | None
    changed: bool


def record_of(
    stats: RunStats, followed: list[str], run_url: str | None = None, site: SiteData | None = None
) -> RunRecord:
    failed = [account for account, s in stats.by_account.items() if s.fetch_failed]
    changes, left_out = bounded(stats.changes.values())
    return RunRecord(
        finished_at=config.now_bogota().isoformat(timespec="seconds"),
        run_url=run_url,
        started_at=site.started_at.isoformat(timespec="seconds") if site else None,
        site_data_at=site.published_at if site else None,
        data_changed=site.changed if site else None,
        accounts=stats.accounts,
        failed_accounts=failed,
        read_accounts=sorted(stats.by_account),
        skipped_accounts=[account for account in stats.due_accounts if account not in stats.by_account],
        posts_analyzed=stats.posts_analyzed,
        events_new=stats.events_new,
        events_merged=stats.events_merged,
        pending=stats.pending,
        post_errors=max(stats.errors - len(failed), 0),
        provisional=stats.provisional,
        rate_limited=stats.rate_limited,
        out_of_time=stats.out_of_time,
        gemini_requests=stats.gemini_requests,
        models_unavailable=stats.models_unavailable,
        external_outcomes=stats.external.outcomes,
        external_quarantined=stats.external.quarantined,
        external_problems=stats.external.problems,
        instagram_usage=stats.instagram_usage,
        instagram_usage_detail=stats.instagram_usage_detail,
        instagram_reads=stats.instagram_reads,
        instagram_stop=stats.instagram_stop,
        upgrade_changes=dict(stats.upgrade_changes),
        upgraded=stats.upgraded,
        upgrade_reads=stats.upgrade_reads,
        upgrade_misses=stats.upgrade_misses,
        triage_checked=stats.triage_checked,
        triage_misses=stats.triage_misses,
        batch_requests=stats.batch_requests,
        batched_posts=stats.batched_posts,
        batch_rereads=stats.batch_rereads,
        changes=changes,
        changes_left_out=left_out,
        change_counts=counts(stats.changes.values()),
    )


@dataclass(frozen=True)
class Finding:
    level: Literal["warning", "notice"]
    key: str  # what the problem is, without counts: the same problem isn't reported as new every run
    text: str  # Markdown


def _streak(
    runs: list[RunRecord], happened: Callable[[RunRecord], bool], applies: Callable[[RunRecord], bool] | None = None
) -> int:
    """How many of the latest runs, in a row, had it. Runs it doesn't apply to (`applies`) are skipped."""
    count = 0
    for run in reversed(runs):
        if applies is not None and not applies(run):
            continue
        if not happened(run):
            break
        count += 1
    return count


def _repeated(
    runs: list[RunRecord],
    happened: Callable[[RunRecord], bool],
    key: str,
    warning: str,
    notice: str,
    applies: Callable[[RunRecord], bool] | None = None,
) -> list[Finding]:
    """A warning when it happened in REPEATED_RUNS runs in a row (among those it applies to), a notice when
    only in this one."""
    streak = _streak(runs, happened, applies)
    if streak >= REPEATED_RUNS:
        return [Finding("warning", key, warning.format(runs=streak))]
    return [Finding("notice", key, notice)] if streak else []


def _model_findings(runs: list[RunRecord], run: RunRecord) -> list[Finding]:
    """What the run says about the AI models: Gemini models the key can't use, Flash out of quota (provisional
    reads), and the last resort (Groq, OpenRouter): used (Gemini ran out) or refused."""
    findings: list[Finding] = []
    unavailable = ", ".join(run.models_unavailable)
    # Each role has several models (config.py): the next one reads meanwhile. Only with every Flash of the extraction
    # gone does the lite-only mode make sense.
    no_flash = bool(config.EXTRACTION_MODELS) and set(config.EXTRACTION_MODELS) <= set(run.models_unavailable)
    advice = (
        "No Flash is left for the extraction: to read with Flash-Lite as final results, set the repository variable "
        "GEMINI_LITE_ONLY to 1 (docs/ARCHITECTURE.md, Gemini)."
        if no_flash
        else "The next model of the same role reads meanwhile; take it out of config.py's model lists."
    )
    findings += _repeated(
        runs,
        lambda r: bool(r.models_unavailable),
        # The models in the key: another one going (the last Flash, with other advice) changes the fingerprint and is
        # announced; until 12 Nov 2026 the issue's text changed without a comment.
        f"models-unavailable:{','.join(sorted(run.models_unavailable))}",
        f"Gemini said this key can't use {unavailable} in the last {{runs}} runs: did Google drop it? {advice}",
        f"Gemini said this key can't use {unavailable} this run (asked again after midnight Pacific, when the "
        "quotas reset).",
    )

    findings += _external_findings(runs, run)

    if run.provisional:
        findings.append(
            Finding(
                "notice",
                "provisional",
                f"{run.provisional} posts were read without this generation's Flash (out of quota, busy, or kept "
                "for a later sweep today): by an older Flash, Flash-Lite or the last resort, re-read with Flash on "
                "later runs.",
            )
        )
    findings += _triage_findings(runs, run)
    return findings


def _triage_findings(runs: list[RunRecord], run: RunRecord) -> list[Finding]:
    """A notice when Flash's second opinion found an event the triage had ruled out this run, and
    config.TRIAGE_MISSES_NOTICE of them in the last config.TRIAGE_MISS_RUNS runs: one may be bad luck, a few say the
    triage's "no" loses events."""
    if not run.triage_misses:
        return []
    recent = runs[-config.TRIAGE_MISS_RUNS :]
    misses, checked = sum(r.triage_misses for r in recent), sum(r.triage_checked for r in recent)
    if misses < config.TRIAGE_MISSES_NOTICE:
        return []
    return [
        Finding(
            "notice",
            "triage-misses",
            f"Flash found events in {misses} of the {checked} posts it checked after the triage ruled them out, in "
            f"the last {len(recent)} runs: the triage (Flash-Lite) loses events. Look at those posts (`admin why`) "
            "and the triage's prompt (docs/ARCHITECTURE.md, 7.1).",
        )
    ]


def _external_findings(runs: list[RunRecord], run: RunRecord) -> list[Finding]:
    """The last resort: a provider turned off this run (a warning when it was in REPEATED_RUNS runs in a row), and a
    notice when it was used at all: Gemini ran out."""
    findings: list[Finding] = []
    for provider in config.EXTERNAL_PROVIDERS:
        if (problem := run.external_problems.get(provider.name)) is None:
            continue

        def turned_off(r: RunRecord, name: str = provider.name) -> bool:
            return name in r.external_problems

        findings += _repeated(
            runs,
            turned_off,
            f"external-off:{provider.name}",
            f"{provider.name}, a last resort, was turned off in the last {{runs}} runs ({problem}): check the "
            f"{provider.key_env} secret and the account, or delete the secret to stop using it.",
            f"{provider.name}, a last resort, was turned off this run ({problem}).",
        )
    requests = {p.name: count for p in config.EXTERNAL_PROVIDERS if (count := run.gemini_requests.get(p.name))}
    if requests:
        outcomes = "; ".join(
            f"`{label}` " + ", ".join(f"{kind} {count}" for kind, count in counts.items())
            for label, counts in run.external_outcomes.items()
        )
        aside = f" Set aside after failing: {', '.join(run.external_quarantined)}." if run.external_quarantined else ""
        findings.append(
            Finding(
                "notice",
                "external",
                "Gemini's quotas ran out: the last resort took "
                + ", ".join(f"{count} {name} requests" for name, count in requests.items())
                + (f" ({outcomes})" if outcomes else "")
                + f".{aside} It only extracts, and its reads are provisional (read again with Gemini later: Flash, "
                "or Flash-Lite's triage first for a post it found no event in); `admin why` shows the model.",
            )
        )
    return findings


def _quota_stop(run: RunRecord) -> str:
    """Why a run stopped reading accounts, and how its reads went: "the next read would have passed 98%; Meta took a
    median 4.3 s a read, 3.4% of the quota each"."""
    why = (
        "Meta's own rate limit"
        if run.instagram_stop == "meta"
        else f"the next read would have passed {config.INSTAGRAM_USAGE_CEILING}%"
    )
    if reads := run.instagram_reads:
        why += f"; Meta took a median {reads.median_seconds:.1f} s a read"
        if reads.mean_cost is not None:
            why += f", {reads.mean_cost:.1f}% of the quota each"
    return why


def missed_sweeps(runs: list[RunRecord], now: datetime) -> list[str]:
    """The scheduled times (config.SWEEP_TIMES) with no run finishing within config.SWEEP_WINDOW_HOURS of them on each
    of the last MISSED_DAYS days whose window has passed. A time the history doesn't reach back to isn't judged, nor one
    newer than those days (config.SWEEP_TIMES_SINCE: a time just added)."""
    finished = [datetime.fromisoformat(run.finished_at) for run in runs]
    if not finished:
        return []
    oldest, window = min(finished), timedelta(hours=config.SWEEP_WINDOW_HOURS)
    missed = []
    for clock in config.SWEEP_TIMES:
        # A run in today's window, still open, shows the time works again: until 12 Nov 2026 the 6:30 sweep back
        # after two failed mornings (4 Nov) reported its own time missed.
        today_start = datetime.combine(now.astimezone(config.BOGOTA_TZ).date(), parse_hhmm(clock), config.BOGOTA_TZ)
        if now < today_start + window and any(today_start <= moment <= now for moment in finished):
            continue
        starts: list[datetime] = []
        day = now.astimezone(config.BOGOTA_TZ).date()
        while len(starts) < MISSED_DAYS:
            start = datetime.combine(day, parse_hhmm(clock), config.BOGOTA_TZ)
            if start + window <= now:
                starts.append(start)
            day -= timedelta(days=1)
        since = config.SWEEP_TIMES_SINCE.get(clock)
        if starts[-1] < oldest or (since and starts[-1].date() < date.fromisoformat(since)):
            continue
        if not any(start <= moment < start + window for start in starts for moment in finished):
            missed.append(clock)
    return missed


def _missed_sweep_findings(runs: list[RunRecord], run: RunRecord) -> list[Finding]:
    """A warning for each scheduled time no sweep came at lately (missed_sweeps), judged as of this run's end."""
    return [
        Finding(
            "warning",
            f"missed-sweep:{clock}",
            f"No sweep finished at {clock} (Bogotá) on the last {MISSED_DAYS} days: did those runs fail (the "
            f"workflow's runs), or has {config.SWEEP_TRIGGER} stopped starting it? docs/ARCHITECTURE.md, section 15.",
        )
        for clock in missed_sweeps(runs, datetime.fromisoformat(run.finished_at))
    ]


def changed_site_data(run: RunRecord) -> bool:
    """Whether the run changed the site's events or archive, so the workflow opened a data PR for it (or tried to).
    Records from before 17 Oct 2026 don't say: those with new or merged events did."""
    return run.data_changed if run.data_changed is not None else bool(run.events_new or run.events_merged)


def unpublished_runs(run: RunRecord, history: list[RunRecord]) -> list[RunRecord]:
    """The earlier sweeps whose data never reached the site, as `run` found the site when it started (oldest first):
    they changed its events (changed_site_data), they ended at least config.DATA_PUBLISH_MARGIN_MINUTES before `run`
    started (time for their data PR's `ci` and merge), and the site's data (`run.site_data_at`) is older than their end
    by more than that too (a sweep writes meta.json a moment before it ends). Empty when `run` didn't record the site's
    data (older records, a run without the site checked out)."""
    if run.site_data_at is None or run.started_at is None:
        return []
    published = datetime.fromisoformat(run.site_data_at)
    started = datetime.fromisoformat(run.started_at)
    margin = timedelta(minutes=config.DATA_PUBLISH_MARGIN_MINUTES)
    return [
        earlier
        for earlier in history
        if changed_site_data(earlier)
        and published + margin < datetime.fromisoformat(earlier.finished_at) <= started - margin
    ]


def _moment(iso: str) -> str:
    """ "11 Oct 06:58", in Bogotá."""
    moment = datetime.fromisoformat(iso).astimezone(config.BOGOTA_TZ)
    return f"{moment.day} {moment:%b %H:%M}"


def _unpublished_findings(run: RunRecord, history: list[RunRecord]) -> list[Finding]:
    """A warning when earlier sweeps' data never reached the site (unpublished_runs): their data PR didn't merge. The
    wait for an open data PR (the workflow's step 1b) should stop the next run first; this catches what it misses (it
    saw none for a week, 10-17 Oct 2026) and a data PR closed without merging."""
    missing = unpublished_runs(run, history)
    if not missing or run.site_data_at is None:
        return []
    shown = [f"[{_moment(r.finished_at)}]({r.run_url})" if r.run_url else _moment(r.finished_at) for r in missing]
    more = f" and {len(missing) - SHOWN_RUNS} more" if len(missing) > SHOWN_RUNS else ""
    sweeps = "1 sweep" if len(missing) == 1 else f"{len(missing)} sweeps"
    return [
        Finding(
            "warning",
            "unpublished-data",
            f"The site's data is from {_moment(run.site_data_at)} (Bogotá; data/meta.json on its main when this run "
            f"started), but {sweeps} changed events after that and their data never reached the site: "
            f"{', '.join(shown[:SHOWN_RUNS])}{more}. Did a data PR not merge? Look at the site repository's "
            f"[open `data` PRs]({config.SITE_DATA_PRS_URL}): fix what `ci` says and merge them, oldest first "
            "(docs/ARCHITECTURE.md, section 15).",
        )
    ]


def stories_findings(nights: list[StoryNightRecord]) -> list[Finding]:
    """Whether the stories read by themselves (pipeline/story_night.py) still are. Two things, of the last night:
    - Accounts unread: the readers are services outside Meta that can stop working any day. A warning when the last
      STORY_NIGHTS_FAILED nights left most of their accounts unread; a notice when only the last one did.
    - Stories lost: a reader gave them, Gemini never read them, and they're gone by the next night. A warning when its
      quota or the run's time ended (it will again), else a notice (a picture that never loaded). Until 1 Jan 2027 only
      the first was judged: 80 stories of 38 accounts were lost on 31 Dec 2026, and nothing said so.
    Judged by the sweeps after them."""

    def failed(night: StoryNightRecord) -> bool:
        return night.due > 0 and 2 * night.unread > night.due

    if not nights:
        return []
    last = nights[-STORY_NIGHTS_FAILED:]
    night = last[-1]
    why = "; ".join(night.problems[:3]) or "see the run's log"
    findings = []
    if failed(night):
        lasting = len(last) == STORY_NIGHTS_FAILED and all(failed(item) for item in last)
        text = f"{night.unread} of {night.due} accounts' stories weren't read on {night.at[:10]} ({why})"
        findings.append(
            Finding(
                "warning",
                "stories-unread",
                f"{text}, and neither were most of them the {STORY_NIGHTS_FAILED - 1} nights before: did a reader "
                "(RapidAPI, Apify) change, or its key or free plan end? docs/ARCHITECTURE.md, section 3.11.",
            )
            if lasting
            else Finding("notice", "stories-unread", f"{text}: the accounts are tried again on the next story night.")
        )
    if night.lost:
        names = [f"@{account}" for account in night.lost]
        more = f" and {len(names) - SHOWN_ACCOUNTS} more" if len(names) > SHOWN_ACCOUNTS else ""
        findings.append(
            Finding(
                "warning" if night.out_of_time else "notice",
                "stories-lost",
                f"{sum(night.lost.values())} stories fetched on {night.at[:10]} were never read, and a story lasts a "
                f"day: {', '.join(names[:SHOWN_ACCOUNTS])}{more} ({why}). docs/ARCHITECTURE.md, section 6.4.",
            )
        )
    return findings


def check(
    run: RunRecord,
    history: list[RunRecord],
    stats: RunStats,
    today: date,
    swept: Collection[str] | None = None,
    story_nights: list[StoryNightRecord] | None = None,
) -> list[Finding]:
    """What this run (with the ones before it) says needs a look. Warnings first. `swept`: the accounts in
    accounts.txt (None: every account the history names). `story_nights`: the latest nights' stories."""
    runs = [*history, run]
    findings: list[Finding] = []

    # An account keeps its warning in the runs between its tries (once a day, or a week for a dormant one): until 12
    # Nov 2026 the next run, which didn't read it, had none, and the workflow closed the issue "All clear" (#226,
    # #229, #232, #233, each the same morning). Only the warning, and only while it's still in accounts.txt.
    failed_before = {account for r in history for account in r.failed_accounts} - set(run.failed_accounts)
    carried_over = sorted(failed_before if swept is None else failed_before & set(swept))
    for account in [*run.failed_accounts, *carried_over]:
        carried = account not in run.failed_accounts

        def failed(r: RunRecord, account: str = account) -> bool:
            return account in r.failed_accounts

        def tried(r: RunRecord, account: str = account) -> bool:
            # Older records don't list what was read: they count, as before. A run that read no account (a 6:30
            # sweep with nobody due, every other day since 5 Nov 2026) didn't try it either: until 12 Nov it broke
            # the streak, so an account failing on each of its tries rarely reached the warning.
            older = r.accounts > 0 and not r.read_accounts
            return older or account in r.read_accounts or account in r.failed_accounts

        account_findings = _repeated(
            runs,
            failed,
            f"fetch:{account}",
            f"@{account} couldn't be read in the last {{runs}} tries: renamed, private or no longer a "
            "business or creator account? Check it on Instagram and update accounts.txt.",
            f"@{account} couldn't be read this run (it's tried again on its next turn).",
            applies=tried,
        )
        findings += [finding for finding in account_findings if not carried or finding.level == "warning"]
    findings += _repeated(
        runs,
        lambda r: r.rate_limited,
        "rate-limit",
        "Instagram's hourly quota stopped the last {runs} runs early: the accounts after it waited each time. "
        "Too many accounts for the app's hourly quota, or is Meta slow (each run's seconds per read, in `admin "
        "status`)?",
        f"Instagram's hourly quota stopped this run early ({_quota_stop(run)}): {len(run.skipped_accounts)} accounts "
        "wait for the next one.",
    )
    findings += _repeated(
        runs,
        lambda r: r.out_of_time,
        "time-budget",
        f"The last {{runs}} runs used their whole time budget ({config.MAX_RUN_MINUTES} min): "
        "posts keep waiting. Is the backlog of new accounts too big?",
        f"This run used its whole time budget ({config.MAX_RUN_MINUTES} min): the rest waits for the next one.",
    )
    findings += _repeated(
        runs,
        lambda r: r.post_errors > 0,
        "post-errors",
        f"Posts failed in each of the last {{runs}} runs ({run.post_errors} this run): Gemini rejections, "
        "image downloads or unexpected errors. See the run's log.",
        f"{run.post_errors} posts failed this run (tried again next run). See the run's log.",
    )

    backlog = runs[-STUCK_RUNS:]
    if len(backlog) == STUCK_RUNS and all(r.pending for r in backlog) and run.pending >= backlog[0].pending:
        findings.append(
            Finding(
                "warning",
                "backlog-stuck",
                f"{run.pending} posts are waiting and the backlog hasn't gone down in {STUCK_RUNS} runs: "
                "the daily Gemini quota or the time budget is too small for the accounts followed.",
            )
        )
    elif run.pending:
        findings.append(Finding("notice", "pending", f"{run.pending} posts wait for the next run (quota or time)."))

    quiet = runs[-QUIET_RUNS:]
    quiet_posts = sum(r.posts_analyzed for r in quiet)
    found_nothing = not any(r.events_new or r.events_merged for r in quiet)
    if len(quiet) == QUIET_RUNS and found_nothing and quiet_posts >= QUIET_MIN_POSTS:
        findings.append(
            Finding(
                "warning",
                "no-events",
                f"No events found in the last {QUIET_RUNS} runs (a week) although {quiet_posts} posts were "
                "analyzed: are triage or extraction rejecting everything? Check the prompts.",
            )
        )

    findings += _model_findings(runs, run)
    findings += _missed_sweep_findings(runs, run)
    findings += _unpublished_findings(run, history)
    findings += stories_findings(story_nights or [])

    for account, s in stats.by_account.items():
        if s.fetch_failed:
            continue
        if s.latest_post is None:
            findings.append(Finding("notice", f"inactive:{account}", f"@{account} has no posts at all."))
        elif (days := (today - date.fromisoformat(s.latest_post)).days) >= INACTIVE_DAYS:
            findings.append(
                Finding(
                    "notice",
                    f"inactive:{account}",
                    f"@{account} hasn't posted in {days} days: still active? Remove it from accounts.txt if not.",
                )
            )

    return sorted(findings, key=lambda finding: finding.level != "warning")


SINGLE_DAY_DOUBT = "un solo día: ¿faltan fechas?"  # a congress or festival usually lasts several days


def possible_duplicates(events: list[StoredEvent]) -> dict[str, str]:
    """Events that may be one event listed twice, which the merging rules didn't join: the same account and day,
    from different posts, with a distinctive title word in common. By id, the other one's title. Only for review:
    merging.merge_duplicates repairs what the rules can tell; this catches a new pattern before visitors do."""
    twins: dict[str, str] = {}
    for index, event in enumerate(events):
        for other in events[index + 1 :]:
            if event.account != other.account or not event.date or event.date != other.date:
                continue
            if {m.post_id for m in event.media} & {m.post_id for m in other.media}:
                continue  # one post announcing two events
            if title_words(event.title) & title_words(other.title):
                twins.setdefault(event.id, other.title)
                twins.setdefault(other.id, event.title)
    return twins


def review_reasons(event: StoredEvent, twins: dict[str, str] | None = None) -> list[str]:
    """Why an event is worth a second look (empty: it isn't): its doubts when Gemini wasn't confident or doubted
    the date, whether it's in Bogotá or whether it was cancelled, a congress or festival dated on one day only
    (its other days may be missing), and a possible duplicate (`twins`: possible_duplicates)."""
    reasons = []
    if twins and event.id in twins:
        reasons.append(f"¿el mismo evento que «{twins[event.id]}»?")
    serious = (DATE_DOUBT, PLACE_DOUBT, MULTI_DOUBT_RULE)
    if event.confidence != "high" or any(rule.search(fold(doubt)) for doubt in event.doubts for rule in serious):
        reasons += event.doubts or ["no details"]
    if event.event_type in ("congress", "festival") and not event.end_date:
        reasons.append(SINGLE_DAY_DOUBT)
    return reasons


def events_to_review(events: list[StoredEvent], today: date) -> list[StoredEvent]:
    """Upcoming events (until their last day) worth a second look (review_reasons), possible duplicates included."""
    upcoming = [event for event in events if (event.last_day or "") >= today.isoformat()]
    twins = possible_duplicates(upcoming)
    return [event for event in upcoming if review_reasons(event, twins)]


def fingerprint(findings: list[Finding]) -> str:
    """Identifies the set of warnings: it changes only when a warning appears or goes away."""
    keys = sorted(finding.key for finding in findings if finding.level == "warning")
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:12]


def report_markdown(findings: list[Finding], review: list[StoredEvent], run_url: str | None = None) -> str:
    """The health section: on the run's summary page, in the health issue and with the health-check ping."""
    warnings = [finding for finding in findings if finding.level == "warning"]
    notices = [finding for finding in findings if finding.level == "notice"]
    lines = ["## Health", ""]
    if not findings and not review:
        lines.append("✅ Nothing to look at.")
    if warnings:
        lines += ["### ⚠️ Warnings", "", *(f"- {finding.text}" for finding in warnings), ""]
    if notices:
        lines += ["### Notices", "", *(f"- {finding.text}" for finding in notices), ""]
    if review:
        twins = possible_duplicates(review)
        lines += [
            "### Events to review",
            "",
            "Gemini wasn't confident about them or doubted the date or the city, a lighter model read several events "
            "in one post, a congress or festival has a single day, or two of an account's events that day may be one:",
            "",
        ]
        for event in review:
            reasons = "; ".join(review_reasons(event, twins))
            link = f"[{event.title}]({event.media[0].permalink})" if event.media else event.title
            when = event_dates_label(event.date, event.end_date, event.session_dates)
            lines.append(f"- {when} · {link} (@{event.account}, {event.confidence} confidence): {reasons}")
        lines.append("")
    if run_url:
        lines += [f"[Run log]({run_url})", ""]
    text = MENTION.sub("@" + WORD_JOINER, "\n".join(lines))
    return f"{text}\n<!-- health-fingerprint: {fingerprint(findings)} -->\n"
