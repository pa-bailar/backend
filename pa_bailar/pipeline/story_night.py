"""The accounts' stories, read by themselves after the evening sweep on config.STORY_NIGHTS (the owner, 22 Dec 2026):
`python -m pa_bailar stories`.

One night:
  1. Whose turn it is (story_turns.py), and how many each reader may look at tonight so its free plan lasts the month.
  2. The readers (story_readers.py): the first one several accounts at once, the second for what the first couldn't
     read, for what didn't fit, and for the accounts whose stories announce events when the first finds "nothing"
     (it can't tell that from "couldn't").
  3. As each account's stories come in: Flash-Lite looks at them together and says which announce an event. A look takes
     seconds and a full reading up to minutes, so every account is looked at before any story is read (the owner, 1 Jan
     2027: on 31 Dec the readings of the first accounts took the night's time, and 38 accounts' stories, already
     fetched, were never looked at).
  4. The stories that announce an event, the soonest event first, so the time never runs out on tonight's party for next
     month's workshop. One that repeats an event already on the site that day, by its title or its flyer, stops there
     (bars post theirs daily until the night). Each of the others is a post without a caption: the same extraction,
     safeguards, merging and records as any post (base.py), stricter on what's published (common.story_doubts), and
     compared with the site's events of the same day so that nothing shows twice (twins.py). Its id is Instagram's,
     written as a story's id on the site (stories.instagram_story_id), so "Ocultar historia" takes it off like one
     added by hand.
  5. What failed (a busy Gemini, a picture that didn't load) is tried again at the end, while there's time: a story
     lasts 24 hours, so the next night is usually too late for it. Only the stories still without an answer, and one
     already looked at is only read: the others aren't shown to Gemini again.

An account whose stories couldn't all be read keeps its turn for the next night. Nothing here can fail the sweep: it
runs after it, as its own job."""

import logging
import math
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal, cast

from .. import config, links, storage, stories
from ..account_options import AccountOptions, mentions_focus
from ..gemini import GeminiKeyError, QuotaExhaustedError, RejectedRequestError
from ..instagram import Post, api_timestamp
from ..merging import known_by_title
from ..models import ReaderLeft, StoredEvent, StoriesState, StoryAccount, StoryGlance, StoryNightRecord
from ..story_readers import AccountStories, Reader, ReaderError, ReaderSpentError, Retries, StoryItem, story_image
from ..story_turns import accounts_tonight, due_accounts, is_active, story_night
from .base import SweepBase
from .common import RETRYABLE_ERRORS
from .twins import as_jpeg, on_the_site, takes_place

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Reading:
    """A story that announces an event, still to be read in full: looked at once, never again."""

    item: StoryItem
    image: bytes
    glance: StoryGlance

    def order(self, tonight: date) -> tuple[bool, str, datetime]:
        """The soonest event first; one without a day, or whose day is over, last."""
        day = self.glance.date or ""
        return day < tonight.isoformat(), day, self.item.posted


@dataclass
class _Night:
    """One night's work: whose turn it is and what came of it."""

    day: date
    due: list[str]
    active: set[str]
    state: StoriesState
    record: StoryNightRecord
    ends: float  # time.monotonic() after which no Gemini request starts (the extractor's deadline)
    unread: set[str] = field(default_factory=set)
    empty: list[str] = field(default_factory=list)  # accounts a reader said "nothing" of without being sure
    # Gemini has no quota or time left (or its key fails): the accounts still to come aren't asked for (a reader's
    # request spent for nothing) and wait for the next night.
    stopped: bool = False
    found: dict[str, AccountStories] = field(default_factory=dict)  # what the readers gave
    unseen: set[str] = field(default_factory=set)  # accounts with a story nobody looked at yet
    failed: list[AccountStories] = field(default_factory=list)  # to look at again at the end
    readings: list[_Reading] = field(default_factory=list)  # still to be read
    started: float = field(default_factory=time.monotonic)
    splits: int = 0  # refused requests asked again story by story (StoryNight._glances)
    counted: set[tuple[str, str]] = field(default_factory=set)  # (what, story) in the record: another try counts once
    settled: set[str] = field(default_factory=set)  # stories with an answer tonight: another try leaves them out
    retries: Retries = field(default_factory=Retries)  # of the pictures' downloads

    def seconds_left(self) -> float:
        return self.ends - time.monotonic()

    def timed(self, stage: str, since: float) -> None:
        """Add the minutes since `since` (time.monotonic()) to a stage of the record."""
        minutes = self.record.minutes.get(stage, 0.0) + (time.monotonic() - since) / 60
        self.record.minutes[stage] = round(minutes, 1)

    def count(self, what: Literal["announcing", "known", "left_out"], story: str) -> None:
        if (what, story) not in self.counted:
            self.counted.add((what, story))
            setattr(self.record, what, getattr(self.record, what) + 1)


class StoryNight(SweepBase):
    def read_stories(self, readers: Sequence[Reader], accounts: Sequence[str] | None = None) -> StoryNightRecord | None:
        """Read tonight's accounts' stories and publish the events they announce. None when it isn't a night for it, or
        no reader's key is set. `accounts`: only these, whatever the day (by hand)."""
        now = config.now_bogota()
        day = story_night(now) or (config.bogota_date(now) if accounts else None)
        if day is None or not readers:
            log.info("Stories: %s", "no reader's key is set" if day else "not one of their nights")
            return None
        state = storage.load_stories_state()
        followed = list(self.options)
        due = list(accounts) if accounts else due_accounts(followed, state, day)
        night = _Night(
            day=day,
            due=due,
            active={account for account in followed if is_active(state.accounts.get(account), day)},
            state=state,
            record=StoryNightRecord(at=now.isoformat(timespec="seconds"), due=len(due), unread=len(due)),
            ends=self.extractor.deadline,
        )
        # On record from the start, all unread: a run that breaks off still counts as a night that failed (health.py).
        state.nights = [*state.nights, night.record][-config.STORY_NIGHTS_KEPT :]
        storage.save_stories_state(state)
        log.info("Stories: %d accounts tonight, %d of them active", len(due), len(night.active & set(due)))
        new, merged = self.stats.events_new, self.stats.events_merged
        for found in self._fetched(night, list(readers)):
            self._look_at(night, found)
        night.timed("looks", night.started)
        started = time.monotonic()
        self._read_announcing(night)
        night.timed("readings", started)
        started = time.monotonic()
        self._try_again(night)
        night.timed("again", started)
        self._close_night(night, readers)
        night.record.events_new = self.stats.events_new - new
        night.record.events_merged = self.stats.events_merged - merged
        storage.save_stories_state(state)
        self.stats.flyers_removed = storage.remove_unused_flyers(self.events)
        self.stats.gemini_requests = self.extractor.requests_this_run()
        return night.record

    # ---------- reading ----------

    def _fetched(self, night: _Night, readers: list[Reader]) -> Iterator[AccountStories]:
        """Tonight's accounts' stories as they come in: the first reader several at once, then the second."""
        first, second = readers[0], readers[1] if len(readers) > 1 else None
        allowed = self._allowance(night, first)
        now_first, waiting = night.due[:allowed], night.due[allowed:]
        if waiting:
            log.info("   %s: %d of tonight's accounts fit its month", first.name, allowed)
        with_stories, answered = 0, 0
        for account, result in self._at_once(night, first, now_first, self._first_until(night, second)):
            if result is None:  # not asked: nobody would read them
                night.unread.add(account)
                continue
            if isinstance(result, ReaderError):
                waiting.append(account)
                self._problem(night, first, result)
                continue
            answered += 1
            with_stories += bool(result.stories)
            if result.stories or result.sure:
                self._count_read(night, first)
                yield result
            else:
                night.empty.append(account)
        if answered >= config.STORY_EMPTY_NIGHT_ACCOUNTS and with_stories == 0:
            # Not one story in a whole night: its "nothing" means it's broken.
            self._problem(night, first, ReaderError(f"no stories in {answered} accounts: is it broken?"))
            waiting, night.empty = [*waiting, *night.empty], []
        doubted = [account for account in night.empty if self._had_stories(night, account)]
        yield from self._second_look(night, second, waiting, doubted)
        for account in night.empty:  # nothing there, as far as anyone can tell
            self._count_read(night, first)
            yield AccountStories(account, [])

    def _second_look(
        self, night: _Night, reader: Reader | None, waiting: list[str], doubted: list[str]
    ) -> Iterator[AccountStories]:
        """The second reader: the accounts the first one couldn't read or had no room for, the active ones first, then
        the ones whose "nothing" is worth checking. What it can't read either waits for the next night, except a
        "nothing", which stands."""
        if night.stopped:
            night.unread.update(waiting)
            return
        order = {account: place for place, account in enumerate(night.due)}
        waiting.sort(key=lambda account: (account not in night.active, order[account]))
        wanted = [*waiting, *doubted]
        allowed = self._allowance(night, reader, backup=True) if reader and wanted else 0
        asked = wanted[:allowed]
        night.unread.update(waiting[allowed:])
        if not reader or not asked:
            return
        log.info("   %s: %d accounts (%d wanted)", reader.name, len(asked), len(wanted))
        for start in range(0, len(asked), config.APIFY_ACCOUNTS_PER_RUN):
            batch = asked[start : start + config.APIFY_ACCOUNTS_PER_RUN]
            # A run of it may take its whole timeout: none starts that couldn't end and be looked at in time.
            if night.stopped or night.seconds_left() < config.APIFY_TIMEOUT_SECONDS + config.STORY_RETRY_MARGIN_SECONDS:
                night.unread.update(account for account in asked[start:] if account in waiting)
                return
            for account, result in reader.read(batch).items():
                if isinstance(result, ReaderError):
                    self._problem(night, reader, result)
                    if account in waiting:
                        night.unread.add(account)
                    continue
                if account in night.empty:
                    night.empty.remove(account)
                self._count_read(night, reader)
                yield result

    @staticmethod
    def _first_until(night: _Night, second: Reader | None) -> float:
        """When the first reader stops being asked (time.monotonic()), so a slow one leaves the second the time to look
        at every account: all its runs at their longest, or half of what's left when that's less."""
        if second is None:
            return night.ends
        runs = math.ceil(len(night.due) / config.APIFY_ACCOUNTS_PER_RUN)
        return night.ends - min(runs * config.APIFY_TIMEOUT_SECONDS, night.seconds_left() / 2)

    def _at_once(
        self, night: _Night, reader: Reader, accounts: list[str], until: float
    ) -> Iterator[tuple[str, AccountStories | ReaderError | None]]:
        """A reader's answers as they come, config.RAPIDAPI_AT_ONCE at a time. Once it says it has nothing left, the
        accounts not asked yet aren't; nor when it's down (config.STORY_READER_FAILURES) or slow (`until`,
        _first_until), nor once Gemini stopped (None)."""
        spent: ReaderSpentError | None = None
        failures = 0  # in a row

        def ask(account: str) -> tuple[str, AccountStories | ReaderError | None]:
            nonlocal failures
            if night.stopped:
                return account, None
            if spent:
                return account, spent
            if failures >= config.STORY_READER_FAILURES or time.monotonic() >= until:
                return account, ReaderError("not asked any more tonight: failing or too slow")
            result = reader.read([account])[account]
            failures = failures + 1 if isinstance(result, ReaderError) else 0
            return account, result

        with ThreadPoolExecutor(config.RAPIDAPI_AT_ONCE) as pool:
            asked: list[Future[tuple[str, AccountStories | ReaderError | None]]] = [
                pool.submit(ask, account) for account in accounts
            ]
            for future in as_completed(asked):
                account, result = future.result()
                if isinstance(result, ReaderSpentError):
                    spent = result
                yield account, result

    @staticmethod
    def _had_stories(night: _Night, account: str) -> bool:
        """Whether finding nothing there is worth a second look: its stories announce events, or it had some last."""
        known = night.state.accounts.get(account)
        return account in night.active or bool(known and known.stories)

    @staticmethod
    def _allowance(night: _Night, reader: Reader, backup: bool = False) -> int:
        """How many accounts a reader may look at tonight (story_turns.accounts_tonight). What it has left: what it says
        now, else what it said last time, else a whole month's (RapidAPI only says it when it answers)."""
        left = reader.left() or night.state.readers.get(reader.name)
        if left is None or datetime.fromisoformat(left.resets_at) <= config.now_bogota():
            if reader.name != "rapidapi":
                return 0  # Apify didn't say: not used blind
            month = config.now_bogota() + timedelta(days=30)
            left = ReaderLeft(left=config.RAPIDAPI_MONTHLY_REQUESTS, resets_at=month.isoformat(timespec="seconds"))
        return accounts_tonight(left, reader.cost, len(night.active), night.day, backup=backup)

    @staticmethod
    def _count_read(night: _Night, reader: Reader) -> None:
        night.record.read[reader.name] = night.record.read.get(reader.name, 0) + 1

    @staticmethod
    def _problem(night: _Night, reader: Reader, error: ReaderError) -> None:
        text = f"{reader.name}: {error}"
        log.info("   %s", text)
        if text not in night.record.problems:
            night.record.problems.append(text)

    # ---------- one account's stories ----------

    def _try_again(self, night: _Night) -> None:
        """Again, what something failed for: those stories are gone by the next night. Both Flash-Lites busy is common
        at 21:00 and pauses them (config.STORY_LITE_PAUSE_SECONDS): waited for, round after round, while the run's time
        allows it. Not when a round without a wait got nowhere: it isn't Gemini."""
        for _ in range(config.STORY_TRIES_AGAIN):
            left = len(night.failed) + len(night.readings)
            wait = self.extractor.stories_wait() if left and not night.stopped else None
            if wait is None:
                return
            again, night.failed = night.failed, []
            log.info("Again in %.0f s: %d to look at, %d stories to read", wait, len(again), len(night.readings))
            time.sleep(wait)
            for found in again:
                self._look_at(night, found, again=True)
            self._read_announcing(night)
            if len(night.failed) + len(night.readings) >= left and not wait:
                return

    def _look_at(self, night: _Night, found: AccountStories, again: bool = False) -> None:
        """Look at an account's stories: those that announce an event wait to be read (_read_announcing). When something
        kept one from being looked at, the account is tried again at the end (`again`: _try_again), unless Gemini has no
        quota or time left."""
        account = found.account
        night.found[account] = found
        waiting = {reading.item.id for reading in night.readings}
        fresh = [item for item in self._unanswered(night, found) if item.id not in waiting]
        if not again:
            night.record.stories += len(fresh)
        seen = not fresh
        if fresh and not night.stopped:
            log.info("== @%s: %d stories", account, len(fresh))
            try:
                seen = self._seen(night, account, fresh)
            except GeminiKeyError:
                night.stopped = True  # the readers' requests still in line stop too
                raise
            except QuotaExhaustedError as error:
                self._gemini_over(night, error)
            except Exception:
                self._unexpected(night, account)
            if not seen and not night.stopped:
                night.failed.append(found)
        if seen:
            night.unseen.discard(account)
        else:
            night.unseen.add(account)
        self._settle(night, account)

    def _read_announcing(self, night: _Night) -> None:
        """Read the stories that announce an event, the soonest event first. One something failed for stays in line
        (_try_again); all of them when Gemini has no quota or time left."""
        for reading in sorted(night.readings, key=lambda reading: reading.order(night.day)):
            account = reading.item.account
            try:
                answered = self._read_or_known(night, reading)
            except GeminiKeyError:
                raise
            except QuotaExhaustedError as error:
                self._gemini_over(night, error)
                return
            except Exception:
                self._unexpected(night, account)
                answered = False
            if answered:
                night.settled.add(reading.item.id)
                night.readings = [other for other in night.readings if other is not reading]
                self._settle(night, account)

    @staticmethod
    def _gemini_over(night: _Night, error: QuotaExhaustedError) -> None:
        """Out of today's requests, or of the run's time: nothing else is looked at, nor tried again."""
        log.info("   no Gemini quota or time left: %s", error)
        night.stopped = night.record.out_of_time = True
        if (problem := f"gemini: {error}"[:160]) not in night.record.problems:
            night.record.problems.append(problem)

    @staticmethod
    def _unexpected(night: _Night, account: str) -> None:
        log.exception("   unexpected error with @%s's stories, continuing", account)
        if (problem := f"@{account}: unexpected error") not in night.record.problems:
            night.record.problems.append(problem)

    def _unanswered(self, night: _Night, found: AccountStories) -> list[StoryItem]:
        """An account's stories without an answer, tonight's or an earlier night's."""
        return [
            item
            for item in found.stories
            if item.id not in night.settled and stories.instagram_story_id(item.id) not in self.processed
        ]

    def _settle(self, night: _Night, account: str) -> None:
        """An account whose stories all have their answer had its turn; any other keeps it."""
        if account in night.unseen or any(reading.item.account == account for reading in night.readings):
            night.unread.add(account)
            return
        night.unread.discard(account)
        known = night.state.accounts.setdefault(account, StoryAccount())
        known.looked_at = config.now_bogota().isoformat(timespec="seconds")
        known.stories = len(night.found[account].stories)
        storage.save_stories_state(night.state)  # after each account: a run cut short keeps what it did

    def _seen(self, night: _Night, account: str, items: list[StoryItem]) -> bool:
        """Look at the stories together. False when one couldn't be looked at."""
        shown = self._pictures(items, night.retries)
        complete = len(shown) == len(items)
        for start in range(0, len(shown), config.STORY_IMAGES_PER_TRIAGE):
            batch = shown[start : start + config.STORY_IMAGES_PER_TRIAGE]
            glances, looked = self._glances(night, account, batch)
            complete = looked and complete
            for place, (item, image) in enumerate(batch):
                glance = glances.get(place)
                if glance and self._worth_reading(night, item, glance):
                    night.readings.append(_Reading(item, image, glance))
                elif glance or looked:
                    night.settled.add(item.id)
        return complete

    def _worth_reading(self, night: _Night, item: StoryItem, glance: StoryGlance) -> bool:
        """Whether a look at a story leads to its full reading: it announces an event, of the account's styles."""
        if not glance.announces_event:
            return False
        night.count("announcing", item.id)
        self._now_active(night, item.account)
        if not self._in_focus(item.account, glance):
            night.count("left_out", item.id)
            return False
        return True

    def _read_or_known(self, night: _Night, reading: _Reading) -> bool:
        """A story's event read, unless there's nothing to add: checked now and not at the look, when the night's other
        stories (often the same flyer again) weren't on the site yet. False: its reading failed, worth another try."""
        item, image, glance = reading.item, reading.image, reading.glance
        if glance.date and (event := self._known(item.account, glance, glance.date, image)):
            log.info("   @%s %s: already on the site (%s)", item.account, item.id, event.id)
            night.count("known", item.id)
            return True
        if glance.date and (event := self._hidden_flyer(item.account, glance.date, image)):
            log.info("   @%s %s: hidden by hand, left off the site (%s)", item.account, item.id, event.id)
            night.count("left_out", item.id)
            return True
        return self._read_story(night, item, image)

    def _glances(
        self, night: _Night, account: str, batch: list[tuple[StoryItem, bytes]]
    ) -> tuple[dict[int, StoryGlance], bool]:
        """What Flash-Lite says of these stories, by their place, and whether it looked at them (False: worth another
        try). A request it refuses (one picture is enough: its safety filter) is asked again story by story, so the
        others aren't lost with it, for at most config.STORY_SPLITS_PER_NIGHT requests: were it to refuse everything,
        the day's quota would go in this. A story refused by itself is left at that, unless all of them are."""
        rules = self._rules(account, "")

        def look(stories_shown: list[tuple[StoryItem, bytes]]) -> dict[int, StoryGlance]:
            return self.extractor.glance_stories(
                account, [(item.posted, image) for item, image in stories_shown], rules
            )

        try:
            return look(batch), True
        except QuotaExhaustedError:
            raise
        except RejectedRequestError as error:
            log.info("   Gemini refuses to look at %d of them: %s", len(batch), error)
            if len(batch) == 1 or night.splits >= config.STORY_SPLITS_PER_NIGHT:
                return {}, False
        except RETRYABLE_ERRORS as error:
            log.info("   couldn't look at them: %s", error)
            return {}, False
        night.splits += 1
        found: dict[int, StoryGlance] = {}
        refused, busy = 0, False
        for place, story in enumerate(batch):
            try:
                if (glance := look([story]).get(0)) is not None:
                    found[place] = glance
            except QuotaExhaustedError:
                raise
            except RejectedRequestError as error:
                log.info("   %s: refused by itself too: %s", story[0].id, error)
                refused += 1
            except RETRYABLE_ERRORS as error:
                log.info("   %s: couldn't look at it: %s", story[0].id, error)
                busy = True
        return found, not busy and refused < len(batch)

    def _in_focus(self, account: str, glance: StoryGlance) -> bool:
        """Whether a story of an account followed only for some styles (accounts.txt `solo:`) names one of them, as a
        post's caption must (account_options.mentions_focus). A story has no caption, and the reading fills in the style
        it expects: a reggaeton night's flyer without a word of salsa came back as "salsa" (22 Dec 2026)."""
        focus = self.options.get(account, AccountOptions()).focus
        words = " ".join([glance.title or "", *glance.styles_named])
        if mentions_focus(words, focus):
            return True
        log.info("   «%s» names none of the account's styles (%s): left out", glance.title, ", ".join(focus))
        return False

    def _known(self, account: str, glance: StoryGlance, day: str, image: bytes) -> StoredEvent | None:
        """The event on the site this story only repeats, by its title or its flyer, both on its day: reading it again
        would add nothing, and take one of Gemini's few requests. Not by the title when the story lists several nights
        (@el_bochinche_cafe_'s "Agenda semanal", 22 Dec 2026): the first one known says nothing of the others."""
        named = known_by_title(self.events, account, glance.title, day) if glance.title and not glance.several else None
        return named or on_the_site(self.events, account, day, image)

    def _hidden_flyer(self, account: str, day: str, image: bytes) -> StoredEvent | None:
        """The account's event of that day hidden by hand whose story showed this same flyer: bars post theirs again
        every day until the night, each time a new story, and the title read from it can change."""
        shown = stories.image_hash(image)
        for item in self.hidden.values():
            if item.event.account != account or not takes_place(item.event, day):
                continue
            records = [self.processed.get(media.post_id) for media in item.event.media]
            hashes = [other for record in records if record for other in record.image_hashes]
            if any(stories.hash_distance(shown, other) <= config.SAME_FLYER_BITS for other in hashes):
                return item.event
        return None

    @staticmethod
    def _now_active(night: _Night, account: str) -> None:
        night.state.accounts.setdefault(account, StoryAccount()).last_event = night.day.isoformat()

    @staticmethod
    def _pictures(items: list[StoryItem], retries: Retries) -> list[tuple[StoryItem, bytes]]:
        """The stories with their images (one without is left out), the oldest first."""

        def picture(item: StoryItem) -> bytes | None:
            try:
                return as_jpeg(story_image(item, retries))
            except OSError as error:  # requests' and PIL's errors too
                log.info("   %s: no image (%s)", item.id, type(error).__name__)
                return None

        ordered = sorted(items, key=lambda item: item.posted)
        with ThreadPoolExecutor(config.RAPIDAPI_AT_ONCE) as pool:
            images = list(pool.map(picture, ordered))
        return [(item, image) for item, image in zip(ordered, images, strict=True) if image is not None]

    def _read_story(self, night: _Night, item: StoryItem, image: bytes) -> bool:
        """One story that announces an event, read and stored as a post without a caption. False: try it again."""
        account = item.account
        post = cast(
            Post,
            {
                "id": stories.instagram_story_id(item.id),
                "media_type": "STORY",
                "permalink": links.profile_link(account),  # a story is gone after 24 hours
                "timestamp": api_timestamp(item.posted),
            },
        )
        log.info("   @%s %s STORY %s", account, f"{config.bogota_date(item.posted):%Y-%m-%d}", post["id"])
        known = self._known_events(account, item.posted)
        try:
            analysis, model, provisional = self.extractor.extract(
                account, post, item.posted, [image], known, rules=self._rules(account, post["id"]), last_resort=False
            )
        except QuotaExhaustedError:
            raise
        except RejectedRequestError as error:
            log.info("     Gemini refuses it: %s", error)
            return True  # it would again
        except RETRYABLE_ERRORS as error:
            log.info("     not read for now: %s", error)
            return False
        if not self._store_analysis(account, post, [image], analysis, model, provisional):
            return False
        record = self.processed[post["id"]]
        record.provisional = False  # no later run sees a story: a lighter model's reading stays as it is
        record.image_hashes = [stories.image_hash(image)]
        self._save()
        if record.outcome not in ("event", "merged"):
            night.count("left_out", item.id)
            log.info("     not published: %s", record.detail or record.reason)
        return True

    # ---------- the end of the night ----------

    def _close_night(self, night: _Night, readers: Sequence[Reader]) -> None:
        for reader in readers:
            if left := reader.left():
                night.state.readers[reader.name] = left
        night.record.unread = len(night.unread)
        lost = {account: len(self._unanswered(night, found)) for account, found in night.found.items()}
        night.record.lost = {account: count for account, count in sorted(lost.items()) if count}
        followed = set(self.options)
        night.state.accounts = {name: known for name, known in night.state.accounts.items() if name in followed}
