"""The accounts' stories read by themselves (pipeline/story_night.py), and one event never shown twice when a story and
a post both announce it (pipeline/twins.py), with fake readers, Instagram and Gemini."""

import io
import json
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image, ImageDraw
from requests.structures import CaseInsensitiveDict

from pa_bailar import changes, config, health, status, storage, stories, story_readers
from pa_bailar.commands import stories as command
from pa_bailar.external import ExternalReport
from pa_bailar.gemini import ExtractionError, GeminiKeyError, OutOfTimeError, QuotaExhaustedError, RejectedRequestError
from pa_bailar.health import review_reasons
from pa_bailar.merging import known_by_title, merge_into
from pa_bailar.models import (
    AccountState,
    PostAnalysis,
    ProcessedPost,
    ReaderLeft,
    SameEvent,
    StoredEvent,
    StoriesState,
    StoryAccount,
    StoryGlance,
    StoryNightRecord,
)
from pa_bailar.normalize import GUESSED_PLACE_DOUBT, GUESSED_STYLES_DOUBT
from pa_bailar.pipeline import Sweep, story_night, twins, unproductive_accounts
from pa_bailar.pipeline.sweep import missed_as_past, overdue_by_account
from pa_bailar.story_readers import (
    INSTAGRAM_EPOCH_MS,
    AccountStories,
    RapidApiReader,
    ReaderError,
    ReaderSpentError,
    Retries,
    StoryItem,
)
from tests.factories import extracted, media, stored

BOGOTA = config.BOGOTA_TZ
THURSDAY = datetime(2026, 12, 24, 21, 15, tzinfo=BOGOTA)
PARTY_DAY = "2026-12-26"


def flyer(seed: int = 1, note: str = "") -> bytes:
    """A story's picture: shapes that depend on `seed`, and a small text."""
    picture = Image.new("RGB", (720, 1280), ((seed * 60) % 255, 40, 90))
    draw = ImageDraw.Draw(picture)
    for step in range(9):
        x, y = (seed * 97 + step * 151) % 520, 160 + (seed * 53 + step * 233) % 900
        color = ((seed * 40 + step * 30) % 255, 240, (step * 70) % 255)
        draw.ellipse((x, y, x + 200, y + 180), fill=color)
    draw.text((330, 640), note, fill="white")
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def story(number: int, account: str = "bar", hours_ago: float = 3, now: datetime = THURSDAY) -> StoryItem:
    posted = now - timedelta(hours=hours_ago)
    identifier = ((int(posted.timestamp() * 1000) - INSTAGRAM_EPOCH_MS) << 23) | number
    return StoryItem(str(identifier), account, posted, f"https://images/{number}.jpg")


class FakeReader:
    """Stories per account; `broken` fails for these accounts (or for all: "*"), `spent` from the nth on."""

    def __init__(self, name="rapidapi", found=None, sure=False, broken=(), spent_after=None, left=900.0, cost=1.0):
        self.name, self.cost = name, cost
        self.found: dict[str, list[StoryItem]] = found or {}
        self.sure, self.broken, self.spent_after = sure, broken, spent_after
        self.amount = left
        self.asked: list[str] = []

    def left(self):
        if self.amount is None:
            return None
        return ReaderLeft(left=self.amount, resets_at="2027-01-22T21:00:00-05:00")

    def read(self, accounts: Sequence[str]):
        answers = {}
        for account in accounts:
            if self.spent_after is not None and len(self.asked) >= self.spent_after:
                answers[account] = ReaderSpentError("429 quota")
                continue
            self.asked.append(account)
            if account in self.broken or "*" in self.broken:
                answers[account] = ReaderError("500")
            else:
                items = self.found.get(account, [])
                answers[account] = AccountStories(account, items, sure=bool(items) or self.sure)
        return answers


class FakeInstagram:
    app_usage_percent = 0


class FakeGemini:
    """`says`: per image (its bytes as shown to Gemini), what the story announces: a list of events, or None. `same`:
    the answer when two flyers are compared."""

    def __init__(self, says=None, same="no"):
        self.says: dict[str, list | None] = says or {}
        self.same = same
        self.pool = SimpleNamespace(busy_pauses={})
        self.deadline = time.monotonic() + 60 * 60
        self.named: list[str] = []  # the styles the stories name
        self.glanced: list[tuple[str, int, str]] = []
        self.read: list[tuple[str, dict]] = []
        self.compared: list[tuple[str, str]] = []
        self.fail_glance: Exception | None = None
        self.fail_read: Exception | None = None
        self.busy_once: set[str] = set()  # "glance", "read", "same": fails the first time only
        self.busy_looks = 0  # so many looks fail
        self.wait: float | None = 0.0
        self.busy_alone = 0  # so many looks at one story by itself fail
        self.refuses: str | None = None  # the picture (its key in PICTURES) Gemini refuses to look at

    def _maybe_busy(self, step: str) -> None:
        if step in self.busy_once:
            self.busy_once.remove(step)
            raise ExtractionError("503")

    def _events(self, image: bytes):
        for note, events in self.says.items():
            if stories.hash_distance(stories.image_hash(image), stories.image_hash(PICTURES[note])) == 0:
                return events
        return None

    def glance_stories(self, account, shown, rules=""):
        self.glanced.append((account, len(shown), rules))
        if self.fail_glance:
            raise self.fail_glance
        self._maybe_busy("glance")
        if self.busy_alone and len(shown) == 1:
            self.busy_alone -= 1
            raise ExtractionError("503")
        if self.refuses and any(
            stories.image_hash(image) == stories.image_hash(PICTURES[self.refuses]) for _, image in shown
        ):
            raise RejectedRequestError("blocked the answer (SAFETY)")
        if self.busy_looks:
            self.busy_looks -= 1
            raise ExtractionError("503")
        answers = {}
        for place, (_, image) in enumerate(shown):
            events = self._events(image)
            day = events[0].date if events else None
            answers[place] = StoryGlance(
                story=place + 1,
                announces_event=bool(events),
                reason="",
                title=events[0].title if events else None,
                styles_named=self.named,
                date=day,
                several=len(events or []) > 1,
            )
        return answers

    def extract(
        self, account, post, published, images, known_events, allow_provisional=True, rules="", last_resort=True
    ):
        self.read.append((account, {"post": post, "rules": rules, "last_resort": last_resort, "known": known_events}))
        if self.fail_read:
            raise self.fail_read
        self._maybe_busy("read")
        events = self._events(images[0]) or []
        return PostAnalysis(is_event_post=bool(events), reason="anuncia", events=events), "fake-flash", False

    def same_event(self, first, second):
        self.compared.append((first[1].title, second[1].title))
        if isinstance(self.same, Exception):
            raise self.same
        self._maybe_busy("same")
        return SameEvent(reason="", same=self.same)

    def stories_wait(self):
        return self.wait

    def requests_this_run(self):
        return {"fake": len(self.read)}

    def can_analyze(self):
        return True

    def models_unavailable(self):
        return []

    def external_report(self):
        return ExternalReport()


PICTURES: dict[str, bytes] = {}


@pytest.fixture(autouse=True)
def night(monkeypatch):
    """A Thursday at 21:15, and the stories' pictures without the network."""
    PICTURES.clear()
    monkeypatch.setattr(config, "now_bogota", lambda: THURSDAY)

    def picture(item: StoryItem, retries: Retries) -> bytes:
        image = PICTURES.get(item.image_url or "")
        if image is None:
            raise OSError("404")
        return image

    monkeypatch.setattr(story_night, "story_image", picture)


def shows(number: int, seed: int, note: str = "") -> str:
    """The story `number` shows this flyer (as Gemini gets it): the key `FakeGemini.says` knows it by."""
    PICTURES[f"https://images/{number}.jpg"] = flyer(seed, note)
    key = f"seen-{number}"
    PICTURES[key] = twins.as_jpeg(flyer(seed, note))
    return key


def follow(*lines: str) -> None:
    config.ACCOUNTS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def sweep(gemini: FakeGemini) -> Sweep:
    return Sweep(lookback_days=7, instagram=FakeInstagram(), extractor=gemini)


def party(title: str = "Feria de Cali en Bulevar", **details):
    return extracted(**({"title": title, "event_type": "party", "date": PARTY_DAY, "venue": "Bulevar"} | details))


def events() -> list[StoredEvent]:
    return storage.load_events()


# ---------- a night ----------


def test_a_storys_event_reaches_the_site_and_the_rest_doesnt():
    follow("bar bar", "academia")
    gemini = FakeGemini({shows(1, seed=1): [party(start_time="21:00")], shows(2, seed=5): None, shows(3, seed=9): None})
    reader = FakeReader(found={"bar": [story(1), story(2)], "academia": [story(3, "academia")]})
    record = sweep(gemini).read_stories([reader])

    [event] = events()
    assert (event.title, event.date, event.start_time, event.account, event.bar) == (
        *("Feria de Cali en Bulevar", PARTY_DAY, "21:00", "bar"),
        True,
    )
    [item] = event.media
    assert item.media_type == "STORY" and item.permalink == "https://www.instagram.com/bar/" and item.caption is None
    assert stories.is_story_id(item.post_id)  # so "Ocultar historia" takes it
    assert (config.DATA_DIR / item.flyer).exists()
    assert (record.due, record.stories, record.announcing, record.events_new, record.unread) == (2, 3, 1, 1, 0)
    assert record.read == {"rapidapi": 2}
    # Only the story that announces something was extracted, with the bar's rules and never by the last resort.
    [(account, asked)] = gemini.read
    assert account == "bar" and "BAR" in asked["rules"] and asked["last_resort"] is False
    state = storage.load_stories_state()
    assert state.accounts["bar"].last_event == "2026-12-24" and state.accounts["academia"].last_event is None
    assert state.accounts["bar"].stories == 2 and state.readers["rapidapi"].left == 900
    saved = storage.load_processed_posts()[item.post_id]
    assert saved.is_story and not saved.provisional and saved.outcome == "event"


def test_the_story_can_be_hidden_like_one_added_by_hand():
    follow("bar bar")
    key = shows(1, seed=1)
    run = sweep(FakeGemini({key: [party()]}))
    run.read_stories([FakeReader(found={"bar": [story(1)]})])
    story_id = events()[0].media[0].post_id
    sweep(FakeGemini()).hide_story(story_id)
    assert events() == []
    # The same story, still there the next night, isn't read again.
    gemini = FakeGemini({key: [party()]})
    storage.save_stories_state(StoriesState())
    sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert events() == [] and gemini.glanced == []


@pytest.mark.parametrize(
    ("line", "details", "why"),
    [
        ("academia", {"venue": None}, "sin lugar"),
        ("academia", {"confidence": "low"}, "lectura dudosa"),
        ("academia", {"in_bogota": "unknown"}, "ciudad sin confirmar"),
        ("academia bar", {"in_bogota": "no"}, "fuera de Bogotá"),  # @quemaquequema's New Year's party in Medellín
        ("academia", {"is_recurring": True}, "recurrente"),
        ("academia", {"date": None}, "sin fecha"),
        ("academia", {"date": "2026-12-20"}, "ya pasó"),
    ],
)
def test_only_clear_events_are_published(line, details, why):
    follow(line)
    key = shows(1, seed=1)
    gemini = FakeGemini({key: [party(**details)]})
    record = sweep(gemini).read_stories([FakeReader(found={"academia": [story(1, "academia")]})])
    assert events() == [] and record.left_out == 1
    [saved] = storage.load_processed_posts().values()
    assert saved.outcome == "discarded" and why in saved.detail


@pytest.mark.parametrize(
    ("title", "named", "published"),
    [
        ("De Guayabo en Sonora", [], 0),  # @sonorasocialclub_'s reggaeton night, read as "salsa" (22 Dec 2026)
        ("De Guayabo en Sonora", ["perreo", "reggaetón"], 0),
        ("De Guayabo en Sonora", ["Orquesta en vivo"], 1),
        ("Noche de Salsa", [], 1),
    ],
)
def test_an_account_followed_for_some_styles_must_name_one(title, named, published):
    follow("sonora bar solo:salsa,bachata")
    gemini = FakeGemini({shows(1, seed=1): [party(title, styles=["salsa"])]})
    gemini.named = named
    record = sweep(gemini).read_stories([FakeReader(found={"sonora": [story(1, "sonora")]})])
    assert len(events()) == published and record.left_out == 1 - published
    assert len(gemini.read) == published  # not even extracted


def test_a_bars_night_needs_no_venue():
    follow("bar bar")
    sweep(FakeGemini({shows(1, seed=1): [party(venue=None)]})).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert len(events()) == 1


LA_DIEZ = {"venue": "La Diez Luxury", "address": "Carrera 60 # 12 - 92", "area": "Outlets de las Américas"}


def nights_before(*places: dict, account: str = "bar") -> None:
    """Past nights of the account on the site, one per place."""
    nowhere = {"venue": None, "address": None, "area": None}
    nights = []
    for number, place in enumerate(places, 1):
        details = {"title": f"Noche {number}", "date": f"2026-11-0{number}"} | nowhere | place
        nights.append(stored(f"noche-{number}", account, [media(f"p{number}")], **details))
    storage.save_events(nights)


def place_of(event: StoredEvent) -> tuple:
    return event.venue, event.address, event.area


def tonights(line: str = "bar bar", **details) -> StoredEvent:
    """The event a story of @bar's puts on the site, read without a place unless `details` says so."""
    follow(line)
    gemini = FakeGemini({shows(1, seed=1): [party(**{"venue": None} | details)]})
    sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    return next(event for event in events() if event.date == PARTY_DAY)


def test_a_bars_story_without_a_place_is_at_the_bar():
    """@ladiezluxury_outlet's "Y aquí, en @ladiezluxury_outlet, te esperamos" went out without a place (23 Dec 2026)."""
    mall = LA_DIEZ | {"address": "Outlets de las Américas"}
    nights_before(mall, LA_DIEZ, LA_DIEZ | {"address": "Carrera 60 #12-92", "area": None})
    event = tonights(contact="WhatsApp 3001234567")
    assert place_of(event) == tuple(LA_DIEZ.values()) and GUESSED_PLACE_DOUBT in event.doubts
    assert not review_reasons(event)  # nothing for the owner to look at


@pytest.mark.parametrize(
    ("before", "line", "details", "venue"),
    [
        ([LA_DIEZ] * 3, "bar bar", {"contact": "@chaney_plaza"}, None),  # tonight they're at another's
        ([LA_DIEZ] * 3, "bar bar", {"contact": "@bar"}, "La Diez Luxury"),
        ([LA_DIEZ] * 3, "bar bar", {"venue": "Chaney Plaza"}, "Chaney Plaza"),
        ([LA_DIEZ] * 3, "bar bar", {"address": "Calle 1 # 2-3"}, None),
        ([LA_DIEZ] * 2, "bar bar", {}, None),  # too few to tell
        ([LA_DIEZ, LA_DIEZ, {"venue": "Bulevar Rooftop"}], "bar bar", {}, None),  # a bar with two places
        ([LA_DIEZ] * 3, "bar", {"address": "Calle 1 # 2-3"}, None),  # not a bar: it may be anywhere
    ],
)
def test_the_bars_place_is_filled_in_only_when_its_sure(before, line, details, venue):
    nights_before(*before)
    assert tonights(line, **details).venue == venue


def test_an_event_already_on_the_site_gets_its_bars_place_on_the_next_run():
    nights_before(LA_DIEZ, LA_DIEZ, LA_DIEZ)
    here = stored("aguinaldos", "bar", [media("story-1", "STORY")], title="Aguinaldos", date=PARTY_DAY, venue=None)
    from_a_post = stored("otra", "bar", [media("p9")], title="Otra", date="2026-12-31", venue=None)
    storage.save_events([*events(), here, from_a_post])
    follow("bar bar")
    sweep(FakeGemini())
    saved = {event.id: event for event in events()}
    assert place_of(saved["aguinaldos"]) == tuple(LA_DIEZ.values())
    assert saved["otra"].venue is None  # stories only
    sweep(FakeGemini())
    assert {event.id: event for event in events()} == saved  # once


@pytest.mark.parametrize(
    ("read", "place"),
    [
        ({"venue": "Chaney Plaza"}, ("Chaney Plaza", None, None)),
        ({"venue": "LA DIEZ LUXURY"}, ("LA DIEZ LUXURY", *list(LA_DIEZ.values())[1:])),
        ({"venue": None}, tuple(LA_DIEZ.values())),
    ],
)
def test_a_place_read_later_replaces_the_deduced_one(read, place):
    deduced = stored("e", "bar", [media("story-1", "STORY")], **LA_DIEZ, doubts=[GUESSED_PLACE_DOUBT])
    merged = merge_into(deduced, extracted(**read), media("p1"))
    assert place_of(merged) == place and (GUESSED_PLACE_DOUBT in merged.doubts) == (read["venue"] is None)


def test_a_deduced_place_never_completes_one_that_was_read():
    known = stored("e", "bar", [media("p1")], venue=None, address="Calle 1 # 2-3")
    merged = merge_into(known, extracted(**LA_DIEZ, doubts=[GUESSED_PLACE_DOUBT]), media("story-1", "STORY"))
    assert place_of(merged) == (None, "Calle 1 # 2-3", None) and GUESSED_PLACE_DOUBT not in merged.doubts


def danced_before(*styles: list[str], archived: int = 0, account: str = "bar") -> None:
    """Past nights of the account, one per list of styles; the first `archived` of them no longer on the site."""
    nights = [
        stored(f"noche-{number}", account, [media(f"p{number}")], title=f"Noche {number}", styles=named)
        for number, named in enumerate(styles, 1)
    ]
    storage.archive_events(nights[:archived])
    storage.save_events(nights[archived:])


@pytest.mark.parametrize(
    ("before", "archived", "details", "styles"),
    [
        ([["salsa"], ["salsa caleña"], ["salsa en línea"]], 0, {}, ["salsa"]),  # different, but all salsa
        ([["salsa caleña"]] * 3, 0, {}, ["salsa caleña"]),  # the exact one when they share it
        ([["salsa"], ["salsa"], ["salsa caleña"]], 2, {}, ["salsa"]),  # its nights of months ago count
        ([["salsa"], ["salsa caleña"], ["bachata"]], 0, {}, []),  # a varied one
        ([["salsa"], ["salsa caleña"]], 1, {}, []),  # too few to tell
        ([["salsa"], ["salsa caleña"], ["salsa"]], 0, {"styles": ["bachata"]}, ["bachata"]),  # never over a reading
        ([["salsa"], ["salsa caleña"], ["salsa"]], 0, {"contact": "@chaney_plaza"}, []),  # at another's tonight
    ],
)
def test_a_story_without_a_style_gets_its_accounts_family(before, archived, details, styles):
    """@ladiezluxury_outlet's "Gran rumba de aguinaldos" (23 Dec 2026): the salsa filter missed a salsa bar's night."""
    danced_before(*before, archived=archived)
    event = tonights(**{"styles": []} | details)
    assert event.styles == styles
    assert (GUESSED_STYLES_DOUBT in event.doubts) == bool(styles and "styles" not in details)


def test_an_event_already_on_the_site_gets_its_accounts_style_on_the_next_run():
    danced_before(["salsa"], ["salsa"], ["salsa caleña"], archived=2)
    known = {"date": PARTY_DAY, "styles": []}
    here = stored("aguinaldos", "bar", [media("story-1", "STORY")], title="Aguinaldos", **known)
    elsewhere = stored("golazo", "bar", [media("story-2", "STORY")], title="Golazo", contact="@chaney_plaza", **known)
    storage.save_events([*events(), here, elsewhere])
    follow("bar bar")
    sweep(FakeGemini())
    saved = {event.id: event for event in events()}
    assert saved["aguinaldos"].styles == ["salsa"] and saved["golazo"].styles == []
    sweep(FakeGemini())
    assert {event.id: event for event in events()} == saved  # once


def test_not_a_night_or_no_key_does_nothing(monkeypatch):
    follow("bar bar")
    gemini = FakeGemini()
    assert sweep(gemini).read_stories([]) is None
    monkeypatch.setattr(config, "now_bogota", lambda: datetime(2026, 12, 24, 6, 40, tzinfo=BOGOTA))
    reader = FakeReader()
    assert sweep(gemini).read_stories([reader]) is None and reader.asked == []
    assert not config.STORIES_FILE.exists()
    # By hand, for some accounts, any time.
    assert sweep(gemini).read_stories([reader], ["bar"]) is not None and reader.asked == ["bar"]


# ---------- the readers ----------


def test_what_the_first_reader_cant_read_goes_to_the_second():
    follow("bar bar", "academia", "otra")
    first = FakeReader(found={"academia": [story(3, "academia")]}, broken=("bar",))
    second = FakeReader("apify", found={"bar": [story(1)]}, sure=True, left=4.0, cost=0.007)
    shows(3, seed=9)
    record = sweep(FakeGemini({shows(1, seed=1): [party()]})).read_stories([first, second])
    assert second.asked == ["bar"] and len(events()) == 1
    assert record.read == {"rapidapi": 2, "apify": 1} and record.unread == 0
    assert record.problems == ["rapidapi: 500"]


def test_an_active_accounts_nothing_is_checked_with_the_second_reader():
    """RapidAPI says the same of an account without stories and one it couldn't read."""
    follow("bar bar", "tuvo", "callada")
    storage.save_stories_state(
        StoriesState(accounts={"bar": StoryAccount(last_event="2026-12-20"), "tuvo": StoryAccount(stories=2)})
    )
    second = FakeReader("apify", found={"bar": [story(1)]}, sure=True, left=4.0, cost=0.007)
    record = sweep(FakeGemini({shows(1, seed=1): [party()]})).read_stories([FakeReader(), second])
    assert sorted(second.asked) == ["bar", "tuvo"] and len(events()) == 1
    assert record.read == {"rapidapi": 1, "apify": 2} and record.unread == 0


def test_a_night_with_no_story_at_all_means_the_reader_is_broken():
    accounts = [f"cuenta{number}" for number in range(config.STORY_EMPTY_NIGHT_ACCOUNTS)]
    follow(*accounts)
    second = FakeReader("apify", sure=True, left=4.9, cost=0.007)
    record = sweep(FakeGemini()).read_stories([FakeReader(), second])
    assert set(second.asked) <= set(accounts) and len(second.asked) == len(accounts)
    assert any("is it broken?" in problem for problem in record.problems)
    # Without the second one, they keep their turn.
    storage.save_stories_state(StoriesState())
    record = sweep(FakeGemini()).read_stories([FakeReader()])
    assert record.unread == len(accounts) and record.read == {}
    assert all(known.looked_at is None for known in storage.load_stories_state().accounts.values())


def test_both_readers_down_leave_every_account_for_the_next_night():
    follow("bar bar", "academia")
    second = FakeReader("apify", broken=("*",), left=4.0, cost=0.007)
    record = sweep(FakeGemini()).read_stories([FakeReader(broken=("*",)), second])
    assert record.unread == 2 and record.read == {} and len(record.problems) == 2
    assert storage.load_stories_state().nights[-1].unread == 2


def test_a_run_that_breaks_off_still_counts_as_a_failed_night():
    """The workflow lets the step fail: without a record, the health check would never know."""
    follow("bar bar", "academia")

    class Broken(FakeReader):
        def read(self, accounts):
            raise MemoryError

    for _ in range(3):
        with pytest.raises(MemoryError):
            sweep(FakeGemini()).read_stories([Broken()])
    nights = storage.load_stories_state().nights
    assert [night.unread for night in nights] == [2, 2, 2]
    assert health.stories_findings(nights)[0].level == "warning"


def test_a_burst_refused_at_the_start_doesnt_lose_the_night(monkeypatch):
    """24 Dec 2026: RapidAPI refused some of the first four requests without saying what was left, and nobody else was
    asked: 102 of 133 accounts unread, with 848 requests left. The real reader, its answers as they were."""
    accounts = [f"cuenta{number}" for number in range(12)]
    follow(*accounts)
    asked: list[str] = []

    def answer(status: int, body: dict, headers: dict[str, str]) -> SimpleNamespace:
        return SimpleNamespace(status_code=status, headers=CaseInsensitiveDict(headers), json=lambda: body)

    def get(url, params, **kwargs):
        asked.append(params["url"])
        if len(asked) in (2, 3, 4):
            return answer(429, {"message": "Too many requests"}, {})
        count = {"X-RateLimit-Requests-Remaining": "848", "X-RateLimit-Requests-Reset": "2499580"}
        return answer(400, {"message": "The instagram page is private"}, count)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(story_readers.time, "sleep", lambda seconds: None)
    record = sweep(FakeGemini()).read_stories([RapidApiReader("k")])
    assert record.unread == 0 and record.read == {"rapidapi": 12} and record.problems == []
    assert len(asked) == 12 + 3


def test_a_spent_reader_isnt_asked_again(monkeypatch):
    monkeypatch.setattr(config, "RAPIDAPI_AT_ONCE", 1)
    accounts = [f"cuenta{number}" for number in range(10)]
    follow(*accounts)
    first = FakeReader(spent_after=3)
    record = sweep(FakeGemini()).read_stories([first])
    assert len(first.asked) == 3 and record.unread == 7


def test_apify_that_doesnt_say_whats_left_isnt_used():
    follow("bar bar")
    second = FakeReader("apify", left=None)
    record = sweep(FakeGemini()).read_stories([FakeReader(broken=("*",)), second])
    assert second.asked == [] and record.unread == 1


# ---------- Gemini ----------


def test_without_gemini_left_the_accounts_keep_their_turn():
    follow("bar bar", "otro bar", "callada")
    gemini = FakeGemini({shows(1, seed=1): [party()], shows(2, seed=4): [party()]})
    gemini.fail_glance = OutOfTimeError("the run's time budget is used")
    reader = FakeReader(found={"bar": [story(1)], "otro": [story(2, "otro")]})
    record = sweep(gemini).read_stories([reader])
    assert record.out_of_time and record.unread == 2 and len(gemini.glanced) == 1  # not tried again for the other one
    state = storage.load_stories_state()
    assert state.accounts["callada"].looked_at  # nothing to read there: done
    assert "bar" not in state.accounts or state.accounts["bar"].looked_at is None


def test_a_story_gemini_couldnt_read_is_tried_again():
    follow("bar bar")
    key = shows(1, seed=1)
    gemini = FakeGemini({key: [party()]})
    gemini.fail_read = ExtractionError("busy")
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert record.unread == 1 and events() == [] and storage.load_processed_posts() == {}
    sweep(FakeGemini({key: [party()]})).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert len(events()) == 1


def test_an_event_under_way_isnt_past():
    """An intensive from the 21st to the 28th, announced again on the 24th: its first day is over, it isn't."""
    follow("academia")
    week = party("Intensivo de fin de año", event_type="workshop", date="2026-12-22", end_date="2026-12-28")
    gemini = FakeGemini({shows(1, seed=1): [week]})
    sweep(gemini).read_stories([FakeReader(found={"academia": [story(1, "academia")]})])
    assert [event.last_day for event in events()] == ["2026-12-28"]


def test_a_story_without_its_picture_doesnt_stop_the_others():
    follow("bar bar")
    key = shows(1, seed=1)
    reader = FakeReader(found={"bar": [story(1), story(2)]})  # nothing is served for the second one
    record = sweep(FakeGemini({key: [party()]})).read_stories([reader])
    assert len(events()) == 1 and record.unread == 1


def test_many_stories_are_looked_at_in_batches():
    follow("bar bar")
    for number in range(1, 12):
        shows(number, seed=number + 20)
    gemini = FakeGemini()
    sweep(gemini).read_stories([FakeReader(found={"bar": [story(n, hours_ago=n) for n in range(1, 12)]})])
    assert [count for _, count, _ in gemini.glanced] == [8, 3]


def test_a_story_gemini_refuses_doesnt_hide_the_accounts_others():
    """Gemini refuses a whole request for one picture (its safety filter): the account's other stories are looked at
    one by one, and the refused one isn't asked about again."""
    follow("bar bar")
    refused = shows(1, seed=1)
    gemini = FakeGemini({shows(2, seed=2): [party()]})
    gemini.refuses = refused
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1), story(2)]})])
    assert [event.title for event in events()] == [party().title] and record.unread == 0
    assert [count for _, count, _ in gemini.glanced] == [2, 1, 1]


def test_a_busy_moment_after_a_refusal_is_still_tried_again():
    follow("bar bar")
    refused = shows(1, seed=1)
    gemini = FakeGemini({shows(2, seed=2): [party()]})
    gemini.refuses, gemini.busy_alone = refused, 1  # the first story asked by itself: a 503
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1, hours_ago=2), story(2, hours_ago=4)]})])
    assert [event.title for event in events()] == [party().title] and record.unread == 0


def test_a_gemini_that_refuses_everything_leaves_the_accounts_unread_and_the_quota_alone():
    accounts = [f"cuenta{number}" for number in range(8)]
    follow(*accounts)
    found = {name: [story(2 * n, name), story(2 * n + 1, name)] for n, name in enumerate(accounts)}
    for number in range(16):
        shows(number, seed=number + 1)
    gemini = FakeGemini()
    gemini.fail_glance = RejectedRequestError("400")
    record = sweep(gemini).read_stories([FakeReader(found=found)])
    assert record.unread == 8
    alone = [count for _, count, _ in gemini.glanced if count == 1]
    assert len(alone) == 2 * config.STORY_SPLITS_PER_NIGHT


# ---------- never twice ----------


def publish_story(event, seed: int = 1, number: int = 1, account: str = "bar") -> None:
    key = shows(number, seed)
    gemini = FakeGemini({key: [event]})
    storage.save_stories_state(StoriesState())
    sweep(gemini).read_stories([FakeReader(found={account: [story(number, account)]})])


def test_the_same_flyer_reposted_every_day_isnt_read_again():
    """@bulevarsalsarooftop posts the same two flyers every day at the same time, each day a new story."""
    follow("bar bar")
    publish_story(party())
    shows(2, seed=1)
    gemini = FakeGemini({"seen-2": [party(title="Otro título, leído distinto")]})
    storage.save_stories_state(StoriesState())
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(2, hours_ago=1)]})])
    assert record.known == 1 and gemini.read == [] and len(events()) == 1
    assert storage.load_stories_state().accounts["bar"].last_event == "2026-12-24"  # it still announces events


def test_a_story_of_an_event_a_post_announced_isnt_read_when_its_title_says_so():
    """@esferalatinaoficial, 22 Dec 2026: three stories of an intensive its posts had announced."""
    follow("academia")
    run = sweep(FakeGemini())
    store_post(run, "academia", party("Intensivo Vacacional The Last Dance 2026", event_type="workshop"))
    key = shows(1, seed=1)
    gemini = FakeGemini({key: [party("The Last Dance - Intensivo Vacacional", event_type="workshop")]})
    record = sweep(gemini).read_stories([FakeReader(found={"academia": [story(1, "academia")]})])
    assert record.known == 1 and gemini.read == [] and len(events()) == 1
    assert storage.load_stories_state().accounts["academia"].last_event  # its stories do announce events


@pytest.mark.parametrize(
    ("title", "known"),
    [
        ("Real Charanga", True),
        ("REAL CHARANGA en vivo", True),
        ("Social", False),  # no distinctive word
        ("Taller con Real Charanga", False),  # another kind of event
        ("Aniversario Real Charanga", False),  # an occasion of its own, perhaps
        ("Orquesta La Suprema", False),
    ],
)
def test_known_by_title(title, known):
    event = stored("real-charanga-26-dic", "bar", title="Fiesta Real Charanga", date=PARTY_DAY)
    assert (known_by_title([event], "bar", title, PARTY_DAY) is not None) == known
    assert known_by_title([event], "bar", title, "2026-12-27") is None
    assert known_by_title([event], "otro", title, PARTY_DAY) is None


def test_the_same_template_with_another_date_is_another_event():
    """A weekly flyer with only its date changed looks the same to the hash (measured: 0 bits of 64)."""
    follow("bar bar")
    publish_story(party(title="Viernes de Bulevar"))
    shows(2, seed=1, note="2 ENE")
    gemini = FakeGemini({"seen-2": [party(title="Viernes de Bulevar", date="2027-01-02")]})
    storage.save_stories_state(StoriesState())
    sweep(gemini).read_stories([FakeReader(found={"bar": [story(2, hours_ago=1)]})])
    assert sorted(event.date for event in events()) == [PARTY_DAY, "2027-01-02"]


def store_post(run: Sweep, account: str, event, post_id: str = "p9", light: bool = False, seed: int = 7) -> None:
    """A post of a regular sweep, read and stored as any (SweepBase._store_analysis)."""
    post = {
        "id": post_id,
        "media_type": "IMAGE",
        "permalink": f"https://www.instagram.com/p/{post_id}/",
        "timestamp": "2026-12-24T23:00:00+0000",
        "caption": "Este sábado",
    }
    analysis = PostAnalysis(is_event_post=True, reason="", events=[event])
    assert run._store_analysis(account, post, [flyer(seed)], analysis, "fake-flash", light)


@pytest.mark.parametrize("same", ["yes", "no", "unsure", ExtractionError("busy"), QuotaExhaustedError("none left")])
def test_a_post_after_a_story_with_another_title(same):
    """The case the rules can't see: no time in the story, another title in the post."""
    follow("bar bar")
    publish_story(party())
    story_event = events()[0].id
    gemini = FakeGemini(same=same)
    run = sweep(gemini)
    store_post(run, "bar", party(title="Orquesta La Suprema en vivo", start_time="21:00", artists=["La Suprema"]))
    found = events()
    assert gemini.compared == [("Orquesta La Suprema en vivo", "Feria de Cali en Bulevar")]
    if same == "no":
        assert len(found) == 2
        return
    [event] = found  # never twice: joined, or the post's alone
    assert event.title == "Orquesta La Suprema en vivo" and event.start_time == "21:00"  # what the post says wins
    if same == "yes":
        assert event.id == story_event  # its link still works
        assert [item.media_type for item in event.media] == ["IMAGE", "STORY"]  # the post's flyer is the cover
    else:
        assert [item.media_type for item in event.media] == ["IMAGE"]
        saved = next(record for record in storage.load_processed_posts().values() if record.is_story)
        assert (saved.outcome, saved.detail, saved.event_ids) == ("discarded", "posible repetido", [])
        assert run.stats.changes[story_event].kind == "dropped"


@pytest.mark.parametrize("same", ["yes", "no", "unsure", ExtractionError("busy")])
def test_a_story_after_a_post_with_another_title(same):
    """@galeriacafelibro, 22 Dec 2026: a story's "Aires de Navidad" was the site's "Fiesta de Navidad con Punto
    Baré"."""
    follow("bar bar")
    post_event = party("Fiesta de Navidad con Punto Baré", start_time="18:00")
    run = sweep(FakeGemini())
    store_post(run, "bar", post_event)
    aires = party("Aires de Navidad", start_time="20:00", doubts=["sin precio"])
    gemini = FakeGemini({shows(1, seed=1): [aires]}, same=same)
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    found = events()
    assert len(found) == (2 if same == "no" else 1)
    kept = next(event for event in found if event.title == "Fiesta de Navidad con Punto Baré")
    assert kept.start_time == "18:00"  # a story never changes what a post said, though it's newer
    assert kept.doubts == []  # nor doubts it
    if same == "yes":
        assert record.events_merged == 1 and [item.media_type for item in kept.media] == ["IMAGE", "STORY"]
    elif same == "unsure":
        assert record.left_out == 1 and record.unread == 0
    elif same != "no":  # no model could say, twice: not published, and not settled either
        assert record.left_out == 0 and record.unread == 1 and len(gemini.compared) == 2


def test_a_story_of_the_whole_week_doesnt_stretch_one_of_its_classes():
    """@bureodancestudio, 22 Dec 2026: a story of its opening week joined one of the week's classes, each in a post."""
    follow("academia")
    run = sweep(FakeGemini())
    store_post(run, "academia", party("Taller de heels", event_type="workshop", start_time="17:00", venue="Sede 127"))
    week = party("Workshop de apertura", event_type="workshop", end_date="2026-12-29", venue="Sede 127")
    gemini = FakeGemini({shows(1, seed=1): [week]}, same="yes")
    sweep(gemini).read_stories([FakeReader(found={"academia": [story(1, "academia")]})])
    [event] = events()
    assert (event.title, event.date, event.end_date, event.start_time) == ("Taller de heels", PARTY_DAY, None, "17:00")


def test_another_accounts_post_of_the_same_night():
    """The band posts the bar's night: the venue is what ties them."""
    follow("bar bar", "orquesta")
    publish_story(party())
    gemini = FakeGemini(same="yes")
    store_post(sweep(gemini), "orquesta", party("La Suprema en concierto", start_time="21:00"))
    [event] = events()
    assert event.account == "bar" and len(event.media) == 2


def test_two_bars_with_the_same_party_name_are_two_events():
    """Bulevar Rooftop and Bulevar Salsa Bar, 25 Dec 2026: one owner, one party name, two places."""
    follow("rooftop bar", "salsabar bar")
    publish_story(party("Viernes de Bulevar", venue="Bulevar Rooftop"), account="rooftop")
    key = shows(2, seed=4)
    gemini = FakeGemini({key: [party("Viernes de Bulevar", venue="Bulevar Salsa Bar")]})
    storage.save_stories_state(StoriesState())
    sweep(gemini).read_stories([FakeReader(found={"salsabar": [story(2, "salsabar")]})])
    assert sorted(event.venue for event in events()) == ["Bulevar Rooftop", "Bulevar Salsa Bar"]
    assert gemini.compared == []  # different known venues: nothing to ask


def test_the_same_flyer_on_the_same_day_needs_no_question():
    follow("bar bar")
    publish_story(party(), seed=3)
    gemini = FakeGemini(same="no")
    store_post(sweep(gemini), "bar", party("Leído de otra forma", start_time="21:00"), seed=3)
    assert len(events()) == 1 and gemini.compared == []


def test_a_post_joined_to_another_accounts_story_stays_so_when_read_again():
    """Flash re-reads a post a lighter model read: its event is the story's still, without asking again."""
    follow("bar bar", "orquesta")
    publish_story(party())
    store_post(sweep(FakeGemini(same="yes")), "orquesta", party("La Suprema", start_time="21:00"), light=True)
    gemini = FakeGemini(same="unsure")
    store_post(sweep(gemini), "orquesta", party("La Suprema en concierto", start_time="22:00"))
    [event] = events()
    assert len(event.media) == 2 and gemini.compared == [] and event.start_time == "22:00"


def test_a_story_the_owner_added_never_gives_way():
    follow("bar bar")
    by_hand = stored("fiesta-26-dic", "bar", [media("story-00000000000000aa", "STORY")], title="Fiesta", date=PARTY_DAY)
    storage.save_events([by_hand])
    record = ProcessedPost(
        account="bar", permalink="x", processed_at=THURSDAY.isoformat(), is_event_post=True, reason="", model="m"
    )
    record.by_hand, record.event_ids = True, ["fiesta-26-dic"]
    storage.save_processed_posts({"story-00000000000000aa": record})
    store_post(sweep(FakeGemini(same="unsure")), "bar", party("Otra cosa", start_time="21:00"))
    assert len(events()) == 2


def test_two_posts_are_never_compared():
    """Between posts nothing changes: Gemini's same_as and the rules, as before."""
    follow("academia")
    gemini = FakeGemini(same="yes")
    run = sweep(gemini)
    store_post(run, "academia", party("Social de Navidad", start_time="20:00"), "p1")
    store_post(run, "academia", party("Taller de bachata", start_time="15:00"), "p2")
    assert len(events()) == 2 and gemini.compared == []


# ---------- around it ----------


def test_stories_dont_change_whose_posts_are_read():
    """Turns go by posts: an account whose stories announce nothing isn't "unproductive", nor one whose story came after
    the event short-notice."""
    records = [
        ProcessedPost(
            account="bar",
            permalink="x",
            processed_at=(THURSDAY - timedelta(days=day)).isoformat(),
            is_event_post=False,
            reason="",
            model="m",
            outcome="discarded",
            detail="ya pasó",
            image_hashes=["0" * 16],
        )
        for day in range(config.UNPRODUCTIVE_AFTER_POSTS + 5)
    ]
    state = AccountState(
        first_seen="2026-10-01", backfill_done=True, last_swept_at=THURSDAY.isoformat(), latest_post="2026-12-24"
    )
    overdue = overdue_by_account(["bar"], {"bar": state}, records, [], THURSDAY)
    assert overdue["bar"] == -config.SWEEP_EVERY_HOURS  # daily
    assert missed_as_past(records, THURSDAY) == {}
    assert unproductive_accounts([]) == set()


def night_record(day: int, due: int = 20, unread: int = 0, problems=()) -> StoryNightRecord:
    return StoryNightRecord(at=f"2026-12-{day}T21:20:00-05:00", due=due, unread=unread, problems=list(problems))


def test_the_health_check_warns_when_the_readers_stop():
    good, bad = night_record(18), night_record(23, unread=20, problems=["rapidapi: 403 Forbidden"])
    assert health.stories_findings([]) == [] and health.stories_findings([bad, good]) == []
    [notice] = health.stories_findings([good, bad])
    assert notice.level == "notice" and "403 Forbidden" in notice.text
    [warning] = health.stories_findings([good, bad, bad, bad])
    assert warning.level == "warning" and warning.key == "stories-unread"


LINES = json.loads((Path(__file__).parent / "fixtures" / "stories_lines.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", LINES["cases"], ids=lambda case: case["text"][:40])
def test_the_status_line_says_the_same_as_the_admin_pages(case):
    assert status.stories_line(case["stories"], datetime.fromisoformat(LINES["now"])) == case["text"]


def test_the_status_has_the_last_night():
    assert status.stories_of(StoriesState(), THURSDAY) is None
    state = StoriesState(
        accounts={"bar": StoryAccount(last_event="2026-12-20"), "b": StoryAccount()},
        readers={"rapidapi": ReaderLeft(left=865, resets_at="2027-01-22T21:00:00-05:00")},
        nights=[night_record(18), night_record(24)],
    )
    found = status.stories_of(state, THURSDAY)
    assert found["last"]["at"].startswith("2026-12-24") and found["active"] == 1
    assert found["readers"]["rapidapi"]["left"] == 865


def test_the_command_records_the_night_for_the_history(monkeypatch, tmp_path):
    follow("bar bar")
    key = shows(1, seed=1)
    monkeypatch.setattr(command, "readers_from_env", lambda: [FakeReader(found={"bar": [story(1)]})])
    gemini = FakeGemini({key: [party()]})
    given = []
    monkeypatch.setattr(command, "EventExtractor", lambda key_, deadline: given.append(deadline) or gemini)
    monkeypatch.setenv("RUN_STARTED_AT", "2026-12-25T02:00:00Z")  # 21:00 in Bogotá, a quarter of an hour ago
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("META_ACCESS_TOKEN", "k")
    monkeypatch.setenv("IG_USER_ID", "1")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    command.main([])
    assert gemini.pool.busy_pauses == dict.fromkeys(config.LITE_MODELS, config.STORY_LITE_PAUSE_SECONDS)
    # The night ends by the clock: 80 minutes after the run started, so the 15 already gone aren't added.
    assert given[0] - time.monotonic() == pytest.approx(65 * 60, abs=30)
    [run] = changes.load_admin_runs()
    assert run.action == "stories" and run.change_counts == {"new": 1}
    assert "1 new events" in summary.read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="desconocida"):
        command.main(["desconocida"])


def test_the_command_does_nothing_on_other_nights(monkeypatch):
    monkeypatch.setattr(command, "readers_from_env", lambda: [FakeReader()])
    monkeypatch.setattr(config, "now_bogota", lambda: datetime(2026, 12, 22, 21, 20, tzinfo=BOGOTA))  # a Tuesday
    command.main([])  # not even Gemini's key is needed
    assert not config.STORIES_FILE.exists()


def test_the_sweeps_job_asks_whether_it_is_a_night_for_the_stories(monkeypatch, capsys):
    """The step's output that starts the `stories` job, or doesn't: no key needed, and nothing else printed."""
    command.main(["--tonight"])
    monkeypatch.setattr(config, "now_bogota", lambda: datetime(2026, 12, 22, 21, 20, tzinfo=BOGOTA))  # a Tuesday
    command.main(["--tonight"])
    assert capsys.readouterr().out.splitlines() == ["stories=true", "stories=false"]
    assert not config.STORIES_FILE.exists()


def test_a_story_id_keeps_the_shape_of_one_added_by_hand():
    identifier = stories.instagram_story_id("4057428272806659305")
    assert stories.is_story_id(identifier)
    assert int(identifier.removeprefix("story-"), 16) == 4057428272806659305  # and Instagram's own can be read back


# ---------- the audit of 23 Dec 2026 ----------


@pytest.mark.parametrize("step", ["glance", "read", "same"])
def test_what_a_busy_gemini_didnt_answer_is_tried_again_the_same_night(step):
    """A story is gone after 24 hours: left for the next night, its event was lost."""
    follow("bar bar", "academia")
    store_post(sweep(FakeGemini()), "bar", party("Taller de la tarde", start_time="15:00"))
    gemini = FakeGemini({shows(1, seed=1): [party("Gran Fiesta", start_time="21:00")]})
    gemini.busy_once = {step}
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert sorted(event.title for event in events()) == ["Gran Fiesta", "Taller de la tarde"]
    assert (record.unread, record.stories, record.announcing, record.events_new) == (0, 1, 1, 1)  # each counted once
    assert storage.load_stories_state().accounts["bar"].looked_at


def test_a_picture_that_didnt_load_is_tried_again_the_same_night(monkeypatch):
    follow("bar bar")
    key = shows(1, seed=1)
    tries = []

    def picture(item, retries):
        tries.append(item.id)
        if len(tries) == 1:
            raise OSError("timeout")
        return PICTURES[item.image_url]

    monkeypatch.setattr(story_night, "story_image", picture)
    record = sweep(FakeGemini({key: [party()]})).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert len(events()) == 1 and record.unread == 0


def test_another_try_for_a_picture_spends_no_reader_nor_gemini_request(monkeypatch):
    """25 Dec 2026: with one picture that never loaded, each new try showed Gemini the account's other stories again."""
    follow("bar bar")
    gemini = FakeGemini({shows(1, seed=1): [party()], shows(2, seed=5): None})
    reader = FakeReader(found={"bar": [story(1), story(2), story(3)]})  # the third has no picture
    record = sweep(gemini).read_stories([reader])
    assert record.unread == 1 and len(events()) == 1
    assert reader.asked == ["bar"]
    assert [shown for _, shown, _ in gemini.glanced] == [2] and len(gemini.read) == 1


def test_a_picture_that_loads_later_is_the_only_one_shown_to_gemini(monkeypatch):
    follow("bar bar")
    gemini = FakeGemini({shows(1, seed=1): None, shows(2, seed=5): [party()]})
    late, tries = "https://images/2.jpg", []

    def picture(item, retries):
        tries.append(item.image_url)
        if item.image_url == late and tries.count(late) == 1:
            raise OSError("timeout")
        return PICTURES[item.image_url]

    monkeypatch.setattr(story_night, "story_image", picture)
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1), story(2)]})])
    assert record.unread == 0 and len(events()) == 1
    assert [shown for _, shown, _ in gemini.glanced] == [1, 1] and tries.count("https://images/1.jpg") == 1


def test_a_story_that_broke_something_is_still_tried_again(monkeypatch):
    follow("bar bar")
    gemini = FakeGemini({shows(1, seed=1): [party()]})
    broken = [RuntimeError("odd")]
    known = Sweep._known

    def odd_once(self, *args):
        if broken:
            raise broken.pop()
        return known(self, *args)

    monkeypatch.setattr(Sweep, "_known", odd_once)
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert record.unread == 0 and len(events()) == 1


def test_the_second_try_waits_for_a_busy_model_and_only_when_theres_time(monkeypatch):
    follow("bar bar")
    waited = []
    monkeypatch.setattr(story_night.time, "sleep", waited.append)
    key = shows(1, seed=1)
    for wait, found in ((240.0, 1), (None, 0)):
        storage.save_events([])
        storage.save_processed_posts({})
        storage.save_stories_state(StoriesState())
        gemini = FakeGemini({key: [party()]})
        gemini.busy_once, gemini.wait = {"glance"}, wait
        record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
        assert len(events()) == found and record.unread == 1 - found
    assert waited == [240.0]


def test_an_overload_that_lasts_is_waited_for_round_after_round(monkeypatch):
    """23 Dec 2026, a replay while Google was overloaded: both Flash-Lites paused lost 12 of 62 accounts."""
    follow("bar bar", "otro bar")
    waited = []
    monkeypatch.setattr(story_night.time, "sleep", waited.append)
    gemini = FakeGemini({shows(1, seed=1): [party()], shows(2, seed=4): [party("Otra fiesta", venue="Otro bar")]})
    gemini.busy_looks, gemini.wait = 5, 90.0  # both accounts twice, and one a third time
    reader = FakeReader(found={"bar": [story(1)], "otro": [story(2, "otro")]})
    record = sweep(gemini).read_stories([reader])
    assert len(events()) == 2 and record.unread == 0 and waited == [90.0] * 3
    assert sorted(reader.asked) == ["bar", "otro"]  # no more of the readers' free requests

    storage.save_stories_state(StoriesState())
    storage.save_processed_posts({})
    waited.clear()
    broken = FakeReader(found={"bar": [story(3)]})  # its picture never loads: not Gemini's fault, not insisted on
    gemini = FakeGemini()
    record = sweep(gemini).read_stories([broken], ["bar"])
    assert record.unread == 1 and waited == [0.0]


@pytest.mark.parametrize("error", [OutOfTimeError("no time"), GeminiKeyError("revoked")])
def test_once_gemini_stops_no_more_free_requests_are_spent(monkeypatch, error):
    """1,000 requests a month: stories nobody would read took one each."""
    monkeypatch.setattr(config, "RAPIDAPI_AT_ONCE", 1)
    accounts = [f"cuenta{number}" for number in range(30)]
    follow(*accounts, "rota")
    for number in range(30):
        shows(number, seed=number)

    class Slow(FakeReader):
        def read(self, accounts):
            time.sleep(0.02)
            return super().read(accounts)

    first = Slow(found={account: [story(number, account)] for number, account in enumerate(accounts)})
    second = FakeReader("apify", left=4.0, cost=0.007)
    gemini = FakeGemini()
    gemini.fail_glance = error
    if isinstance(error, GeminiKeyError):
        with pytest.raises(GeminiKeyError):
            sweep(gemini).read_stories([first, second])
    else:
        assert sweep(gemini).read_stories([first, second]).unread == 31
    assert len(first.asked) < 10 and second.asked == []


def test_a_known_night_in_a_weeks_agenda_doesnt_hide_the_others():
    """@el_bochinche_cafe_'s "Agenda semanal" (22 Dec 2026) lists five nights: the first was on the site."""
    follow("bar bar")
    store_post(sweep(FakeGemini()), "bar", party("Ven, no tardes tanto"))
    agenda = [party("Ven, no tardes tanto"), party("Gran Fiesta de Reyes", date="2027-01-05")]
    sweep(FakeGemini({shows(1, seed=1): agenda})).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert [event.title for event in events()] == ["Ven, no tardes tanto", "Gran Fiesta de Reyes"]


def hide_the_event() -> None:
    sweep(FakeGemini()).hide_event(events()[0].id)


def hide_its_story() -> None:
    sweep(FakeGemini()).hide_story(events()[0].media[0].post_id)


@pytest.mark.parametrize("hide", [hide_the_event, hide_its_story])
@pytest.mark.parametrize(("seed", "same"), [(1, "no"), (4, "yes"), (4, "unsure")])  # the same flyer again, or another
def test_what_the_owner_hid_doesnt_come_back_with_the_next_days_story(hide, seed, same):
    """Bars post theirs again every day until the night, each time a new story, read with another title."""
    follow("bar bar")
    publish_story(party())
    hide()
    gemini = FakeGemini({shows(2, seed): [party("Orquesta en vivo", start_time="22:00")]}, same=same)
    storage.save_stories_state(StoriesState())
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(2, hours_ago=1)]})])
    assert events() == [] and record.left_out == 1


@pytest.mark.parametrize("hide", [hide_the_event, hide_its_story])
def test_another_event_of_that_bar_is_still_published(hide):
    follow("bar bar")
    publish_story(party())
    hide()
    shows(3, seed=1)  # the same template, another date
    gemini = FakeGemini({"seen-3": [party("Fiesta de Reyes", date="2027-01-05")]})
    storage.save_stories_state(StoriesState())
    sweep(gemini).read_stories([FakeReader(found={"bar": [story(3, hours_ago=1)]})])
    assert [event.date for event in events()] == ["2027-01-05"]


def test_a_post_brings_back_an_event_hidden_only_with_its_story():
    """ "Ocultar historia" is about the story (misread, say); "Ocultar" is about the event."""
    follow("bar bar")
    publish_story(party(start_time="21:00"))
    event_id = events()[0].id
    hide_its_story()
    run = sweep(FakeGemini())
    store_post(run, "bar", party(start_time="21:00"))
    assert [event.id for event in events()] == [event_id] and storage.load_hidden_events() == {}
    assert run.stats.changes[event_id].detail == "oculto antes, publicado de nuevo por una publicación que lo anuncia"
    hide_the_event()
    store_post(sweep(FakeGemini()), "bar", party(start_time="21:00"), post_id="p10")
    assert events() == []


def test_an_event_that_gave_way_is_whole_again_when_the_post_fails(monkeypatch):
    follow("bar bar")
    publish_story(party())
    run = sweep(FakeGemini(same="unsure"))

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(run, "_add_readings", fail)
    with pytest.raises(RuntimeError):
        store_post(run, "bar", party("Otra", start_time="21:00"))
    [event] = run.events
    record = run.processed[event.media[0].post_id]
    assert (record.outcome, record.event_ids) == ("event", [event.id]) and run.stats.changes == {}


def test_an_event_hidden_by_hand_stays_hidden_when_the_post_that_brings_it_back_fails(monkeypatch):
    """The event is put back as it was (off the site): so is its place among the hidden ones."""
    follow("bar bar")
    publish_story(party(start_time="21:00"))
    hide_its_story()
    hidden = storage.load_hidden_events()
    run = sweep(FakeGemini())

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(run, "_record_processed", fail)
    with pytest.raises(RuntimeError):
        store_post(run, "bar", party(start_time="21:00"))
    assert run.events == [] and run.hidden == hidden


def test_a_first_reader_that_hangs_leaves_time_for_the_backup(monkeypatch):
    """135 accounts, each request hanging for its whole minute: the workflow's step ended before the backup was asked
    for one (the audit of 23 Dec 2026)."""
    accounts = [f"cuenta{number}" for number in range(60)]
    follow(*accounts)
    first, second = FakeReader(broken=("*",)), FakeReader("apify", sure=True, left=4.0, cost=0.007)
    record = sweep(FakeGemini()).read_stories([first, second])
    assert config.STORY_READER_FAILURES <= len(first.asked) < config.STORY_READER_FAILURES + config.RAPIDAPI_AT_ONCE
    assert second.asked and record.unread == 60 - len(second.asked)

    # A slow one (it answers, a minute each) stops while the backup's longest runs can still look at everyone.
    clock = [1000.0]
    monkeypatch.setattr(story_night.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(config, "RAPIDAPI_AT_ONCE", 1)

    class Slow(FakeReader):
        def read(self, accounts):
            clock[0] += 60
            return super().read(accounts)

    slow, second = Slow(sure=True), FakeReader("apify", sure=True, left=4.0, cost=0.007)
    storage.save_stories_state(StoriesState())
    gemini = FakeGemini()
    gemini.deadline = clock[0] + 60 * 60
    sweep(gemini).read_stories([slow, second])
    assert len(slow.asked) == (60 * 60 - 3 * config.APIFY_TIMEOUT_SECONDS) / 60 and second.asked
    # In a short night the backup's runs don't all fit: each has half, or the first would never be asked.
    slow, gemini = Slow(sure=True), FakeGemini()
    storage.save_stories_state(StoriesState())
    gemini.deadline = clock[0] + 10 * 60
    sweep(gemini).read_stories([slow, FakeReader("apify", sure=True, left=4.0, cost=0.007)])
    assert len(slow.asked) == 5


def test_scattered_failures_dont_stop_the_first_reader():
    accounts = [f"cuenta{number}" for number in range(60)]
    follow(*accounts)
    first = FakeReader(sure=True, broken=tuple(accounts[::2]))
    sweep(FakeGemini()).read_stories([first])
    assert len(first.asked) == 60


def test_no_run_of_the_backup_starts_that_couldnt_end_in_time():
    follow("bar bar", "otro bar")
    second = FakeReader("apify", sure=True, left=4.0, cost=0.007)
    gemini = FakeGemini()
    gemini.deadline = time.monotonic() + 180
    record = sweep(gemini).read_stories([FakeReader(broken=("*",)), second])
    assert second.asked == [] and record.unread == 2


def test_a_flyer_that_cant_be_opened_is_compared_without_it():
    """It ended that account's whole turn in the sweep."""
    follow("bar bar")
    publish_story(party())
    run = sweep(FakeGemini())
    post = {
        "id": "p9",
        "media_type": "IMAGE",
        "permalink": "https://www.instagram.com/p/p9/",
        "timestamp": "2026-12-24T12:00:00+0000",
    }
    analysis = PostAnalysis(is_event_post=True, reason="", events=[party("Otra cosa", start_time="22:00")])
    assert (
        run._store_analysis("bar", post, [b"not an image"], analysis, "fake-flash", False) is False
    )  # left for the next run
    assert run.extractor.compared == [("Otra cosa", "Feria de Cali en Bulevar")]


# ---------- every account looked at before any story is read (1 Jan 2027) ----------


def spends_the_time_reading(gemini: FakeGemini, readings: int) -> None:
    """The night's time ends after so many full readings, as on 31 Dec 2026."""
    extract = gemini.extract

    def limited(*args, **kwargs):
        if len(gemini.read) >= readings:
            raise OutOfTimeError("the run's time budget is used")
        return extract(*args, **kwargs)

    gemini.extract = limited


def test_slow_readings_dont_keep_the_other_accounts_from_being_looked_at(monkeypatch):
    """31 Dec 2026: the first accounts' readings took the whole night, and 38 accounts with 80 stories, all fetched,
    were never looked at. Now each is, and the time left goes to the soonest event."""
    monkeypatch.setattr(config, "RAPIDAPI_AT_ONCE", 1)
    follow("lejos bar", "pronto bar", "sin_fiesta")
    says = {
        shows(1, seed=1): [party("Congreso", date="2027-02-20")],
        shows(2, seed=4): [party("Hoy mismo", date="2026-12-24", venue="Pronto")],
        shows(3, seed=9): None,
    }
    gemini = FakeGemini(says)
    spends_the_time_reading(gemini, 1)
    found = {"lejos": [story(1, "lejos")], "pronto": [story(2, "pronto")], "sin_fiesta": [story(3, "sin_fiesta")]}
    record = sweep(gemini).read_stories([FakeReader(found=found)])
    assert [account for account, _, _ in gemini.glanced] == ["lejos", "pronto", "sin_fiesta"]
    assert [event.title for event in events()] == ["Hoy mismo"]
    assert record.unread == 1 and record.lost == {"lejos": 1} and record.out_of_time
    accounts = storage.load_stories_state().accounts
    assert accounts["pronto"].looked_at and accounts["sin_fiesta"].looked_at and not accounts["lejos"].looked_at
    assert set(record.minutes) == {"looks", "readings", "again"}


def test_an_event_without_a_day_or_already_over_is_read_last():
    def reading(number: int, day: str | None) -> story_night._Reading:
        glance = StoryGlance(
            story=1, announces_event=True, reason="", title=None, styles_named=[], date=day, several=False
        )
        return story_night._Reading(story(number), b"", glance)

    days = [None, "2027-01-30", "2026-12-20", "2026-12-24", "2026-12-26"]
    line = sorted((reading(n, day) for n, day in enumerate(days)), key=lambda item: item.order(THURSDAY.date()))
    assert [item.glance.date for item in line] == ["2026-12-24", "2026-12-26", "2027-01-30", None, "2026-12-20"]


def test_the_same_flyer_twice_in_a_night_is_read_once():
    """Every story is looked at before the first is read, so whether an event is already on the site is asked when its
    turn to be read comes, not at the look."""
    follow("bar bar")
    gemini = FakeGemini({shows(1, seed=1): [party()], shows(2, seed=1): [party()]})
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1, hours_ago=5), story(2)]})])
    assert len(events()) == 1 and len(gemini.read) == 1
    assert (record.announcing, record.known, record.events_new, record.unread, record.lost) == (2, 1, 1, 0, {})


def test_a_reading_that_failed_isnt_looked_at_again():
    follow("bar bar")
    gemini = FakeGemini({shows(1, seed=1): [party()]})
    gemini.busy_once = {"read"}
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)]})])
    assert len(events()) == 1 and record.unread == 0
    assert len(gemini.glanced) == 1 and len(gemini.read) == 2


def test_the_readings_go_on_when_only_the_looks_are_out_of_quota(monkeypatch):
    """Flash-Lite's day ends at a look: what was already found is still read, by the models that read."""
    monkeypatch.setattr(config, "RAPIDAPI_AT_ONCE", 1)
    follow("bar bar", "otro bar")
    gemini = FakeGemini({shows(1, seed=1): [party()], shows(2, seed=4): [party("Otra", venue="Otro")]})
    look = gemini.glance_stories

    def once(*args, **kwargs):
        if gemini.glanced:
            raise QuotaExhaustedError("Flash-Lite is out")
        return look(*args, **kwargs)

    gemini.glance_stories = once
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1)], "otro": [story(2, "otro")]})])
    assert [event.title for event in events()] == [party().title] and record.unread == 1


def test_the_health_check_says_when_fetched_stories_were_lost():
    """31 Dec 2026: 38 of 136 accounts, under half, so nothing said a word."""
    lost = {f"cuenta{number}": 2 for number in range(38)}
    night = night_record(31, due=136, unread=38, problems=["gemini: the run's time budget is used"])
    night.lost, night.out_of_time = lost, True
    [warning] = health.stories_findings([night])
    assert (warning.level, warning.key) == ("warning", "stories-lost")
    assert "76 stories" in warning.text and "and 33 more" in warning.text and "time budget" in warning.text
    night.lost, night.out_of_time, night.unread = {"bar": 1}, False, 1  # a picture that never loaded
    [notice] = health.stories_findings([night])
    assert notice.level == "notice" and "@bar" in notice.text
    assert health.stories_findings([night, night_record(31)]) == []


def test_the_stories_are_read_by_their_events_day_whatever_order_they_came_in(monkeypatch):
    monkeypatch.setattr(config, "RAPIDAPI_AT_ONCE", 1)
    days = {"a": "2027-01-15", "b": "2026-12-24", "c": "2027-02-20", "d": "2026-12-27"}
    follow(*days)
    numbers = {account: number for number, account in enumerate(days, 1)}
    says = {shows(n, seed=n * 3): [party(f"Fiesta {a}", date=days[a], venue=a)] for a, n in numbers.items()}
    gemini = FakeGemini(says)
    found = {account: [story(number, account)] for account, number in numbers.items()}
    sweep(gemini).read_stories([FakeReader(found=found)])
    assert [account for account, _ in gemini.read] == ["b", "d", "a", "c"]


def test_a_story_waiting_to_be_read_isnt_looked_at_again_with_its_accounts_others(monkeypatch):
    """One story's reading fails and another's picture didn't load: the next try reads the first and looks at the
    second. Looked at again, the first would be read twice."""
    follow("bar bar")
    gemini = FakeGemini({shows(1, seed=1): [party()], shows(2, seed=5): None})
    gemini.busy_once = {"read"}
    late, tries = "https://images/2.jpg", []

    def picture(item, retries):
        tries.append(item.image_url)
        if item.image_url == late and tries.count(late) == 1:
            raise OSError("timeout")
        return PICTURES[item.image_url]

    monkeypatch.setattr(story_night, "story_image", picture)
    record = sweep(gemini).read_stories([FakeReader(found={"bar": [story(1), story(2)]})])
    assert [shown for _, shown, _ in gemini.glanced] == [1, 1] and len(gemini.read) == 2  # the failed one, and again
    assert (record.unread, record.lost, record.events_new) == (0, {}, 1)
