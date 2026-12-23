"""Is a new event one already on the site, when a story is one of the two? (The owner, 22 Dec 2026: an event announced
in a story and then in a post must never show twice.)

The merging rules (merging.py) go first and stay strict: they need the same title or time. What they leave apart on one
day, for one account or venue, is settled here by the flyers (find_twins): the same picture on the same day is the same
event; otherwise Flash-Lite compares the two (EventExtractor.same_event). Both ways round: a story after a post, and a
post after a story.

When nothing settles it, only the post's event stays on the site (SweepBase._store_analysis): a story that may repeat
an event isn't published, and an event only stories announced gives way to the post's.
"""

import io
import logging
from dataclasses import dataclass, field

from PIL import Image

from .. import config, stories
from ..instagram import Post
from ..merging import find_existing, same_night_suspects, share_a_day
from ..models import ExtractedEvent, StoredEvent
from . import common
from .common import RETRYABLE_ERRORS, Extractor

log = logging.getLogger(__name__)


@dataclass
class Twins:
    """What was found out about a post's events, by their place in its reading."""

    same: dict[int, str] = field(default_factory=dict)  # the stored event each one is
    unsure: dict[int, str] = field(default_factory=dict)  # the stored event each one may be


def stored_flyer(event: StoredEvent) -> bytes | None:
    """The stored event's cover as a JPEG, or None without its file."""
    for item in event.media:
        path = config.DATA_DIR / item.flyer if item.flyer else None
        if path and path.exists():
            try:
                return as_jpeg(path.read_bytes())
            except OSError:  # PIL's UnidentifiedImageError too
                continue
    return None


def as_jpeg(image: bytes) -> bytes:
    """A picture as Gemini gets it: a JPEG of at most config.STORY_IMAGE_SIZE."""
    picture = Image.open(io.BytesIO(image)).convert("RGB")
    picture.thumbnail(config.STORY_IMAGE_SIZE)
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


def looks_the_same(first: bytes, second: bytes) -> bool:
    """Whether two flyers look the same. Only worth something between events of one day: a weekly flyer with another
    date on it looks the same too (config.SAME_FLYER_BITS)."""
    distance = stories.hash_distance(stories.image_hash(first), stories.image_hash(second))
    return distance <= config.SAME_FLYER_BITS


def on_the_site(events: list[StoredEvent], account: str, day: str, flyer: bytes) -> StoredEvent | None:
    """The account's stored event of that day with this flyer: the story only repeats it (bars post the same flyer every
    day until the night)."""
    for event in events:
        if event.account == account and event.date and event.date <= day <= (event.last_day or event.date):
            stored = stored_flyer(event)
            if stored and looks_the_same(stored, flyer):
                return event
    return None


def find_twins(
    events: list[StoredEvent],
    account: str,
    post: Post,
    found: list[ExtractedEvent],
    images: list[bytes],
    announced: set[str],
    extractor: Extractor,
) -> Twins:
    """Which stored event each of a post's (or story's) events is, or may be, beyond the merging rules. `announced`: the
    ids of the events this post announced before (a re-read)."""
    twins = Twins()
    for index, candidate in enumerate(found):
        if find_existing(events, account, candidate, post["id"], announced):
            continue  # the rules know it
        if again := _joined_before(events, post["id"], candidate):
            twins.same[index] = again.id
            continue
        suspects = same_night_suspects(events, account, candidate, post["id"], post["media_type"] == "STORY")
        if not suspects:
            continue
        flyer = images[common.image_index(candidate, len(images))] if images else None
        alone = sum(1 for other in found if share_a_day(other, candidate)) == 1
        for suspect in suspects:
            answer = _compare(account, candidate, flyer, suspect, extractor, by_flyer=alone and len(suspects) == 1)
            if answer == "yes":
                twins.same[index] = suspect.id
                twins.unsure.pop(index, None)
                break
            if answer == "unsure":
                twins.unsure.setdefault(index, suspect.id)
    return twins


def _joined_before(events: list[StoredEvent], post_id: str, candidate: ExtractedEvent) -> StoredEvent | None:
    """A post read again (Flash's upgrade, an edited caption) whose event joined a story's: that event, settled when the
    post was first read, if there's one such event that day."""
    joined = [
        event
        for event in events
        if any(item.post_id == post_id for item in event.media)
        and any(item.post_id != post_id for item in event.media)
        and any(item.media_type == "STORY" for item in event.media)
        and share_a_day(event, candidate)
    ]
    return joined[0] if len(joined) == 1 else None


def _compare(
    account: str,
    candidate: ExtractedEvent,
    flyer: bytes | None,
    suspect: StoredEvent,
    extractor: Extractor,
    by_flyer: bool,
) -> str:
    """ "yes", "no" or "unsure". `by_flyer`: the same picture settles it (one event each side that day: a weekend's
    agenda shows several)."""
    stored = stored_flyer(suspect)
    picture = as_jpeg(flyer) if flyer else None
    if by_flyer and stored and picture and looks_the_same(stored, picture):
        log.info("     the same flyer and day as %s: the same event", suspect.id)
        return "yes"
    try:
        answer = extractor.same_event((account, candidate, picture), (suspect.account, suspect, stored))
    except RETRYABLE_ERRORS as error:
        log.info("     couldn't tell whether it's %s: %s", suspect.id, error)
        return "unsure"
    log.info("     is it %s? %s (%s)", suspect.id, answer.same, answer.reason)
    return answer.same
