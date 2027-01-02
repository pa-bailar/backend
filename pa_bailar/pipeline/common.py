"""What every part of the pipeline shares: run statistics, the clients it talks to, its errors, and turning a post's
images into flyers and media records."""

import hashlib
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Protocol

import httpx2
from google.genai import errors as genai_errors

from .. import clips, config, storage
from ..batching import BatchItem, BatchReading
from ..changes import ChangeKind, EventChange, change, noted
from ..external import ExternalReport
from ..gemini import ExtractionError, quota_reset
from ..instagram import CallReading, Post, download_image, image_urls, slide_count, video_url
from ..instagram_usage import ReadsSummary, StopReason
from ..models import (
    EventDetails,
    EventMedia,
    ExtractedEvent,
    PostAnalysis,
    SameEvent,
    StoredEvent,
    StoryAnalysis,
    StoryGlance,
    Triage,
)
from ..normalize import GUESSED_PLACE_DOUBT
from ..text import clock, fold

# Errors that leave a post pending (retried next run) instead of stopping the sweep.
# OSError covers network and image errors; httpx2.TransportError, Gemini's timeouts and dropped connections.
RETRYABLE_ERRORS = (ExtractionError, genai_errors.APIError, OSError, httpx2.TransportError)

# Why an event read after its last day isn't published (ProcessedPost.detail, among others: "fuera de Bogotá, ya
# pasó"): what admin why explains, and what makes an account short-notice when a turn's read finds it
# (sweep.missed_as_past).
ENDED = "ya pasó"
# Why a story's event isn't published although a post's would be (story_doubts), and why one that may be on the site
# already isn't (twins.py).
NO_VENUE = "sin lugar"
NOT_SURE = "lectura dudosa"
CITY_UNKNOWN = "ciudad sin confirmar"
MAYBE_REPEATED = "posible repetido"


class PostSource(Protocol):
    """Where posts come from: InstagramClient (tests pass a fake). Its readings of Instagram's quota (0-100, Meta's
    usage headers: InstagramClient._read_usage): the share used now, where the sweep stops, and the run's peak with
    each of Meta's measures, which the run records; and its latest call (Meta's time, the usage per header), which
    the sweep records per read (instagram_usage.ReadCosts)."""

    app_usage_percent: int
    peak_usage_percent: int
    peak_usage_detail: dict[str, int]
    last_call: CallReading | None

    def check_token(self) -> str: ...
    def fetch_recent_posts(self, account: str, limit: int = ...) -> list[Post]: ...


class Extractor(Protocol):
    """What reads posts: EventExtractor (tests pass a fake)."""

    @property
    def deadline(self) -> float: ...  # time.monotonic() after which no request starts
    def can_extract_with_flash(self) -> bool: ...
    def can_upgrade(self) -> bool: ...
    def flash_ready_at(self) -> float | None: ...
    def reserve_flash(self, share: float) -> None: ...
    def can_analyze(self) -> bool: ...
    def models_unavailable(self) -> list[str]: ...
    def requests_this_run(self) -> dict[str, int]: ...
    def external_report(self) -> ExternalReport: ...
    def triage(
        self, account: str, post: Post, published: datetime, images: list[bytes], rules: str = ...
    ) -> tuple[Triage, str]: ...
    def extract(
        self,
        account: str,
        post: Post,
        published: datetime,
        images: list[bytes],
        known_events: list[StoredEvent],
        allow_provisional: bool = ...,
        rules: str = ...,
        last_resort: bool = ...,
    ) -> tuple[PostAnalysis, str, bool]: ...
    def extract_batch(self, account: str, items: list[BatchItem], known_events: list[StoredEvent]) -> BatchReading: ...
    def extract_story(
        self,
        images: list[bytes],
        taken: datetime,
        account: str | None,
        notes: str | None,
        known_events: list[StoredEvent],
    ) -> tuple[StoryAnalysis, str, bool]: ...
    def glance_stories(
        self, account: str, shown: list[tuple[datetime, bytes]], rules: str = ...
    ) -> dict[int, StoryGlance]: ...
    def stories_wait(self) -> float | None: ...
    def same_event(
        self, first: tuple[str, EventDetails, bytes | None], second: tuple[str, EventDetails, bytes | None]
    ) -> SameEvent: ...


@dataclass
class AccountStats:
    posts_analyzed: int = 0
    events_new: int = 0
    events_merged: int = 0
    pending: int = 0  # posts left for the next run (no quota or time left, or an error)
    errors: int = 0  # real failures only: waiting for quota or time isn't an error
    backfill: bool = False  # this run was (part of) the account's first, deeper sweep
    fetch_failed: bool = False
    latest_post: str | None = None  # date (YYYY-MM-DD) of the account's newest post, to notice abandoned accounts


@dataclass
class RunStats:
    accounts: int = 0
    posts_analyzed: int = 0
    posts_triaged_out: int = 0  # not events, decided by the light model alone
    events_new: int = 0
    events_merged: int = 0  # a post added to an event already announced by another post
    events_discarded: int = 0  # recurring or without a date
    provisional: int = 0  # posts extracted by the light model this run
    upgraded: int = 0  # provisional posts re-extracted with Flash this run
    # Accounts read beyond their turn, only for their provisional posts (Sweep._upgrade_by_urgency): not in `accounts`
    # (the turn's), each still one Instagram read (`instagram_reads`); and the posts such a read didn't return.
    upgrade_reads: int = 0
    upgrade_misses: int = 0
    # Flash's reading against a lighter model's, on events only lighter models had read (Sweep._audit_upgrade):
    # "compared" events, "dropped" ones, and per field how many Flash changed (date, start_time, title…).
    upgrade_changes: dict[str, int] = field(default_factory=dict)  # a dict: asdict() would mangle a Counter
    # Flash's second opinion on posts the triage ruled out this run (Sweep._check_triage): the posts it read, and those
    # it found a published event in (the triage's misses, stored as any Flash reading).
    triage_checked: int = 0
    triage_misses: int = 0
    reanalyzed: int = 0  # posts analyzed again because their caption was edited
    # Batched extraction (config.EXTRACTION_BATCH_POSTS, pipeline/batches.py): the shared requests sent, the posts
    # stored from them, and the posts read again alone (left out of a batch's answer, or the batch failed) and recorded:
    # one that couldn't be read then (no quota or time left, an error) is counted as pending, not here.
    batch_requests: int = 0
    batched_posts: int = 0
    batch_rereads: int = 0
    pending: int = 0
    errors: int = 0
    events_expired: int = 0  # ended more than EVENT_RETENTION_DAYS ago
    processed_forgotten: int = 0  # analyzed-post records older than PROCESSED_RETENTION_DAYS
    flyers_removed: int = 0
    rate_limited: bool = False  # Instagram throttled the app: accounts after that one wait for the next run
    out_of_time: bool = False  # the run used its time budget: some posts wait for the next run
    gemini_requests: dict[str, int] = field(default_factory=dict)  # per Gemini model, and per external provider
    models_unavailable: list[str] = field(default_factory=list)  # Gemini models this key couldn't use
    external: ExternalReport = field(default_factory=ExternalReport)  # the last resort (Groq, OpenRouter) this run
    due_accounts: list[str] = field(default_factory=list)  # whose turn it was (the ones not read wait for the next run)
    instagram_usage: int = 0  # the highest share of Instagram's quota used during the run (0-100)
    instagram_usage_detail: dict[str, int] = field(default_factory=dict)  # its measures (instagram.USAGE_MEASURES)
    instagram_reads: ReadsSummary | None = None  # Meta's time and the quota's share per read (instagram_usage.py)
    instagram_stop: StopReason | None = None  # why it stopped reading accounts early, if it did
    by_account: dict[str, AccountStats] = field(default_factory=dict)
    # What happened to which event, one change per event by id (changes.py): the admin page's history. Not in meta.json.
    changes: dict[str, EventChange] = field(default_factory=dict)

    def note(self, kind: ChangeKind, event: StoredEvent, detail: str | None = None) -> None:
        """Note what happened to an event this run (changes.noted: one per event)."""
        noted(self.changes, change(kind, event, detail))

    def for_meta(self) -> dict[str, Any]:
        """The run's statistics for the site's meta.json (storage.save_meta): without the changes, the admin page's."""
        stats = asdict(self)
        del stats["changes"]
        return stats

    def account(self, name: str) -> AccountStats:
        return self.by_account.setdefault(name, AccountStats())

    def count(self, account: str, field_name: str, amount: int = 1) -> None:
        """Add to a counter of the run and, when it has one, of the account too."""
        setattr(self, field_name, getattr(self, field_name) + amount)
        account_stats = self.account(account)
        if hasattr(account_stats, field_name):
            setattr(account_stats, field_name, getattr(account_stats, field_name) + amount)

    @property
    def failed_accounts(self) -> int:
        return sum(1 for stats in self.by_account.values() if stats.fetch_failed)


class AddPostError(Exception):
    """add_post couldn't do it: the message says why, in Spanish, for the admin tools' answer."""


def download_images(post: Post) -> list[bytes]:
    """The post's images (photo, carousel slides or a video's preview frame). Raises OSError."""
    return [download_image(url) for url in image_urls(post)]


def caption_hash(post: Post) -> str:
    """Short fingerprint of a post's caption, to notice when the academy edits it."""
    return hashlib.sha256((post.get("caption") or "").encode()).hexdigest()[:16]


def has_ended(event: EventDetails, today: date) -> bool:
    """Whether the event's last day (its end_date, a series' last session, else its date) is before today."""
    return bool(event.last_day) and (event.last_day or "") < today.isoformat()


def unpublishable(event: ExtractedEvent) -> list[str]:
    """Why an extracted event can't be published whatever else is stored (run normalize_event first), in Spanish,
    for the post's record: recurring, without a title or valid date, or placed in another city or country."""
    reasons = []
    if event.is_recurring:
        reasons.append("recurrente")
    elif not event.date or not event.title:
        reasons.append("sin fecha")
    if event.in_bogota == "no":
        reasons.append("fuera de Bogotá")
    return reasons


def story_doubts(event: ExtractedEvent, bar: bool) -> list[str]:
    """Why an event read from a story nobody chose isn't clear enough to publish (the owner, 22 Dec 2026: only clear
    events), in Spanish: nobody checks it, it has no caption, and no later run reads it again. It needs a sure date, a
    place (a bar's nights are at the bar) and no hint of another city (a New Year's party in Medellín, day 1 of the
    trial)."""
    reasons = []
    if event.confidence == "low":
        reasons.append(NOT_SURE)
    if not (bar or event.venue or event.address):
        reasons.append(NO_VENUE)
    if event.in_bogota == "unknown":
        reasons.append(CITY_UNKNOWN)
    return reasons


def _agreed(values: Sequence[str], share: float) -> str | None:
    """The value at least this share of them are, whatever its accents and punctuation ("Calle 22 #01-26", "Calle 22 #
    01 - 26"), as it's written most often; None when they differ."""
    spellings: dict[str, Counter[str]] = {}
    for value in values:
        spellings.setdefault("".join(filter(str.isalnum, fold(value))), Counter())[value] += 1
    most = max(spellings.values(), key=Counter.total, default=None)
    return most.most_common(1)[0][0] if most and most.total() >= share * len(values) else None


def usual_place(events: Sequence[StoredEvent], account: str) -> dict[str, str]:
    """Where nearly all of an account's stored events are (its venue, and the address and area most of them give), or
    nothing: a new account, or a bar with two places. Only what a model read counts, not a deduced place."""
    held = [
        event
        for event in events
        if event.account == account and event.venue and GUESSED_PLACE_DOUBT not in event.doubts
    ]
    venue = _agreed([event.venue for event in held if event.venue], config.USUAL_SHARE)
    if len(held) < config.USUAL_MIN_EVENTS or not venue:
        return {}
    there = [event for event in held if _agreed([event.venue or "", venue], 1)]
    place = {"venue": venue}
    for field_name in ("address", "area"):
        written = [value for event in there if (value := getattr(event, field_name))]
        if agreed := _agreed(written, config.USUAL_PLACE_DETAIL_SHARE):
            place[field_name] = agreed
    return place


def names_another_account(event: EventDetails, account: str) -> bool:
    """Whether the event's contact is another account ("En @chaney_plaza", in a story of @ladiezluxury_outlet, 23 Dec
    2026): it may be there."""
    handles = [handle.rstrip(".").lower() for handle in re.findall(r"@([\w.]+)", event.contact or "")]
    return bool(handles) and account.lower() not in handles


def no_quota_message() -> str:
    return f"No queda cuota de Gemini hoy: inténtalo después de las {clock(quota_reset(config.now_bogota()))}."


def image_index(event: ExtractedEvent, image_count: int) -> int:
    """The image Gemini says shows the event; the first image if it gave none or an invalid one."""
    if event.image_index is not None and 0 <= event.image_index < image_count:
        return event.image_index
    return 0


Flyer = tuple[str, int] | None  # a saved flyer's path and the slide (image index) it comes from


def save_flyers(post_id: str, events: list[ExtractedEvent], images: list[bytes]) -> list[Flyer]:
    """The flyer of each event: the image Gemini says shows it. Each image is saved once, so events
    announced together on one image (e.g. a monthly schedule) share that file."""
    if not images:
        return [None] * len(events)
    saved: dict[int, str] = {}
    flyers: list[Flyer] = []
    for event in events:
        slide = image_index(event, len(images))
        if slide not in saved:
            saved[slide] = storage.save_flyer(images[slide], f"{post_id}-{slide}")
        flyers.append((saved[slide], slide))
    return flyers


def clip_for(post: Post, image_index: int) -> str | None:
    """A preview clip when the flyer's slide is a video (clips.py), else None."""
    url = video_url(post, image_index)
    return clips.make_clip(url, f"{post['id']}-{image_index}") if url else None


def media_for(post: Post, flyer: Flyer) -> EventMedia:
    return EventMedia(
        post_id=post["id"],
        permalink=post["permalink"],
        media_type=post["media_type"],
        published=post["timestamp"],
        flyer=flyer[0] if flyer else None,
        caption=post.get("caption"),
        preview=clip_for(post, flyer[1]) if flyer else None,
        slides=slide_count(post),
    )


def flyer_slide(flyer: str) -> int:
    """ "flyers/<post id>-<slide>.webp" → the slide; 0 for flyers saved before slides were in their names."""
    stem = flyer.rsplit("/", 1)[-1].removesuffix(".webp")
    _, dash, slide = stem.rpartition("-")
    return int(slide) if dash and slide.isdigit() else 0
