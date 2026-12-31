"""ModelPool: per-model daily budgets, quota errors and fallbacks, without calling Gemini."""

import gzip
import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from google.genai import errors

from pa_bailar import config, gemini
from pa_bailar.extraction import EventExtractor
from pa_bailar.models import GeminiUsage, Triage


class FakeModels:
    """Stands in for client.models: answers or raises per model, records the calls."""

    def __init__(self, behaviour: dict[str, list]):
        self.behaviour = behaviour
        self.calls: list[str] = []

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        outcome = self.behaviour[model].pop(0)
        if isinstance(outcome, Exception):
            raise outcome

        class Response:
            parsed = outcome

        return Response()


def client_error(code: int, message: str) -> errors.ClientError:
    return errors.ClientError(code, {"error": {"code": code, "message": message, "status": "X"}})


class FakeClient:
    def __init__(self):
        self.models = FakeModels({})


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GEMINI_USAGE_FILE", tmp_path / "usage.json")
    monkeypatch.setattr(config, "PACING_MARGIN_SECONDS", 0)
    monkeypatch.setattr(gemini.time, "sleep", lambda seconds: None)
    return gemini.ModelPool("unused-key", client=FakeClient())


def with_models(pool, behaviour):
    pool._client.models.behaviour = behaviour
    return pool._client.models


ANSWER = Triage(is_event_post=True, reason="ok")


def test_first_model_with_an_answer_wins(pool):
    fake = with_models(pool, {"gemini-3.8-flash": [ANSWER]})
    answer, model = pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    assert (answer, model) == (ANSWER, "gemini-3.8-flash") and fake.calls == ["gemini-3.8-flash"]


def test_daily_quota_error_moves_to_the_next_model_and_marks_the_first_spent(pool):
    daily = client_error(429, "Quota exceeded for metric generate_content_free_tier_requests, limit per day")
    fake = with_models(pool, {"gemini-3.8-flash": [daily], "gemini-3.6-flash": [ANSWER]})
    _, model = pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    assert model == "gemini-3.6-flash"
    assert not pool.has_budget("gemini-3.8-flash")
    assert fake.calls == ["gemini-3.8-flash", "gemini-3.6-flash"]


def test_per_minute_limit_waits_and_retries_the_same_model(pool):
    per_minute = client_error(429, "Quota exceeded for requests per minute")
    fake = with_models(pool, {"gemini-3.8-flash": [per_minute, ANSWER]})
    _, model = pool.generate(["gemini-3.8-flash"], [], Triage)
    assert model == "gemini-3.8-flash" and fake.calls == ["gemini-3.8-flash", "gemini-3.8-flash"]


def test_a_repeated_per_minute_limit_is_retried_next_run_without_using_up_the_day(pool):
    """Two per-minute 429s in a row are a busy model, not a spent one: the day's budget stays (review finding)."""
    per_minute = client_error(429, "Quota exceeded for metric GenerateRequestsPerMinutePerProjectPerModel-FreeTier")
    with_models(pool, {"gemini-3.8-flash": [per_minute, per_minute]})
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(["gemini-3.8-flash"], [], Triage)
    assert not isinstance(raised.value, gemini.QuotaExhaustedError)  # an error, retried next run
    assert pool.has_budget("gemini-3.8-flash") and pool.used("gemini-3.8-flash") == 2


def test_a_per_day_quota_id_marks_the_model_spent_at_once(pool):
    daily = client_error(429, "Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    fake = with_models(pool, {"gemini-3.8-flash": [daily], "gemini-3.6-flash": [ANSWER]})
    assert pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)[1] == "gemini-3.6-flash"
    assert not pool.has_budget("gemini-3.8-flash") and fake.calls == ["gemini-3.8-flash", "gemini-3.6-flash"]


def test_models_without_budget_are_skipped_without_a_request(pool):
    pool._used["gemini-3.8-flash"] = config.MODEL_LIMITS["gemini-3.8-flash"].requests_per_day
    fake = with_models(pool, {"gemini-3.6-flash": [ANSWER]})
    pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    assert fake.calls == ["gemini-3.6-flash"]


def test_no_quota_left_is_its_own_error_not_a_failure(pool):
    pool._used["gemini-3.8-flash"] = config.MODEL_LIMITS["gemini-3.8-flash"].requests_per_day
    with pytest.raises(gemini.QuotaExhaustedError):
        pool.generate(["gemini-3.8-flash"], [], Triage)


@pytest.mark.parametrize("code", [403, 404])
def test_a_model_this_key_cant_use_is_skipped_and_reported(pool, code):
    fake = with_models(pool, {"gemini-3.8-flash": [client_error(code, "not available")], "gemini-3.6-flash": [ANSWER]})
    assert pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)[1] == "gemini-3.6-flash"
    assert pool.unavailable == {"gemini-3.8-flash"} and not pool.has_budget("gemini-3.8-flash")
    assert fake.calls == ["gemini-3.8-flash", "gemini-3.6-flash"]


def test_a_model_this_key_cant_use_is_reported_by_every_run_of_the_day(pool):
    """The day's later runs skip it as spent without asking: they report it too, or health's count of runs in a row
    starts over with each and never warns (the bug-squash pass, 6 Oct 2026)."""
    with_models(pool, {"gemini-3.8-flash": [client_error(404, "not found")], "gemini-3.6-flash": [ANSWER]})
    pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    evening = gemini.ModelPool("unused-key", client=FakeClient())  # the same quota day: the saved usage
    fake = with_models(evening, {"gemini-3.6-flash": [ANSWER]})
    evening.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    assert fake.calls == ["gemini-3.6-flash"]  # not asked again today
    assert evening.unavailable == {"gemini-3.8-flash"}


def test_a_model_unavailable_yesterday_is_asked_again(pool, monkeypatch):
    with_models(pool, {"gemini-3.8-flash": [client_error(404, "not found")], "gemini-3.6-flash": [ANSWER]})
    pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    monkeypatch.setattr(gemini, "quota_day", lambda: "2099-01-01")
    tomorrow = gemini.ModelPool("unused-key", client=FakeClient())
    fake = with_models(tomorrow, {"gemini-3.8-flash": [ANSWER]})
    tomorrow.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    assert fake.calls == ["gemini-3.8-flash"] and tomorrow.unavailable == set()


def test_models_that_keep_failing_raise_a_plain_extraction_error(pool):
    bad = "not json"
    with_models(pool, {"gemini-3.8-flash": [bad, bad, bad]})
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(["gemini-3.8-flash"], [], Triage)
    assert not isinstance(raised.value, gemini.QuotaExhaustedError)


def test_usage_is_saved_and_counted_per_day(pool):
    with_models(pool, {"gemini-3.5-flash-lite": [ANSWER]})
    pool.generate(["gemini-3.5-flash-lite"], [], Triage)
    saved = gemini.storage.load_gemini_usage()
    assert saved == GeminiUsage(day=gemini.quota_day(), requests={"gemini-3.5-flash-lite": 1})


def test_a_request_gemini_refuses_is_permanent_not_retried(pool):
    fake = with_models(pool, {"gemini-3.8-flash": [client_error(400, "Unable to process input image")]})
    with pytest.raises(gemini.RejectedRequestError):
        pool.generate(("gemini-3.8-flash", "gemini-3.6-flash"), [], Triage)
    assert fake.calls == ["gemini-3.8-flash"]  # no retry, no fallback: the request itself is the problem


def test_server_errors_are_retried(pool):
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}})
    fake = with_models(pool, {"gemini-3.8-flash": [busy, ANSWER]})
    assert pool.generate(("gemini-3.8-flash",), [], Triage) == (ANSWER, "gemini-3.8-flash")
    assert fake.calls == ["gemini-3.8-flash", "gemini-3.8-flash"]


@pytest.mark.parametrize("network_error", [httpx2.ReadTimeout("timed out"), httpx2.ConnectError("connection reset")])
def test_network_timeouts_and_dropped_connections_are_retried_like_busy_servers(pool, network_error):
    fake = with_models(pool, {"gemini-3.8-flash": [network_error, ANSWER]})
    assert pool.generate(("gemini-3.8-flash",), [], Triage) == (ANSWER, "gemini-3.8-flash")
    assert fake.calls == ["gemini-3.8-flash", "gemini-3.8-flash"]


def test_a_model_that_keeps_timing_out_is_a_failure_not_a_quota_wait(pool):
    timeouts = [httpx2.ReadTimeout("timed out") for _ in range(gemini.ATTEMPTS_PER_MODEL)]
    with_models(pool, {"gemini-3.8-flash": timeouts})
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(("gemini-3.8-flash",), [], Triage)
    assert not isinstance(raised.value, gemini.QuotaExhaustedError)


class Blocked:
    """An answer Gemini blocked (e.g. its safety filter): no parsed JSON, and a finish reason saying why."""

    parsed = None
    prompt_feedback = None

    def __init__(self, reason: str):
        class Reason:
            name = reason

        class Candidate:
            finish_reason = Reason()

        self.candidates = [Candidate()]


def test_a_blocked_answer_is_rejected_at_once_without_retries(pool, monkeypatch):
    fake = with_models(pool, {"gemini-3.8-flash": [Blocked("SAFETY")], "gemini-3.6-flash": [ANSWER]})
    monkeypatch.setattr(fake, "generate_content", blocked_or(fake.generate_content))
    with pytest.raises(gemini.RejectedRequestError, match="SAFETY"):
        pool.generate(["gemini-3.8-flash", "gemini-3.6-flash"], [], Triage)
    assert fake.calls == ["gemini-3.8-flash"]  # not 3 tries on each model: it would be blocked every time


def blocked_or(generate):
    def answer(model, contents, config):
        outcome = generate(model, contents, config)
        return outcome.parsed if isinstance(outcome.parsed, Blocked) else outcome

    return answer


@pytest.mark.parametrize(
    "error",
    [
        client_error(400, "API key not valid. Please pass a valid API key. [reason: API_KEY_INVALID]"),
        client_error(400, "API key expired. Please renew the API key."),
        client_error(401, "Request had invalid authentication credentials."),
    ],
)
def test_a_key_that_doesnt_work_stops_everything_instead_of_rejecting_posts(pool, error):
    with_models(pool, {"gemini-3.8-flash": [error]})
    with pytest.raises(gemini.GeminiKeyError):
        pool.generate(["gemini-3.8-flash"], [], Triage)
    assert not issubclass(gemini.GeminiKeyError, gemini.ExtractionError)  # never recorded as a rejected post


def test_other_request_errors_are_still_a_rejection(pool):
    with_models(pool, {"gemini-3.8-flash": [client_error(400, "Unable to process input image.")]})
    with pytest.raises(gemini.RejectedRequestError):
        pool.generate(["gemini-3.8-flash"], [], Triage)


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (client_error(400, "Unable to process input image"), gemini.RejectedRequestError),
        (errors.ServerError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}}), None),
    ],
)
def test_lite_only_extraction_keeps_its_error_instead_of_waiting_for_quota(pool, monkeypatch, failure, raised):
    """Lite-only mode has no provisional models: a rejection must stay a rejection (recorded, not retried every
    run) and a busy model a failure (an error, not "no quota left")."""
    from pa_bailar.extraction import EventExtractor

    monkeypatch.setattr(config, "EXTRACTION_MODELS", ("gemini-3.5-flash-lite",))
    monkeypatch.setattr(config, "PROVISIONAL_MODELS", ())
    with_models(pool, {"gemini-3.5-flash-lite": [failure] * gemini.ATTEMPTS_PER_MODEL})
    extractor = EventExtractor.__new__(EventExtractor)
    extractor.pool = pool
    post = {"id": "p1", "timestamp": "2026-10-01T12:00:00+0000", "permalink": "x", "media_type": "IMAGE"}
    published = datetime(2026, 10, 1, 12, tzinfo=UTC)
    with pytest.raises(gemini.ExtractionError) as caught:
        extractor.extract("academia", post, published, [], [])
    assert not isinstance(caught.value, gemini.QuotaExhaustedError)
    assert raised is None or isinstance(caught.value, raised)


# ---------- review fixes (2): answers that will never parse ----------


def test_an_answer_cut_off_at_its_length_limit_is_rejected_at_once(pool, monkeypatch):
    """Review finding: an answer cut off (MAX_TOKENS) was retried 3 times on each model, on every run for a week."""
    fake = with_models(pool, {"gemini-3.8-flash": [Blocked("MAX_TOKENS")], "gemini-3.6-flash": [ANSWER]})
    monkeypatch.setattr(fake, "generate_content", blocked_or(fake.generate_content))
    with pytest.raises(gemini.RejectedRequestError, match="demasiado larga"):
        pool.generate(("gemini-3.8-flash", "gemini-3.6-flash"), [], Triage)
    assert fake.calls == ["gemini-3.8-flash"]


def test_an_answer_that_isnt_json_is_asked_again_once_per_model(pool):
    bad = "not json"
    fake = with_models(pool, {"gemini-3.8-flash": [bad, bad, bad], "gemini-3.6-flash": [bad, bad, bad]})
    with pytest.raises(gemini.UnreadableAnswerError):
        pool.generate(("gemini-3.8-flash", "gemini-3.6-flash"), [], Triage)
    assert fake.calls == ["gemini-3.8-flash", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.6-flash"]


def test_a_second_try_that_parses_is_used(pool):
    fake = with_models(pool, {"gemini-3.8-flash": ["not json", ANSWER]})
    assert pool.generate(("gemini-3.8-flash",), [], Triage) == (ANSWER, "gemini-3.8-flash")
    assert fake.calls == ["gemini-3.8-flash", "gemini-3.8-flash"]


def test_a_busy_model_among_unreadable_answers_is_a_plain_failure(pool):
    """Only answers that never parse count toward giving a post up: a busy model may answer next run."""
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}})
    with_models(pool, {"gemini-3.8-flash": ["not json", "not json"], "gemini-3.6-flash": [busy, busy, busy]})
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(("gemini-3.8-flash", "gemini-3.6-flash"), [], Triage)
    assert not isinstance(raised.value, gemini.UnreadableAnswerError | gemini.QuotaExhaustedError)


def test_unreadable_flash_answers_stay_unreadable_when_flash_lite_is_out(pool, monkeypatch):
    """Not a quota wait (never counted toward giving the post up, so Flash would be spent on it every run)."""
    from pa_bailar.extraction import EventExtractor

    monkeypatch.setattr(config, "EXTRACTION_MODELS", ("gemini-3.8-flash",))
    monkeypatch.setattr(config, "PROVISIONAL_MODELS", ("gemini-3.5-flash-lite",))
    pool._used["gemini-3.5-flash-lite"] = config.MODEL_LIMITS["gemini-3.5-flash-lite"].requests_per_day
    with_models(pool, {"gemini-3.8-flash": ["not json", "not json"]})
    extractor = EventExtractor.__new__(EventExtractor)
    extractor.pool = pool
    post = {"id": "p1", "timestamp": "2026-10-01T12:00:00+0000", "permalink": "x", "media_type": "IMAGE"}
    with pytest.raises(gemini.UnreadableAnswerError):
        extractor.extract("academia", post, datetime(2026, 10, 1, 12, tzinfo=UTC), [], [])


# ---------- a busy model is paused, not retried on every post (6 Oct 2026: Flash's day spent on 503s) ----------


def test_a_model_busy_on_every_attempt_is_skipped_for_a_while_with_its_budget_kept(pool):
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}})
    attempts = gemini.ATTEMPTS_PER_MODEL
    fake = with_models(pool, {"gemini-3.8-flash": [busy] * attempts + [ANSWER], "gemini-3.6-flash": [ANSWER, ANSWER]})
    flash = ("gemini-3.8-flash", "gemini-3.6-flash")
    assert pool.generate(flash, [], Triage) == (ANSWER, "gemini-3.6-flash")
    assert pool.paused("gemini-3.8-flash") and not pool.any_ready(("gemini-3.8-flash",))
    assert pool.any_ready(flash) and pool.has_budget("gemini-3.8-flash")

    assert pool.generate(flash, [], Triage) == (ANSWER, "gemini-3.6-flash")  # the busy one isn't asked again
    assert fake.calls == ["gemini-3.8-flash"] * attempts + ["gemini-3.6-flash", "gemini-3.6-flash"]

    pool._paused_until["gemini-3.8-flash"] = 0.0  # the pause is over
    assert pool.generate(flash, [], Triage) == (ANSWER, "gemini-3.8-flash")


def test_only_paused_models_left_is_a_busy_failure_not_a_quota_wait(pool):
    """So the extraction falls back to a provisional read, and the post isn't treated as out of quota."""
    pool._paused_until["gemini-3.8-flash"] = gemini.time.monotonic() + 60
    fake = with_models(pool, {"gemini-3.8-flash": [ANSWER]})
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(("gemini-3.8-flash",), [], Triage)
    assert not isinstance(raised.value, gemini.QuotaExhaustedError | gemini.UnreadableAnswerError)
    assert fake.calls == []


def test_a_busy_models_pause_can_be_shorter_for_a_run(pool):
    """The stories' night (config.STORY_LITE_PAUSE_SECONDS): 15 minutes is longer than what's left of it."""
    models = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}})
    pool.busy_pauses = {"gemini-3.5-flash-lite": 90}
    with_models(pool, {model: [busy] * gemini.ATTEMPTS_PER_MODEL for model in models})
    now = gemini.time.monotonic()
    with pytest.raises(gemini.ExtractionError):
        pool.generate(models, [], Triage)
    assert pool._paused_until["gemini-3.5-flash-lite"] == pytest.approx(now + 90, abs=30)
    assert pool._paused_until["gemini-3.8-flash"] == pytest.approx(now + gemini.BUSY_PAUSE_SECONDS, abs=30)


def test_a_stories_second_try_waits_only_when_the_runs_time_allows_it(pool):
    """EventExtractor.stories_wait: until a Flash-Lite is free of its busy pause, unless that's too late or its quota is
    used up."""
    now = gemini.time.monotonic()
    extractor = EventExtractor("unused-key", deadline=now + 600)
    extractor.pool = pool
    assert extractor.stories_wait() == 0
    pool._paused_until.update(dict.fromkeys(config.TRIAGE_MODELS, now + 300))
    assert extractor.stories_wait() == pytest.approx(300, abs=5)
    pool._paused_until.update(dict.fromkeys(config.TRIAGE_MODELS, now + 590))  # no time left to read after that
    assert extractor.stories_wait() is None
    pool._paused_until.clear()
    pool._used.update({model: gemini.daily_budget(model) for model in config.TRIAGE_MODELS})
    assert extractor.stories_wait() is None


def test_flash_is_ready_when_its_soonest_pause_ends_and_never_without_budget(pool):
    """What the upgrades wait for (Sweep._wait_for_flash): among the models with budget left, the soonest end of a
    busy pause (a model not paused is ready now); with no budget left, nothing to wait for (None)."""
    flash = ("gemini-3.8-flash", "gemini-3.6-flash")
    now = gemini.time.monotonic()
    pool._paused_until.update({"gemini-3.8-flash": now + 60, "gemini-3.6-flash": now + 30})
    assert pool.ready_at(flash) == now + 30
    pool._used["gemini-3.6-flash"] = gemini.daily_budget("gemini-3.6-flash")  # out of quota: its pause doesn't count
    assert pool.ready_at(flash) == now + 60
    del pool._paused_until["gemini-3.8-flash"]  # the pause is over
    assert pool.ready_at(flash) <= gemini.time.monotonic()
    pool._used["gemini-3.8-flash"] = gemini.daily_budget("gemini-3.8-flash")
    assert pool.ready_at(flash) is None


def test_a_one_off_busy_answer_doesnt_pause_the_model(pool):
    busy = errors.ServerError(503, {"error": {"code": 503, "message": "busy", "status": "UNAVAILABLE"}})
    with_models(pool, {"gemini-3.8-flash": [busy, ANSWER]})
    pool.generate(("gemini-3.8-flash",), [], Triage)
    assert not pool.paused("gemini-3.8-flash")


def test_every_model_of_every_role_has_its_limits():
    """Each role takes several models, each with its own free-tier quota (config.MODEL_LIMITS, 6 Oct 2026)."""
    for role in (config.TRIAGE_MODELS, config.EXTRACTION_MODELS, config.PROVISIONAL_MODELS):
        assert role and all(model in config.MODEL_LIMITS for model in role)
    assert not set(config.EXTRACTION_MODELS) & set(config.PROVISIONAL_MODELS)  # a final read is never provisional


# ---------- The real SDK, against a server on this machine ----------
# The fakes above raise what we believe the SDK raises. google-genai 3 changed both its HTTP library (httpx to httpx2:
# a timeout was no longer caught) and its default API version, with every test above still passing.


@pytest.fixture
def silent_gemini(monkeypatch) -> Iterator[list[str]]:
    """A Gemini that takes each request and never answers; the paths it was asked for."""
    asked: list[str] = []
    done = threading.Event()

    class Silent(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            asked.append(self.path)
            done.wait(20)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Silent)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(config, "GEMINI_TIMEOUT_SECONDS", 1)
    yield asked
    done.set()
    server.shutdown()
    server.server_close()


def test_a_real_timeout_of_the_sdk_goes_on_to_the_next_model(silent_gemini, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "GEMINI_USAGE_FILE", tmp_path / "usage.json")
    monkeypatch.setattr(config, "BACKUP_MODEL_TIMEOUTS", {"gemini-4-hydrogen": 1})
    monkeypatch.setattr(gemini, "ATTEMPTS_PER_MODEL", 1)
    pool = gemini.ModelPool("unused-key")
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(("gemini-3.8-flash", "gemini-4-hydrogen"), ["hola"], Triage)
    assert not isinstance(raised.value, gemini.QuotaExhaustedError)
    assert pool.paused("gemini-3.8-flash") and pool.paused("gemini-4-hydrogen")
    # The backup's own timeout goes in the request's options: they must not drop the client's API version.
    assert silent_gemini == [
        f"/{config.GEMINI_API_VERSION}/models/{model}:generateContent"
        for model in ("gemini-3.8-flash", "gemini-4-hydrogen")
    ]


# A reply that arrives whole as far as the connection knows, and still can't be read: its gzip cut short, or not JSON
# (a proxy's page). No error of the network's (httpx2.TransportError), so nothing caught it and the whole run stopped.
ANSWERED = json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": ANSWER.model_dump_json()}]}}]})
CUT_IN_THE_DATA = (gzip.compress(ANSWERED.encode())[:-12], "gzip")
CUT_AT_THE_END = (gzip.compress(ANSWERED.encode())[:-8], "gzip")
NOT_JSON = (b"<html>Bad gateway</html>", None)


@pytest.fixture
def replying_gemini(monkeypatch, tmp_path) -> Iterator[list[tuple[bytes, str | None]]]:
    """A Gemini on this machine that sends these replies in turn (body, its encoding), each with status 200."""
    replies: list[tuple[bytes, str | None]] = []

    class Replying(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body, encoding = replies.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Replying)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(config, "GEMINI_USAGE_FILE", tmp_path / "usage.json")
    monkeypatch.setattr(config, "PACING_MARGIN_SECONDS", 0)
    monkeypatch.setattr(gemini.time, "sleep", lambda seconds: None)
    yield replies
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("reply", [CUT_IN_THE_DATA, CUT_AT_THE_END, NOT_JSON])
def test_a_reply_that_cannot_be_read_is_asked_again(replying_gemini, reply):
    replying_gemini += [reply, (ANSWERED.encode(), None)]
    assert gemini.ModelPool("unused-key").generate(("gemini-3.8-flash",), ["hola"], Triage)[0] == ANSWER
    assert replying_gemini == []


@pytest.mark.parametrize("reply", [CUT_IN_THE_DATA, CUT_AT_THE_END, NOT_JSON])
def test_replies_that_never_arrive_whole_leave_the_post_for_a_later_run(replying_gemini, reply):
    """Not the post's fault: never an UnreadableAnswerError, which gives a post up after a few runs. A backup gets its
    one try, as with any failure."""
    replying_gemini += [reply] * (gemini.ATTEMPTS_PER_MODEL + 1)
    pool = gemini.ModelPool("unused-key")
    with pytest.raises(gemini.ExtractionError) as raised:
        pool.generate(("gemini-3.8-flash", "gemini-4-hydrogen"), ["hola"], Triage)
    assert type(raised.value) is gemini.ExtractionError
    assert replying_gemini == [] and pool.paused("gemini-3.8-flash") and pool.paused("gemini-4-hydrogen")


def test_a_model_that_writes_no_valid_json_is_still_an_unreadable_answer(replying_gemini):
    """The reply is whole and only the model's text is wrong: asked twice, and the post counts it."""
    nonsense = {"candidates": [{"content": {"role": "model", "parts": [{"text": "no es JSON"}]}}]}
    replying_gemini += [(json.dumps(nonsense).encode(), None)] * gemini.INVALID_ANSWER_ATTEMPTS
    with pytest.raises(gemini.UnreadableAnswerError):
        gemini.ModelPool("unused-key").generate(("gemini-3.8-flash",), ["hola"], Triage)
    assert replying_gemini == []
