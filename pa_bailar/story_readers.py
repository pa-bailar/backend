"""The accounts' current stories, from two services outside Meta (its API doesn't give other accounts' stories).

Free plans only, each used only with its key set (config, "Accounts' stories"):
  - RapidApiReader: one request an account, 1,000 a month. Its answer says what's left. It gives the media's links
    and nothing else: the story's id is in the image link (`ig_cache_key`), and the id holds the time it was posted.
    It answers the same "page is private" for an account without stories, a private one and one that doesn't exist, so
    "nothing" can't be told from "couldn't": StoriesSource asks the other reader when that looks wrong.
  - ApifyReader: up to 20 accounts a run, about 710 a month within its $5. It tells an account without stories from one
    it couldn't read, and reads personal accounts too.

Neither gets a login, a token or anything else of ours, and their keys go in a header, never in an address.
"""

import base64
import binascii
import logging
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

import requests

from . import clips, config
from .models import ReaderLeft

log = logging.getLogger(__name__)

INSTAGRAM_EPOCH_MS = 1_314_220_021_721  # an Instagram id's first 41 bits count milliseconds from here
_NO_STORIES = "page is private"  # RapidAPI's answer for an account with nothing to show


class ReaderError(Exception):
    """The reader couldn't read this account (or this run's accounts): another one may."""


class ReaderSpentError(ReaderError):
    """The reader's free plan has nothing left this month (or its key is refused): no more requests to it."""


@dataclass(frozen=True)
class StoryItem:
    """One current story: its image, or its video and the video's cover."""

    id: str  # Instagram's, all digits
    account: str
    posted: datetime
    image_url: str | None
    video_url: str | None = None


@dataclass(frozen=True)
class AccountStories:
    account: str
    stories: list[StoryItem]
    # False: the reader can't tell an account without stories from one it couldn't read (RapidAPI's "nothing").
    sure: bool = True


# What reading an answer of another shape raises: a service outside Meta can change its own any day, and one account's
# odd answer took the whole night down (the audit of 23 Dec 2026).
_ODD_ANSWER = (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError)


def _odd_answer(error: Exception) -> ReaderError:
    return ReaderError(f"an answer of another shape ({type(error).__name__})")


class Reader(Protocol):
    name: str
    cost: float  # an account's, in the reader's own unit (requests, dollars)

    def left(self) -> ReaderLeft | None: ...
    def read(self, accounts: Sequence[str]) -> dict[str, AccountStories | ReaderError]: ...


def posted_at(story_id: str) -> datetime:
    """When a story was posted, from its id."""
    return datetime.fromtimestamp(((int(story_id) >> 23) + INSTAGRAM_EPOCH_MS) / 1000, UTC)


def id_in_link(url: str | None) -> str | None:
    """The story's id in one of Instagram's image links: `ig_cache_key` is the id in base64, then ".3-ccb7-5"."""
    key = parse_qs(urlparse(url or "").query).get("ig_cache_key", [""])[0].split(".")[0]
    try:
        found = base64.b64decode(key + "=" * (-len(key) % 4)).decode("ascii").strip()
    except (binascii.Error, ValueError):
        return None
    return found if found.isdigit() else None


# ---------- RapidAPI ----------


class RapidApiReader:
    name = "rapidapi"
    cost = 1.0

    def __init__(self, key: str):
        self._headers = {"x-rapidapi-host": config.RAPIDAPI_STORIES_HOST, "x-rapidapi-key": key}
        self._left: ReaderLeft | None = None

    def left(self) -> ReaderLeft | None:
        """What its latest answer said; None before the first one (asking would spend a request)."""
        return self._left

    def read(self, accounts: Sequence[str]) -> dict[str, AccountStories | ReaderError]:
        """One account at a time: the caller asks for several at once (config.RAPIDAPI_AT_ONCE)."""
        found: dict[str, AccountStories | ReaderError] = {}
        for account in accounts:
            try:
                found[account] = self._read(account)
            except ReaderError as error:
                found[account] = error
            except _ODD_ANSWER as error:
                found[account] = _odd_answer(error)
        return found

    def _read(self, account: str) -> AccountStories:
        answer = self._ask(account)
        for wait in config.RAPIDAPI_RETRY_SECONDS:
            if answer.status_code != 429 or self._month_is_over(answer):
                break
            log.info("   @%s: %s refuses for now (429), again in %d s", account, self.name, wait)
            time.sleep(wait)
            answer = self._ask(account)
        try:
            body = answer.json()
        except ValueError as error:
            raise ReaderError(type(error).__name__) from error
        message = self._message(body)
        if answer.status_code in (401, 403) or (answer.status_code == 429 and self._month_is_over(answer)):
            raise ReaderSpentError(f"{answer.status_code} {message}"[:120])
        if answer.status_code == 400 and _NO_STORIES in message:
            return AccountStories(account, [], sure=False)
        if answer.status_code != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise ReaderError(f"{answer.status_code} {message}"[:120])
        rows = [row for row in body["data"] if isinstance(row, dict)]
        return AccountStories(account, [item for row in rows if (item := self._item(account, row))])

    def _ask(self, account: str) -> requests.Response:
        try:
            answer = requests.get(
                f"https://{config.RAPIDAPI_STORIES_HOST}/scraper",
                params={"url": f"https://www.instagram.com/stories/{account}/"},
                headers=self._headers,
                timeout=config.RAPIDAPI_TIMEOUT_SECONDS,
            )
        except requests.RequestException as error:
            raise ReaderError(type(error).__name__) from error
        self._note_left(answer)
        return answer

    @staticmethod
    def _message(body: Any) -> str:
        return str(body.get("message") or body.get("error") or "") if isinstance(body, dict) else ""

    @classmethod
    def _month_is_over(cls, answer: requests.Response) -> bool:
        """Whether a 429 is the month's end, and not too many requests at once: only when it says so, by its count or
        naming the quota. One that said neither was taken as the end on 24 Dec 2026, with 848 left: 102 of the
        night's 133 accounts went unread."""
        remaining = answer.headers.get("x-ratelimit-requests-remaining", "")
        if remaining.isdigit():
            return int(remaining) == 0
        try:
            return "quota" in cls._message(answer.json()).lower()
        except ValueError:
            return False

    def _item(self, account: str, row: dict[str, Any]) -> StoryItem | None:
        image, media = row.get("thumb"), row.get("media")
        identifier = id_in_link(image) or id_in_link(media)
        if identifier is None:  # without it a story can't be told from the next one, nor dated
            log.warning("   @%s: a story without its id in the link, left out", account)
            return None
        video = media if row.get("isVideo") else None
        return StoryItem(identifier, account, posted_at(identifier), image if video else media or image, video)

    def _note_left(self, answer: requests.Response) -> None:
        remaining = answer.headers.get("x-ratelimit-requests-remaining", "")
        seconds = answer.headers.get("x-ratelimit-requests-reset", "")
        if remaining.isdigit() and seconds.isdigit():
            resets = config.now_bogota() + timedelta(seconds=int(seconds))
            left = ReaderLeft(left=int(remaining), resets_at=resets.isoformat(timespec="seconds"))
            # Answers cross (several requests at once): the lowest of a month is the latest.
            if self._left is None or left.left < self._left.left or left.resets_at[:10] > self._left.resets_at[:10]:
                self._left = left


# ---------- Apify ----------

_APIFY = "https://api.apify.com/v2"


class ApifyReader:
    name = "apify"
    cost = config.APIFY_USD_PER_ACCOUNT

    def __init__(self, token: str):
        self._headers = {"Authorization": f"Bearer {token}"}
        self._left: ReaderLeft | None = None

    def left(self) -> ReaderLeft | None:
        """What's left of the month's credit, asked once (free) and counted down from there: Apify's own count of what
        a run cost comes a little later."""
        if self._left is None:
            try:
                answer = requests.get(
                    f"{_APIFY}/users/me/limits", headers=self._headers, timeout=config.HTTP_TIMEOUT_SECONDS
                )
                answer.raise_for_status()
                account = answer.json()["data"]
                limit = min(float(account["limits"]["maxMonthlyUsageUsd"]), config.APIFY_MONTHLY_USD)
                left = limit - float(account["current"]["monthlyUsageUsd"]) - config.APIFY_USD_KEPT
                self._left = ReaderLeft(left=round(left, 4), resets_at=account["monthlyUsageCycle"]["endAt"])
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                log.warning("   Apify didn't say what's left of its credit (%s): not used", type(error).__name__)
                return None
        return self._left

    def read(self, accounts: Sequence[str]) -> dict[str, AccountStories | ReaderError]:
        found: dict[str, AccountStories | ReaderError] = {}
        for start in range(0, len(accounts), config.APIFY_ACCOUNTS_PER_RUN):
            batch = accounts[start : start + config.APIFY_ACCOUNTS_PER_RUN]
            try:
                found |= self._run(batch)
            except _ODD_ANSWER as error:
                found |= dict.fromkeys(batch, _odd_answer(error))
            except ReaderError as error:
                found |= dict.fromkeys(batch, error)
                if isinstance(error, ReaderSpentError):
                    found |= dict.fromkeys(accounts[start:], error)
                    break
        return found

    def _run(self, accounts: Sequence[str]) -> dict[str, AccountStories | ReaderError]:
        cost = round(len(accounts) * self.cost, 4)
        try:
            answer = requests.post(
                f"{_APIFY}/acts/{config.APIFY_STORIES_ACTOR}/run-sync-get-dataset-items",
                # The run can never cost more than its accounts do.
                params={"maxTotalChargeUsd": f"{cost + 0.005:.3f}", "timeout": str(config.APIFY_TIMEOUT_SECONDS)},
                json={
                    "usernames": list(accounts),
                    "includeStories": True,
                    "includeHighlights": False,
                    "includeFullStoryData": False,
                },
                headers=self._headers,
                timeout=config.APIFY_TIMEOUT_SECONDS + 15,
            )
            rows = answer.json()
        except (requests.RequestException, ValueError) as error:
            raise ReaderError(type(error).__name__) from error
        finally:
            if self._left is not None:  # counted even when the answer was lost: it may have run
                self._left = self._left.model_copy(update={"left": round(self._left.left - cost, 4)})
        if answer.status_code in (401, 402, 403, 429):
            raise ReaderSpentError(f"{answer.status_code} {str(rows)[:100]}")
        if answer.status_code >= 400 or not isinstance(rows, list):
            raise ReaderError(f"{answer.status_code} {str(rows)[:100]}")
        by_account = {
            str(row.get("input") or row.get("username")).lower(): row for row in rows if isinstance(row, dict)
        }
        found: dict[str, AccountStories | ReaderError] = {}
        for account in accounts:
            try:
                found[account] = self._account(account, by_account.get(account.lower()))
            except _ODD_ANSWER as error:
                found[account] = _odd_answer(error)
        return found

    @staticmethod
    def _account(account: str, row: dict[str, Any] | None) -> AccountStories | ReaderError:
        if row is None or row.get("storiesStatus") != "success":
            why = "no answer for it" if row is None else row.get("storiesStatus") or row.get("status") or "?"
            return ReaderError(str(why)[:80])
        items = [
            StoryItem(
                str(story["id"]),
                account,
                posted_at(str(story["id"])),
                story.get("imageUrl"),
                story.get("videoUrl") if story.get("mediaType") == "video" else None,
            )
            for story in row.get("activeStories") or []
            if str(story.get("id") or "").isdigit()
        ]
        return AccountStories(account, items)


def readers_from_env() -> list[Reader]:
    """The readers whose keys are set, in the order they're used."""
    readers: list[Reader] = []
    if key := config.optional_env("RAPIDAPI_KEY"):
        readers.append(RapidApiReader(key))
    if token := config.optional_env("APIFY_TOKEN"):
        readers.append(ApifyReader(token))
    return readers


# ---------- a story's picture ----------


_FRAME_AT = ("1", "0")  # seconds: a very short video has nothing at 1 s


# What another try, or another server, may fix; not a link that expired (403) or a file that's gone (404).
_NO_ANSWER = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)


class Retries:
    """The seconds a night has left for trying downloads again (config.STORY_DOWNLOAD_RETRY_BUDGET_SECONDS), shared by
    the ones going on at once."""

    def __init__(self, seconds: float = config.STORY_DOWNLOAD_RETRY_BUDGET_SECONDS):
        self._left = seconds
        self._lock = threading.Lock()

    def allowed(self) -> bool:
        return self._left > 0

    def spend(self, seconds: float) -> None:
        with self._lock:
            self._left -= seconds


def _general_server(url: str) -> str:
    """The same file at Instagram's general server. Only the address changes: the link's signature covers the rest."""
    parts = urlparse(url)
    if not (parts.hostname or "").endswith((".fbcdn.net", ".cdninstagram.com")):
        return url
    return parts._replace(netloc=config.INSTAGRAM_FILES_HOST).geturl()


def _fetched[T](url: str, get: Callable[[str], T], retries: Retries) -> T:
    """What `get` downloads from `url`, tried again at Instagram's general server when nobody answers there. It costs
    time only (config, STORY_DOWNLOAD_*). Raises the last try's OSError."""
    try:
        return get(url)
    except OSError as error:
        failure = error
    for wait in config.STORY_DOWNLOAD_WAITS:
        if not (_worth_another_try(failure) and retries.allowed()):
            break
        log.info("   %s: %s, trying Instagram's general server", urlparse(url).hostname, type(failure).__name__)
        started = time.monotonic()
        try:
            time.sleep(wait)
            return get(_general_server(url))
        except OSError as error:
            failure = error
        finally:
            retries.spend(time.monotonic() - started)
    raise failure


def _worth_another_try(error: OSError) -> bool:
    if isinstance(error, requests.HTTPError):
        return error.response is not None and error.response.status_code >= 500
    return isinstance(error, _NO_ANSWER)


def _download(url: str, path: Path) -> None:
    clips.download(url, path, config.STORY_DOWNLOAD_TIMEOUT_SECONDS, whole=config.STORY_DOWNLOAD_WHOLE_SECONDS)


def story_image(item: StoryItem, retries: Retries) -> bytes:
    """The story as one image: its picture, or a frame of its video from a second in (most of a bar's stories are its
    flyer with music, a video whose cover is smaller), the cover when there's no ffmpeg or no video file. Raises
    OSError (requests' errors are)."""
    if item.video_url and (frame := _video_frame(item.video_url, retries)):
        return frame
    if not item.image_url:
        raise OSError("a story without an image")

    def picture(url: str) -> bytes:
        with tempfile.TemporaryDirectory() as folder:
            _download(url, file := Path(folder) / "story.jpg")
            return file.read_bytes()

    return _fetched(item.image_url, picture, retries)


def _video_frame(url: str, retries: Retries) -> bytes | None:
    program = clips.ffmpeg()
    if program is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as folder:
            video, frame = Path(folder) / "story.mp4", Path(folder) / "frame.jpg"
            _fetched(url, lambda link: _download(link, video), retries)
            for second in _FRAME_AT:
                command = [program, "-y", "-loglevel", "error", "-ss", second, "-i", str(video)]
                command += ["-frames:v", "1", "-q:v", "2", str(frame)]
                subprocess.run(command, check=False, capture_output=True, timeout=60)
                if frame.exists() and frame.stat().st_size:
                    return frame.read_bytes()
    except (OSError, subprocess.SubprocessError) as error:
        log.info("   no frame of the video (%s): its cover instead", type(error).__name__)
    return None
