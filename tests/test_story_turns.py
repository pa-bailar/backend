"""Whose stories are read on which night, and how the free plans last the month (story_turns.py)."""

from datetime import date, datetime, timedelta

import pytest

from pa_bailar import config
from pa_bailar.models import ReaderLeft, StoriesState, StoryAccount
from pa_bailar.story_turns import (
    accounts_tonight,
    due_accounts,
    is_active,
    last_full_night,
    nights_before,
    reading_ends,
    story_night,
)

BOGOTA = config.BOGOTA_TZ
WEDNESDAY, THURSDAY, FRIDAY = date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 25)


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=BOGOTA)


@pytest.mark.parametrize(
    ("moment", "night"),
    [
        (at(THURSDAY, 21, 20), THURSDAY),
        (at(THURSDAY, 20, 45), THURSDAY),  # the sweep started a little early
        (at(FRIDAY, 0, 10), THURSDAY),  # a slow sweep, past midnight: still Thursday's night
        (at(THURSDAY, 3, 10), None),  # the 3:00 sweep
        (at(THURSDAY, 6, 40), None),
        (at(date(2026, 12, 27), 0, 30), date(2026, 12, 26)),  # Saturday's, after midnight
        (at(date(2026, 12, 27), 21, 20), None),  # Sunday
        (at(date(2026, 12, 22), 21, 20), None),  # Tuesday
        (at(THURSDAY, 21, 20).astimezone(tz=None), THURSDAY),  # whatever the machine's zone
    ],
)
def test_the_nights_are_the_evening_sweeps(moment, night):
    assert story_night(moment) == night


def test_consecutive_nights_leave_no_gap_a_story_could_fall_in():
    """A story lasts 24 hours: from the first night of the week to the last, one a day."""
    nights = sorted(config.STORY_NIGHTS)
    assert nights == list(range(nights[0], nights[-1] + 1))
    assert config.STORY_FULL_NIGHT in nights


def test_the_last_full_night():
    assert last_full_night(THURSDAY) == THURSDAY
    assert last_full_night(FRIDAY) == THURSDAY
    assert last_full_night(WEDNESDAY) == date(2026, 12, 17)


def test_an_account_is_active_while_its_stories_announce_events():
    assert is_active(StoryAccount(last_event="2026-12-22"), THURSDAY)
    long_ago = (THURSDAY - timedelta(days=config.STORY_ACTIVE_DAYS + 1)).isoformat()
    assert not is_active(StoryAccount(last_event=long_ago), THURSDAY)
    assert not is_active(StoryAccount(), THURSDAY) and not is_active(None, THURSDAY)


def looked(moment: datetime, last_event: str | None = None) -> StoryAccount:
    return StoryAccount(looked_at=moment.isoformat(), last_event=last_event)


def test_the_active_accounts_every_night_and_the_others_on_the_full_one():
    state = StoriesState(
        accounts={
            "bar": looked(at(THURSDAY, 21, 10), "2026-12-24"),
            "otro_bar": looked(at(THURSDAY, 21, 10), "2026-12-10"),
            "academia": looked(at(THURSDAY, 21, 12)),
            "saltada": looked(at(date(2026, 12, 17), 21, 12)),  # Thursday didn't reach it
        }
    )
    followed = ["academia", "otro_bar", "nueva", "saltada", "bar"]
    assert due_accounts(followed, state, FRIDAY) == ["bar", "otro_bar", "nueva", "saltada"]
    assert due_accounts(followed, state, date(2026, 12, 31)) == [
        *("bar", "otro_bar"),  # active, the latest to announce first
        *("nueva", "saltada", "academia"),  # the full night: all the others, longest waiting first
    ]


def test_a_second_run_the_same_night_reads_nobody_again():
    state = StoriesState(
        accounts={"bar": looked(at(THURSDAY, 21, 10), "2026-12-24"), "b": looked(at(THURSDAY, 21, 12))}
    )
    assert due_accounts(["bar", "b"], state, THURSDAY) == []


def left(amount: float, resets: datetime) -> ReaderLeft:
    return ReaderLeft(left=amount, resets_at=resets.isoformat())


def test_nights_before_a_month_starts_again():
    assert nights_before(at(date(2026, 12, 31), 12), THURSDAY) == 3  # Friday, Saturday and next Wednesday
    assert nights_before(at(THURSDAY, 23), THURSDAY) == 0
    assert nights_before(at(date(2026, 12, 20), 12), THURSDAY) == 0  # already past


def test_a_long_night_keeps_the_active_accounts_coming_ones():
    resets = at(date(2027, 1, 22), 21)
    assert accounts_tonight(left(990, resets), 1, 0, WEDNESDAY) == 990  # the first night: nobody is active yet
    nights = nights_before(resets, THURSDAY)
    assert accounts_tonight(left(990, resets), 1, 25, THURSDAY) == 990 - 25 * nights
    assert accounts_tonight(left(60, resets), 1, 25, THURSDAY) == 25  # almost spent: the active ones still
    assert accounts_tonight(left(10, resets), 1, 25, THURSDAY) == 10
    assert accounts_tonight(left(0, resets), 1, 25, THURSDAY) == 0
    assert accounts_tonight(left(-0.05, resets), 0.007, 25, THURSDAY) == 0


def test_the_backup_spreads_its_month():
    resets = at(date(2027, 1, 21), 23)
    nights = nights_before(resets, THURSDAY)
    assert accounts_tonight(left(3.5, resets), 0.007, 25, THURSDAY, backup=True) == 500 // (nights + 1)
    assert accounts_tonight(left(3.5, at(THURSDAY, 23)), 0.007, 25, THURSDAY, backup=True) == 500  # the last night


def test_a_month_of_nights_fits_the_two_free_plans():
    """A replay of four months with 135 accounts, 25 of them active: every active account is read on every night, every
    other one every week, and no month goes past RapidAPI's requests and Apify's credit."""
    followed = [f"cuenta{number}" for number in range(135)]
    active = set(followed[:25])
    state = StoriesState(accounts={name: StoryAccount(last_event="2026-12-23") for name in active})
    month_ends, requests_left, dollars = date(2027, 1, 22), 1000.0, 4.9
    used_apify, day = 0.0, date(2026, 12, 23)
    while day < date(2027, 4, 22):
        if day >= month_ends:
            month_ends, requests_left, dollars = month_ends + timedelta(days=31), 1000.0, 4.9
        if day.weekday() in config.STORY_NIGHTS:
            due = due_accounts(followed, state, day)
            assert active <= set(due[:25])
            resets = at(month_ends, 21)
            first = min(len(due), accounts_tonight(left(requests_left, resets), 1, len(active), day))
            backup = accounts_tonight(left(dollars, resets), 0.007, len(active), day, backup=True)
            second = min(len(due) - first, backup)
            requests_left, dollars, used_apify = requests_left - first, dollars - second * 0.007, used_apify + second
            assert requests_left >= 0 and dollars >= 0
            assert first >= len(active)  # never an active one without its read
            for name in due[: first + second]:
                known = state.accounts.setdefault(name, StoryAccount())
                known.looked_at = at(day, 21, 10).isoformat()
                if name in active:
                    known.last_event = day.isoformat()
            if day.weekday() == 5:  # by Saturday, nobody waits any more
                assert due_accounts(followed, state, day) == []
        day += timedelta(days=1)
    assert used_apify < 4 * 700


@pytest.mark.parametrize(
    ("now", "started", "ends"),
    [
        ("21:20", "21:00", "22:20"),  # the owner's request made at 21:00 waits until 22:50; half an hour to publish
        ("21:20", None, "22:40"),
        ("01:40", "01:20", "02:30"),  # the 3:00 sweep comes first
        ("22:50", "21:00", "22:20"),  # a sweep that took it all: nothing left
    ],
)
def test_the_night_ends_before_anyone_waits_too_long(now, started, ends):
    def moment(clock: str) -> datetime:
        return datetime.fromisoformat(f"2026-12-31T{clock}:00-05:00")

    assert reading_ends(moment(now), started and moment(started)) == moment(ends)
