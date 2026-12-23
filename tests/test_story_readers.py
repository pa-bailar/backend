"""The readers of accounts' stories (story_readers.py) against answers with the shapes their services gave on 22 Dec
2026, without the network."""

import base64
import io
from datetime import UTC, datetime

import pytest
import requests
from PIL import Image

from pa_bailar import config, story_readers
from pa_bailar.story_readers import AccountStories, ApifyReader, RapidApiReader, ReaderError, ReaderSpentError

STORY = "4057428272806659305"  # @bulevarsalsarooftop's, posted 22 Dec 2026 at 01:32:43 UTC


class Answer:
    def __init__(self, body, status: int = 200, headers: dict[str, str] | None = None, content: bytes = b""):
        self.body, self.status_code, self.content = body, status, content
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def link(identifier: str) -> str:
    key = base64.b64encode(identifier.encode()).decode().replace("=", "%3D")
    return f"https://scontent.cdninstagram.com/v/x_n.jpg?stp=dst-jpg&ig_cache_key={key}.3-ccb7-5&ccb=7-5"


def left(remaining: int, reset: int = 86_400) -> dict[str, str]:
    return {"X-RateLimit-Requests-Remaining": str(remaining), "X-RateLimit-Requests-Reset": str(reset)}


def test_a_storys_id_and_when_it_was_posted_come_from_its_link():
    assert story_readers.id_in_link(link(STORY)) == STORY
    assert story_readers.posted_at(STORY).replace(microsecond=0) == datetime(2026, 12, 22, 1, 32, 43, tzinfo=UTC)
    for nothing in (None, "", "https://x/y.jpg", "https://x/y.jpg?ig_cache_key=%%%", link("not a number")):
        assert story_readers.id_in_link(nothing) is None


def test_rapidapi_reads_images_and_videos_and_says_what_is_left(monkeypatch):
    asked = {}

    def get(url, params, headers, timeout):
        asked.update(url=url, params=params, headers=headers)
        rows = [
            {"thumb": link(STORY), "media": "https://video.cdn/x.mp4", "isVideo": True},
            {"thumb": link("4057846350338782122"), "media": "https://image.cdn/big.jpg", "isVideo": False},
            {"thumb": "https://no-id/x.jpg", "media": "https://no-id/x.mp4", "isVideo": True},
        ]
        return Answer({"data": rows}, headers=left(864))

    monkeypatch.setattr(requests, "get", get)
    reader = RapidApiReader("secret-key")
    assert reader.left() is None  # it only says it when it answers
    found = reader.read(["bulevarsalsarooftop"])["bulevarsalsarooftop"]
    assert isinstance(found, AccountStories) and found.sure
    video, image = found.stories  # the one without an id can't be told from the next, so it's left out
    assert (video.id, video.video_url) == (STORY, "https://video.cdn/x.mp4") and video.image_url == link(STORY)
    assert image.video_url is None and image.image_url == "https://image.cdn/big.jpg"  # the image itself, not its thumb
    assert asked["params"] == {"url": "https://www.instagram.com/stories/bulevarsalsarooftop/"}
    assert "secret-key" not in asked["url"] and asked["headers"]["x-rapidapi-key"] == "secret-key"
    now_left = reader.left()
    assert now_left is not None and now_left.left == 864


def test_rapidapis_nothing_is_never_sure(monkeypatch):
    """The same "page is private" for an account without stories, a private one and one that doesn't exist."""
    body = {"message": "The instagram page is private", "error": "Bad Request", "statusCode": 400}
    monkeypatch.setattr(requests, "get", lambda *a, **k: Answer(body, 400, left(5)))
    found = RapidApiReader("k").read(["zafradance"])["zafradance"]
    assert isinstance(found, AccountStories) and found.stories == [] and not found.sure


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (Answer({"message": "You have exceeded the MONTHLY quota"}, 429), ReaderSpentError),
        (Answer({"message": "Invalid API key"}, 401), ReaderSpentError),
        (Answer({"message": "You are not subscribed to this API."}, 403), ReaderSpentError),
        (Answer({"message": "internal server error"}, 500), ReaderError),
        (Answer({"message": "Please enter a valid instagram url"}, 400), ReaderError),
        (Answer(ValueError("not JSON"), 200), ReaderError),
        (Answer({"unexpected": True}, 200), ReaderError),
        (Answer(["unexpected"], 200), ReaderError),
    ],
)
def test_rapidapis_failures(monkeypatch, answer, error):
    monkeypatch.setattr(requests, "get", lambda *a, **k: answer)
    assert type(RapidApiReader("k").read(["a"])["a"]) is error


def test_a_dropped_connection_is_that_accounts_failure_alone(monkeypatch):
    def get(url, params, **kwargs):
        if "roto" in params["url"]:
            raise requests.ConnectTimeout("slow")
        return Answer({"data": []}, headers=left(1))

    monkeypatch.setattr(requests, "get", get)
    found = RapidApiReader("k").read(["roto", "bien"])
    assert isinstance(found["roto"], ReaderError) and isinstance(found["bien"], AccountStories)


def test_crossed_answers_keep_the_lowest_of_the_month(monkeypatch):
    reader = RapidApiReader("k")
    for remaining in (900, 897, 899):
        monkeypatch.setattr(requests, "get", lambda *a, r=remaining, **k: Answer({"data": []}, headers=left(r)))
        reader.read(["a"])
    assert reader.left().left == 897
    monkeypatch.setattr(requests, "get", lambda *a, **k: Answer({"data": []}, headers=left(999, 31 * 86_400)))
    reader.read(["a"])
    assert reader.left().left == 999  # a new month


LIMITS = {
    "data": {
        "monthlyUsageCycle": {"startAt": "2026-12-22T00:00:00.000Z", "endAt": "2027-01-21T23:59:59.999Z"},
        "limits": {"maxMonthlyUsageUsd": 5},
        "current": {"monthlyUsageUsd": 1.43},
    }
}


def apify_row(account: str, *stories: dict) -> dict:
    return {"input": account, "username": account, "storiesStatus": "success", "activeStories": list(stories)}


def test_apify_tells_no_stories_from_not_read_and_counts_its_credit(monkeypatch):
    posted = {}

    def post(url, params, json, headers, timeout):
        posted.update(url=url, params=params, json=json, headers=headers)
        story = {"id": STORY, "mediaType": "video", "imageUrl": "https://i/x.jpg", "videoUrl": "https://v/x.mp4"}
        photo = {"id": "4057846350338782122", "mediaType": "image", "imageUrl": "https://i/y.jpg"}
        failed = {"input": "caida", "status": "failed", "storiesStatus": "failed"}
        return Answer([apify_row("bar", story, photo), apify_row("callada"), failed], 201)

    monkeypatch.setattr(requests, "get", lambda *a, **k: Answer(LIMITS))
    monkeypatch.setattr(requests, "post", post)
    reader = ApifyReader("secret-token")
    assert reader.left().left == pytest.approx(5 - 1.43 - config.APIFY_USD_KEPT)
    found = reader.read(["bar", "callada", "caida", "perdida"])
    assert [item.id for item in found["bar"].stories] == [STORY, "4057846350338782122"]
    assert found["bar"].stories[0].video_url == "https://v/x.mp4" and found["bar"].stories[1].video_url is None
    assert found["callada"].stories == [] and found["callada"].sure
    assert isinstance(found["caida"], ReaderError) and isinstance(found["perdida"], ReaderError)
    assert "secret-token" not in posted["url"] + str(posted["params"])
    assert float(posted["params"]["maxTotalChargeUsd"]) < 4 * 0.007 + 0.01  # a run can't cost more than its accounts
    assert reader.left().left == pytest.approx(5 - 1.43 - config.APIFY_USD_KEPT - 4 * 0.007)


def test_apify_goes_in_batches_and_stops_when_its_credit_ends(monkeypatch):
    calls = []

    def post(url, params, json, headers, timeout):
        calls.append(json["usernames"])
        if len(calls) == 2:
            return Answer({"error": {"type": "monthly-usage-limit"}}, 402)
        return Answer([apify_row(account) for account in json["usernames"]], 201)

    monkeypatch.setattr(requests, "post", post)
    accounts = [f"a{number}" for number in range(config.APIFY_ACCOUNTS_PER_RUN * 3)]
    found = ApifyReader("t").read(accounts)
    assert [len(batch) for batch in calls] == [config.APIFY_ACCOUNTS_PER_RUN] * 2  # the third batch isn't asked
    assert sum(isinstance(item, AccountStories) for item in found.values()) == config.APIFY_ACCOUNTS_PER_RUN
    assert set(found) == set(accounts)


def test_apify_isnt_used_blind(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Answer({"error": "x"}, 500))
    assert ApifyReader("t").left() is None


def test_only_the_readers_with_a_key_are_used(monkeypatch):
    assert story_readers.readers_from_env() == []
    monkeypatch.setenv("APIFY_TOKEN", "t")
    assert [reader.name for reader in story_readers.readers_from_env()] == ["apify"]
    monkeypatch.setenv("RAPIDAPI_KEY", "k")
    assert [reader.name for reader in story_readers.readers_from_env()] == ["rapidapi", "apify"]


def picture(color: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (90, 160), color).save(buffer, "JPEG")
    return buffer.getvalue()


def item(video: str | None = None, image: str | None = "https://i/x.jpg") -> story_readers.StoryItem:
    return story_readers.StoryItem(STORY, "bar", story_readers.posted_at(STORY), image, video)


def test_a_video_story_falls_back_to_its_cover(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Answer(None, content=picture("red")))
    monkeypatch.setattr(story_readers.clips, "ffmpeg", lambda: None)
    assert story_readers.story_image(item("https://v/x.mp4")) == picture("red")

    def broken(url, path):
        raise OSError("gone")

    monkeypatch.setattr(story_readers.clips, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(story_readers.clips, "download", broken)
    assert story_readers.story_image(item("https://v/x.mp4")) == picture("red")
    with pytest.raises(OSError):
        story_readers.story_image(item(image=None))
