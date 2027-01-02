"""The readers of accounts' stories (story_readers.py) against answers with the shapes their services gave on 22 Dec
2026, without the network."""

import base64
import contextlib
import io
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from pa_bailar import clips, config, story_readers
from pa_bailar.story_readers import (
    AccountStories,
    ApifyReader,
    RapidApiReader,
    ReaderError,
    ReaderSpentError,
    Retries,
)

STORY = "4057428272806659305"  # @bulevarsalsarooftop's, posted 22 Dec 2026 at 01:32:43 UTC


class Answer:
    def __init__(self, body, status: int = 200, headers: dict[str, str] | None = None, content: bytes = b""):
        self.body, self.status_code, self.content = body, status, content
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        pieces = io.BytesIO(content)
        self.raw = SimpleNamespace(read1=lambda size, decode_content: pieces.read1(size), length_remaining=0)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)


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


@pytest.mark.parametrize(
    "busy",
    [
        Answer({"message": "Too many requests"}, 429, left(900)),
        Answer({"message": "Too many requests"}, 429),  # 24 Dec 2026: without the count of what's left
        Answer(ValueError("not JSON"), 429),
    ],
)
def test_too_many_at_once_isnt_the_end_of_the_month(monkeypatch, caplog, busy):
    """A 429 that doesn't say the month is over is asked again; still refused, it's that account's failure, not the
    reader's end: taken as the end, the whole night went to the backup, which has room for about 30 accounts."""
    waited: list[float] = []
    monkeypatch.setattr(story_readers.time, "sleep", waited.append)
    waits = list(config.RAPIDAPI_RETRY_SECONDS)
    answers = [busy, Answer({"data": []}, headers=left(899)), *[busy] * (len(waits) + 1)]
    monkeypatch.setattr(requests, "get", lambda *a, **k: answers.pop(0))
    caplog.set_level("INFO")
    found = RapidApiReader("k").read(["a", "b"])
    assert isinstance(found["a"], AccountStories) and type(found["b"]) is ReaderError
    assert waited == [waits[0], *waits] and not answers
    assert caplog.text.count("refuses for now (429)") == len(waited)  # each in the log, to know if it happens


@pytest.mark.parametrize(
    "over",
    [
        Answer({"message": "Too many requests"}, 429, left(0)),
        Answer({"message": "You have exceeded the MONTHLY quota for Requests on your current plan"}, 429),
    ],
)
def test_the_end_of_the_month_isnt_waited_for(monkeypatch, over):
    waited: list[float] = []
    monkeypatch.setattr(story_readers.time, "sleep", waited.append)
    monkeypatch.setattr(requests, "get", lambda *a, **k: over)
    assert type(RapidApiReader("k").read(["a"])["a"]) is ReaderSpentError and waited == []


@pytest.mark.parametrize(
    "row", [{"thumb": {"url": "x"}}, {"thumb": 7}, {"thumb": link("9" * 40)}, {"thumb": link(STORY), "media": 5}]
)
def test_rapidapis_answer_in_another_shape_is_that_accounts_failure_alone(monkeypatch, row):
    """It's outside Meta and can change any day: one odd answer took the whole night down."""

    def get(url, params, **kwargs):
        return Answer({"data": [row] if "raro" in params["url"] else [{"thumb": link(STORY)}]})

    monkeypatch.setattr(requests, "get", get)
    found = RapidApiReader("k").read(["raro", "bien"])
    assert len(found["bien"].stories) == 1
    assert type(found["raro"]) is ReaderError or row.get("media") == 5


@pytest.mark.parametrize("active", [["x"], "abc", 5, [{"id": "9" * 40}]])
def test_apifys_answer_in_another_shape_is_that_accounts_failure_alone(monkeypatch, active):
    rows = [
        {"input": "raro", "storiesStatus": "success", "activeStories": active},
        {"input": "bien", "storiesStatus": "success", "activeStories": [{"id": STORY, "imageUrl": "https://x"}]},
    ]
    monkeypatch.setattr(requests, "post", lambda *a, **k: Answer(rows))
    found = ApifyReader("k").read(["raro", "bien"])
    assert len(found["bien"].stories) == 1 and type(found["raro"]) is ReaderError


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
    assert story_readers.story_image(item("https://v/x.mp4"), Retries()) == picture("red")

    save = story_readers.clips.download

    def broken(url, path, timeout, whole):
        if path.suffix != ".mp4":
            return save(url, path, timeout, whole)
        raise OSError("gone")

    monkeypatch.setattr(story_readers.clips, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(story_readers.clips, "download", broken)
    assert story_readers.story_image(item("https://v/x.mp4"), Retries()) == picture("red")
    with pytest.raises(OSError):
        story_readers.story_image(item(image=None), Retries())


LOCAL = "https://instagram.fnap5-1.fna.fbcdn.net/v/t51/x.jpg?_nc_ht=instagram.fnap5-1.fna.fbcdn.net&oh=00_Af&oe=6A"
GENERAL = LOCAL.replace("instagram.fnap5-1.fna.fbcdn.net", config.INSTAGRAM_FILES_HOST, 1)  # the address only


def served(monkeypatch, *answers):
    """Each download's answer in turn, the last one from there on; the addresses asked and the waits."""
    asked, waits = [], []

    def get(url, **_):
        found = answers[min(len(asked), len(answers) - 1)]
        asked.append(url)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(story_readers.time, "sleep", waits.append)
    return asked, waits


@pytest.mark.parametrize(
    "failure", [requests.ConnectionError("refused"), requests.ReadTimeout("slow"), Answer(None, 503)]
)
def test_a_server_that_doesnt_answer_is_swapped_for_instagrams_general_one(monkeypatch, failure):
    """25 Dec 2026: a server inside an internet provider refused the same picture for 2.5 minutes."""
    asked, waits = served(monkeypatch, failure, Answer(None, content=picture("red")))
    assert story_readers.story_image(item(image=LOCAL), Retries()) == picture("red")
    assert asked == [LOCAL, GENERAL] and waits == [0]


def test_a_download_is_tried_a_few_times_and_no_more(monkeypatch):
    asked, waits = served(monkeypatch, requests.ConnectionError("refused"))
    with pytest.raises(OSError):
        story_readers.story_image(item(image=LOCAL), Retries())
    assert asked == [LOCAL, GENERAL, GENERAL] and waits == list(config.STORY_DOWNLOAD_WAITS)


@pytest.mark.parametrize("status", [403, 404, 410, 429])
def test_a_file_that_wont_come_back_isnt_asked_again(monkeypatch, status):
    asked, _ = served(monkeypatch, Answer(None, status))
    with pytest.raises(OSError):
        story_readers.story_image(item(image=LOCAL), Retries())
    assert asked == [LOCAL]


def test_the_nights_time_for_new_tries_runs_out(monkeypatch):
    """With Instagram's servers down, every story would take its waits: the night is for 135 accounts."""
    asked, _ = served(monkeypatch, requests.ConnectionError("refused"))
    clock = iter(range(0, 100_000, 25))  # each try takes 25 s
    fake = SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda seconds: None)
    monkeypatch.setattr(story_readers, "time", fake)
    retries = Retries()
    for _ in range(20):
        with pytest.raises(OSError):
            story_readers.story_image(item(image=LOCAL), retries)
    again = asked.count(GENERAL)
    assert again == -(-config.STORY_DOWNLOAD_RETRY_BUDGET_SECONDS // 25) and asked.count(LOCAL) == 20


def test_a_link_from_elsewhere_keeps_its_address(monkeypatch):
    asked, _ = served(monkeypatch, requests.ConnectionError("refused"))
    with pytest.raises(OSError):
        story_readers.story_image(item(image="https://fbcdn.net.example/x.jpg"), Retries())
    assert set(asked) == {"https://fbcdn.net.example/x.jpg"}


def test_a_videos_file_is_swapped_too(monkeypatch):
    asked, save = [], story_readers.clips.download

    def download(url, path, timeout, whole):
        if path.suffix != ".mp4":
            return save(url, path, timeout, whole)
        asked.append(url)
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(story_readers.clips, "ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(story_readers.clips, "download", download)
    served(monkeypatch, Answer(None, content=picture("red")))
    assert story_readers.story_image(item(LOCAL), Retries()) == picture("red")  # its cover, in the end
    assert asked == [LOCAL, GENERAL, GENERAL]


class Odd(BaseHTTPRequestHandler):
    """A server that sends a picture badly: a byte now and then, a part of it and then nothing, or only a part."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "1000")
        self.end_headers()
        with contextlib.suppress(OSError):
            if self.path == "/whole":
                self.wfile.write(b"x" * 1000)
            elif self.path == "/drips":
                for _ in range(100):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.05)
            else:
                self.wfile.write(b"x" * 10)
                self.wfile.flush()
                if self.path == "/stalls":
                    time.sleep(2)

    def log_message(self, *_):
        return None


@pytest.fixture
def odd_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Odd)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("path", "error"),
    [("/drips", requests.ReadTimeout), ("/stalls", requests.ReadTimeout), ("/cut", requests.ConnectionError)],
)
def test_a_server_that_sends_a_file_badly_doesnt_hold_the_night(monkeypatch, tmp_path, odd_server, path, error):
    """requests' timeout is between two bytes: one that drips never met it, and a file held the night as long as it
    liked (1 Jan 2027). A file cut short isn't taken as whole."""
    started = time.monotonic()
    with pytest.raises(error):
        clips.download(odd_server + path, tmp_path / "x", timeout=(1, 1), whole=0.5)
    assert time.monotonic() - started < 2
    clips.download(odd_server + "/whole", tmp_path / "x", timeout=(1, 1), whole=0.5)
    assert (tmp_path / "x").read_bytes() == b"x" * 1000


def test_a_storys_files_have_a_limit_for_the_whole_of_each(monkeypatch):
    given = []
    monkeypatch.setattr(story_readers.clips, "ffmpeg", lambda: "ffmpeg")

    def download(url, path, timeout, whole):
        given.append(whole)
        raise requests.HTTPError(response=Answer(None, 404))

    monkeypatch.setattr(story_readers.clips, "download", download)
    with pytest.raises(OSError):
        story_readers.story_image(item(LOCAL), Retries())
    assert given == [config.STORY_DOWNLOAD_WHOLE_SECONDS] * 2  # the video, then its cover
