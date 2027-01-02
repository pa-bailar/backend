"""Whose stories are read on which night, and how much of each reader's month a night may use. Pure: no network, no
files (tests/test_story_turns.py).

The nights are the evening sweep's on config.STORY_NIGHTS. The accounts whose stories announced an event lately (the
active ones) have their turn on every one of them, and the others on the full night, so the free plans last the month;
an account moves between the two by what its own stories announce. A reader's month is spent with the active accounts'
coming nights kept aside: a long list on one night never leaves them without reads at the end of the month."""

from collections.abc import Iterable
from datetime import date, datetime, timedelta

from . import config
from .models import ReaderLeft, StoriesState, StoryAccount
from .text import parse_hhmm


def _starts(night: date) -> datetime:
    """When a night's evening sweep starts, a little early (config.LATER_SWEEP_MARGIN_MINUTES)."""
    last = max(parse_hhmm(clock) for clock in config.SWEEP_TIMES)
    return datetime.combine(night, last, config.BOGOTA_TZ) - timedelta(minutes=config.LATER_SWEEP_MARGIN_MINUTES)


def story_night(now: datetime) -> date | None:
    """The night (its evening sweep's day) a run at `now` belongs to, when the stories are read on it: from the evening
    sweep's start to config.STORY_NIGHT_HOURS later (a slow sweep can end past midnight). None otherwise."""
    local = now.astimezone(config.BOGOTA_TZ)
    window = timedelta(hours=config.STORY_NIGHT_HOURS, minutes=config.LATER_SWEEP_MARGIN_MINUTES)
    for night in (local.date(), local.date() - timedelta(days=1)):
        if _starts(night) <= local < _starts(night) + window and night.weekday() in config.STORY_NIGHTS:
            return night
    return None


def reading_ends(now: datetime, run_started: datetime | None = None) -> datetime:
    """When the night's last Gemini request may start, so nobody waits for the run longer than they can: an owner's
    request made as the run started (`run_started`, `now` by default), and the next sweep, both less what comes after
    the reading (config.STORIES_CLOSING_MINUTES)."""
    local = now.astimezone(config.BOGOTA_TZ)
    waits = (run_started or now) + timedelta(minutes=config.REQUEST_WAIT_MINUTES)
    clocks = [parse_hhmm(clock) for clock in config.SWEEP_TIMES]
    sweeps = (
        datetime.combine(local.date() + timedelta(days=ahead), clock, config.BOGOTA_TZ)
        for ahead in (0, 1)
        for clock in clocks
    )
    return min(waits, *(sweep for sweep in sweeps if sweep > now)) - timedelta(minutes=config.STORIES_CLOSING_MINUTES)


def last_full_night(night: date) -> date:
    """The latest night, `night` included, on which every account has its turn."""
    return night - timedelta(days=(night.weekday() - config.STORY_FULL_NIGHT) % 7)


def is_active(account: StoryAccount | None, night: date) -> bool:
    """Whether a story of the account announced an event in the last config.STORY_ACTIVE_DAYS."""
    if account is None or account.last_event is None:
        return False
    return (night - date.fromisoformat(account.last_event)).days <= config.STORY_ACTIVE_DAYS


def _looked_since(account: StoryAccount | None, moment: datetime) -> bool:
    return (
        bool(account and account.looked_at) and datetime.fromisoformat((account and account.looked_at) or "") >= moment
    )


def due_accounts(followed: Iterable[str], state: StoriesState, night: date) -> list[str]:
    """The accounts whose stories are read on this night, in order: the active ones not looked at yet tonight, the
    latest to announce first; then those not looked at since the last full night began (on a full night, all the others;
    on another, whoever it didn't reach, and new accounts), those that waited longest first."""
    tonight, full = _starts(night), _starts(last_full_night(night))
    active: list[str] = []
    others: list[str] = []
    for account in followed:
        known = state.accounts.get(account)
        if is_active(known, night):
            if not _looked_since(known, tonight):
                active.append(account)
        elif not _looked_since(known, full):
            others.append(account)

    def last_event(account: str) -> str:
        return state.accounts[account].last_event or ""

    def looked_at(account: str) -> str:
        known = state.accounts.get(account)
        return (known.looked_at if known else None) or ""

    return sorted(active, key=last_event, reverse=True) + sorted(others, key=looked_at)


def nights_before(resets_at: datetime, night: date) -> int:
    """How many story nights come after `night` before a reader's month starts again."""
    days = (config.bogota_date(resets_at) - night).days
    coming = (night + timedelta(days=ahead) for ahead in range(1, max(days, 0) + 1))
    return sum(1 for day in coming if day.weekday() in config.STORY_NIGHTS and _starts(day) < resets_at)


def accounts_tonight(left: ReaderLeft, cost: float, active: int, night: date, backup: bool = False) -> int:
    """How many accounts a reader may look at on this night: what it has left, less the `active` accounts' coming nights
    until its month starts again, but never less than the active ones' tonight while it can. A `backup` keeps an equal
    share for each coming night instead: how many it's asked for isn't known ahead."""
    affordable = int(left.left / cost + 1e-6)
    nights = nights_before(datetime.fromisoformat(left.resets_at), night)
    if backup:
        return max(affordable, 0) if nights == 0 else max(affordable // (nights + 1), 0)
    return max(min(active, affordable), affordable - active * nights, 0)
