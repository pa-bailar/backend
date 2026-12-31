"""Gemini calls within the free quotas.

`ModelPool` calls models in a preferred order, spaces calls per model (requests per minute), stops using a
model when its daily budget is spent, and persists the day's usage so several runs on the same day share
it. Errors: `ExtractionError` (no model could answer now: retry later), `QuotaExhaustedError` (its kind for
when every model is out of today's quota or not offered to this key: nothing failed, the post just waits) and
`RejectedRequestError` (Gemini refused the request itself, blocked its answer, or cut it off at its length limit:
retrying won't help) and `UnreadableAnswerError` (every model that answered gave no valid JSON, even when asked
twice: the sweep gives the post up after a few runs of this, pipeline/sweep.py). With a
`deadline` (the run's time budget), no request starts after it: `OutOfTimeError`, a kind of `QuotaExhaustedError`.
`GeminiKeyError` is apart: the API key itself doesn't work (invalid, expired, revoked), so nothing can be
read until it's replaced. It isn't an `ExtractionError`, so no post is marked as rejected because of it.

A timeout, a dropped connection or a reply that arrives damaged (`NO_REPLY_ERRORS`, raised as they are by the SDK) is
retried like a busy server (5xx). A model still busy on its last attempt is paused (`BUSY_PAUSE_SECONDS`): skipped like
a busy one, its budget kept, so an overloaded Flash doesn't take the day's few requests in retries post after post.

A model Gemini says isn't available to this key (404 or 403, e.g. if Google took it out of the free tier) is
skipped for the rest of the day like a spent one, and listed in `unavailable` for the health checks.

Backups (`config.BACKUP_MODEL_TIMEOUTS`) are used only when they answer at once: one attempt per post, with their own
timeout, never a wait (not for their per-minute pacing either: a backup not free yet is passed over). One that fails
is skipped for the rest of the run, and its failure doesn't count in the error raised when no model answers: the
models around it decide that, as if it weren't in the list.
"""

import json
import logging
import math
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import httpx2
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from . import config, storage
from .models import GeminiUsage

log = logging.getLogger(__name__)

ATTEMPTS_PER_MODEL = 3
INVALID_ANSWER_ATTEMPTS = 2  # an answer that isn't valid JSON is asked again once per model, not ATTEMPTS_PER_MODEL
SERVER_ERROR_BACKOFF_SECONDS = 5  # multiplied by the attempt number
# A model busy on every attempt is skipped this long. On 6 Oct 2026 Flash answered 503 all morning, and 3 attempts
# per model per post spent its whole daily budget (36 requests, each counted: Google may count them) on nothing.
BUSY_PAUSE_SECONDS = 15 * 60
RATE_LIMIT_WAIT_SECONDS = 60  # per-minute quotas reset within a minute
# No reply to read, by no fault of the post: the network failed (a timeout, a dropped connection), or a reply came with
# its gzip cut short or not as JSON at all. The SDK raises them as they are, neither an APIError nor an OSError. A model
# whose own text isn't valid JSON is something else: the SDK raises nothing (UnreadableAnswerError).
NO_REPLY_ERRORS = (httpx2.TransportError, httpx2.DecodingError, json.JSONDecodeError)


class ExtractionError(RuntimeError):
    """No Gemini model could answer (all out of quota, unavailable or failing). Worth retrying later."""


class QuotaExhaustedError(ExtractionError):
    """Every model asked for is out of today's quota or not available to this key: nothing failed, the work
    waits for a later run."""


class OutOfTimeError(QuotaExhaustedError):
    """The run's time budget is used (ModelPool.deadline): no request starts, the work waits for the next run."""


class RejectedRequestError(ExtractionError):
    """Gemini refused this request itself (e.g. an image it can't read): retrying won't help."""


class UnreadableAnswerError(ExtractionError):
    """The models that answered gave no valid JSON (asked twice each), and none failed otherwise: the same post will
    likely do it again. Retried next run, up to a limit (config.UNREADABLE_RUNS)."""


class GeminiKeyError(Exception):
    """The API key doesn't work (invalid, expired or revoked): every request fails until it's replaced."""


# Why an answer can come back empty on purpose: retrying the same post gives the same block.
_BLOCKED = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY", "RECITATION"}
# An answer cut off at the model's output limit: the same post gives as long an answer every time.
_TOO_LONG = "MAX_TOKENS"


def quota_date(moment: datetime) -> date:
    """The Gemini quota day `moment` falls in: daily quotas reset at midnight Pacific time."""
    return moment.astimezone(ZoneInfo(config.QUOTA_TIMEZONE)).date()


def quota_day() -> str:
    """Today's Gemini quota day (Pacific), as the usage file stores it."""
    return quota_date(datetime.now(UTC)).isoformat()


def quota_reset(now: datetime) -> datetime:
    """When Gemini's daily quotas reset next (midnight Pacific), in Bogotá time."""
    pacific = now.astimezone(ZoneInfo(config.QUOTA_TIMEZONE))
    midnight = datetime.combine(pacific.date() + timedelta(days=1), datetime.min.time(), pacific.tzinfo)
    return midnight.astimezone(config.BOGOTA_TZ)


def daily_budget(model: str) -> int:
    limit = config.MODEL_LIMITS[model]
    return max(0, limit.requests_per_day - config.DAILY_BUDGET_MARGIN)


def _is_key_error(error: errors.ClientError) -> bool:
    """Gemini answers an invalid, expired or revoked key with 400 (API_KEY_INVALID) or 401/403."""
    text = str(error).lower()
    return error.code == 401 or (
        error.code in (400, 403)
        and any(sign in text for sign in ("api_key_invalid", "api key not valid", "api key expired"))
    )


def _blocked(response: types.GenerateContentResponse) -> str | None:
    """Why Gemini blocked this answer (a safety filter…), if it did."""
    feedback = getattr(response, "prompt_feedback", None)
    if feedback is not None and feedback.block_reason:
        return str(getattr(feedback.block_reason, "name", feedback.block_reason))
    for candidate in getattr(response, "candidates", None) or []:
        reason = getattr(candidate.finish_reason, "name", None)
        if reason in _BLOCKED or reason == _TOO_LONG:
            return str(reason)
    return None


def _parsed[T: BaseModel](model: str, response: types.GenerateContentResponse, schema: type[T]) -> T | None:
    """The answer, if it's valid JSON for `schema`; None if it isn't (worth asking once more). RejectedRequestError
    when Gemini blocked it or cut it off at its length limit: the same post would get the same answer."""
    if isinstance(response.parsed, schema):
        return response.parsed
    if (reason := _blocked(response)) == _TOO_LONG:
        raise RejectedRequestError(f"respuesta demasiado larga ({model}, {reason})")
    if reason:
        raise RejectedRequestError(f"{model} blocked the answer ({reason})")
    return None


def _failure(models: tuple[str, ...], failed: bool, busy: bool) -> ExtractionError:
    """Why no model answered: none was tried (out of quota), only unreadable answers, or a model busy or failing."""
    if not failed:
        return QuotaExhaustedError(f"no quota left today ({', '.join(models) or 'no model'})")
    if not busy:
        return UnreadableAnswerError(f"no valid JSON from {', '.join(models)}")
    return ExtractionError(f"no model could answer ({', '.join(models)})")


def _is_daily_quota_error(error: errors.ClientError) -> bool:
    """A 429 for the per-day quota: its message or quota id says so ("GenerateRequestsPerDay…"). Any other 429 is
    the per-minute limit, however often it repeats."""
    text = str(error).lower()
    return "per day" in text or "perday" in text or "daily" in text


class ModelPool:
    """Calls Gemini models in a preferred order while respecting each one's quotas."""

    def __init__(self, api_key: str, client: genai.Client | None = None, backups: bool = True):
        """`client` is for tests; by default a Gemini client with a request timeout. `backups`: False treats the
        backup models like any other (the bake-off, which measures them as they are)."""
        self._backups = backups
        self._client = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version=config.GEMINI_API_VERSION, timeout=config.GEMINI_TIMEOUT_SECONDS * 1000
            ),
        )
        self._day = quota_day()
        usage = storage.load_gemini_usage().on(self._day)
        self._used: Counter[str] = Counter(usage.requests)
        self._last_call: dict[str, float] = {}
        self.requests_this_run: Counter[str] = Counter()
        # Models Gemini said this key can't use, today: kept for the quota day's later runs, which skip them as spent
        # without asking, so that every run reports them (health counts runs in a row; the day's second run, with an
        # empty list, reset the count and the warning never came).
        self.unavailable: set[str] = set(usage.unavailable)
        self._paused_until: dict[str, float] = {}  # time.monotonic() until which a busy model is skipped
        self._reserved: dict[str, int] = {}  # requests left for later runs today (`reserve`)
        # time.monotonic() after which no request starts (OutOfTimeError): the run's time budget, set by EventExtractor.
        self.deadline: float | None = None
        self.busy_pauses: dict[str, float] = {}  # seconds a busy model is skipped, when not BUSY_PAUSE_SECONDS

    def used(self, model: str) -> int:
        """Requests to `model` counted today (this pool's usage file)."""
        return self._used[model]

    def has_budget(self, model: str) -> bool:
        return self._used[model] < daily_budget(model) - self._reserved.get(model, 0)

    def reserve(self, models: tuple[str, ...], share: float) -> None:
        """Leave `share` of each model's daily budget unused by this run, for later runs of the same quota day."""
        for model in models:
            self._reserved[model] = int(daily_budget(model) * share)

    def any_budget(self, models: tuple[str, ...]) -> bool:
        return any(self.has_budget(model) for model in models)

    def paused(self, model: str) -> bool:
        """Busy on every attempt a moment ago (BUSY_PAUSE_SECONDS), or a backup that failed this run: skipped until
        then, its budget kept."""
        return time.monotonic() < self._paused_until.get(model, 0.0)

    def any_ready(self, models: tuple[str, ...]) -> bool:
        """Some model with budget left and not paused."""
        return any(self.has_budget(model) and not self.paused(model) for model in models)

    def ready_at(self, models: tuple[str, ...]) -> float | None:
        """When a model with budget left is next free of its busy pause (time.monotonic(); now or earlier if one is
        ready), or None when none has budget: then there's nothing to wait for."""
        with_budget = [model for model in models if self.has_budget(model)]
        if not with_budget:
            return None
        return min(self._paused_until.get(model, 0.0) for model in with_budget)

    def _spend(self, model: str) -> None:
        self._used[model] += 1
        self.requests_this_run[model] += 1
        self._persist()

    def _exhaust(self, model: str) -> None:
        self._used[model] = max(self._used[model], daily_budget(model))
        self._persist()

    def _persist(self) -> None:
        """Save today's usage, so later runs on the same quota day share the budget."""
        storage.save_gemini_usage(
            GeminiUsage(day=self._day, requests=dict(self._used), unavailable=sorted(self.unavailable))
        )

    def _check_time(self) -> None:
        """OutOfTimeError once the deadline has passed: no request starts after it."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise OutOfTimeError("the run's time budget is used")

    def _pacing_wait(self, model: str) -> float:
        """Seconds until `model` may be called again (its requests per minute); 0 or less: now."""
        interval = 60 / config.MODEL_LIMITS[model].requests_per_minute + config.PACING_MARGIN_SECONDS
        return interval - (time.monotonic() - self._last_call.get(model, 0.0))

    def _pace(self, model: str) -> None:
        if (wait := self._pacing_wait(model)) > 0:
            time.sleep(wait)
        self._last_call[model] = time.monotonic()

    def _is_backup(self, model: str) -> bool:
        return self._backups and model in config.BACKUP_MODEL_TIMEOUTS

    def _ask_backup[T: BaseModel](
        self,
        model: str,
        contents: types.ContentListUnionDict,
        schema: type[T],
        generation_config: types.GenerateContentConfig,
    ) -> T | None:
        """A backup's answer, or None: not free now (out of budget, failed earlier this run, or its per-minute
        pacing), or it failed now. A failure of the model itself skips it for the rest of the run; one about this
        post alone (a blocked answer, one cut off) only for this post. Never sleeps. GeminiKeyError as any model."""
        self._check_time()
        if not self.has_budget(model) or self.paused(model) or self._pacing_wait(model) > 0:
            return None
        self._last_call[model] = time.monotonic()
        self._spend(model)
        timeout = types.HttpOptions(timeout=config.BACKUP_MODEL_TIMEOUTS[model] * 1000)
        try:
            response = self._client.models.generate_content(
                model=model, contents=contents, config=generation_config.model_copy(update={"http_options": timeout})
            )
            answer = _parsed(model, response, schema)
        except RejectedRequestError as error:
            log.info("    %s (a backup): %s, the next model", model, error)
            return None
        except errors.ClientError as error:
            if _is_key_error(error):
                raise GeminiKeyError(str(error)) from error
            if error.code in (403, 404):
                log.warning("    %s is not available to this API key (%s)", model, error.code)
                self.unavailable.add(model)
                self._exhaust(model)
                return None
            if error.code == 429 and _is_daily_quota_error(error):
                self._exhaust(model)
                return None
            if error.code == 429:  # its per-minute limit: free again in a minute, not worth waiting for
                self._paused_until[model] = time.monotonic() + RATE_LIMIT_WAIT_SECONDS
                return None
            reason = f"refused the request ({error.code})"
        except (errors.ServerError, *NO_REPLY_ERRORS) as error:
            reason = f"busy ({error.code if isinstance(error, errors.ServerError) else type(error).__name__})"
        else:
            if answer is not None:
                return answer
            reason = "no valid JSON"
        log.info("    %s (a backup): %s, skipped for the rest of the run", model, reason)
        self._paused_until[model] = math.inf
        return None

    def _after_client_error(
        self, model: str, attempt: int, error: errors.ClientError
    ) -> Literal["retry", "skip", "busy"]:
        """What a 4xx means for `model`: "retry" it (the per-minute limit: after waiting a minute), "skip" to the next
        model (not available to this key, or out of today's quota: nothing failed), or "busy" (the per-minute limit
        again: the next model, and this request counts as failed). Raises GeminiKeyError for a key that doesn't work,
        and RejectedRequestError for a request Gemini refuses."""
        if _is_key_error(error):
            raise GeminiKeyError(str(error)) from error
        if error.code in (403, 404):  # not available to this key (e.g. no longer in the free tier)
            log.warning("    %s is not available to this API key (%s)", model, error.code)
            self.unavailable.add(model)
            self._exhaust(model)
            return "skip"
        if error.code == 429 and _is_daily_quota_error(error):
            log.info("    %s daily quota used up, trying the next model", model)
            self._exhaust(model)
            return "skip"
        if error.code == 429 and attempt > 1:
            # Per-minute again after waiting: busy, not spent. The day's budget stays (a run that
            # marked it spent would lose the model for the whole quota day); the post is retried.
            log.info("    %s per-minute limit again, trying the next model", model)
            return "busy"
        if error.code == 429:
            log.info("    %s per-minute limit, waiting %ss", model, RATE_LIMIT_WAIT_SECONDS)
            time.sleep(RATE_LIMIT_WAIT_SECONDS)
            return "retry"
        # Any other 4xx is about the request itself (e.g. an unreadable image): permanent.
        raise RejectedRequestError(f"{model} rejected the request: {error}") from error

    def generate[T: BaseModel](
        self,
        models: tuple[str, ...],
        contents: types.ContentListUnionDict,
        schema: type[T],
        thinking: types.ThinkingLevel | None = None,
    ) -> tuple[T, str]:
        """The parsed answer of the first model in `models` that can give one, and that model's name.

        `thinking` lowers how much the model reasons before answering (faster, fewer tokens) for simple
        decisions; None keeps the model's default. Temperature stays at the default, as Google advises for
        Gemini 3 models.
        """
        generation_config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            thinking_config=types.ThinkingConfig(thinking_level=thinking) if thinking else None,
            # We pass no tools; disabling this also silences the SDK's warning about it.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        failed = False  # a model was tried and failed (busy, bad answer), as opposed to all out of quota
        busy = False  # a failure that wasn't an unreadable answer (busy, the network): worth retrying as is
        for model in models:
            if self._is_backup(model):  # failed or not free: as if it weren't in `models` (failed and busy untouched)
                answer = self._ask_backup(model, contents, schema, generation_config)
            else:
                answer, model_failed, model_busy = self._ask(model, contents, schema, generation_config)
                failed, busy = failed or model_failed, busy or model_busy
            if answer is not None:
                return answer, model
        raise _failure(models, failed, busy)

    def _ask[T: BaseModel](
        self,
        model: str,
        contents: types.ContentListUnionDict,
        schema: type[T],
        generation_config: types.GenerateContentConfig,
    ) -> tuple[T | None, bool, bool]:
        """`model`'s answer, with its retries (generate): (answer or None, it failed, it failed but not as an
        unreadable answer)."""
        failed = busy = False
        invalid = 0  # this model's answers that weren't valid JSON
        for attempt in range(1, ATTEMPTS_PER_MODEL + 1):
            self._check_time()
            if not self.has_budget(model):
                log.info("    %s: daily budget used up, skipping", model)
                break
            if self.paused(model):
                log.info("    %s: busy a moment ago, skipping", model)
                failed = busy = True
                break
            self._pace(model)
            self._spend(model)
            try:
                response = self._client.models.generate_content(
                    model=model, contents=contents, config=generation_config
                )
                if (answer := _parsed(model, response, schema)) is not None:
                    return answer, failed, busy
                failed, invalid = True, invalid + 1
                if invalid >= INVALID_ANSWER_ATTEMPTS:
                    log.info("    %s returned no valid JSON again, trying the next model", model)
                    break
                log.info("    %s returned no valid JSON, retrying", model)
            except (errors.ServerError, *NO_REPLY_ERRORS) as error:
                # Busy (5xx), or no reply to read.
                code = error.code if isinstance(error, errors.ServerError) else type(error).__name__
                log.info("    %s busy (%s), retrying", model, code)
                failed = busy = True
                if attempt < ATTEMPTS_PER_MODEL:
                    time.sleep(SERVER_ERROR_BACKOFF_SECONDS * attempt)
                else:
                    pause = self.busy_pauses.get(model, BUSY_PAUSE_SECONDS)
                    log.info("    %s still busy: skipped for %g minutes", model, pause / 60)
                    self._paused_until[model] = time.monotonic() + pause
            except errors.ClientError as error:
                verdict = self._after_client_error(model, attempt, error)
                if verdict == "retry":
                    continue
                if verdict == "busy":
                    failed = busy = True
                break  # the next model
        return None, failed, busy
