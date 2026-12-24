"""discover: find dance academies in Bogotá among the accounts you follow, from your Instagram export.

Usage (from the repository root):
    .venv\\Scripts\\python -m pa_bailar discover private\\following.html
    .venv\\Scripts\\python -m pa_bailar discover private\\following.html --max-instagram 100
    .venv\\Scripts\\python -m pa_bailar discover private\\following.html --max-instagram 0 --recheck-personal 100

Resumable: results are cached in private/discovery.json; run it again to continue.
Writes private/discovery_report.md. Everything stays in private/ (git-ignored).
"""

import argparse
import logging
import time
from pathlib import Path

import httpx2
from google.genai import errors as genai_errors

from pa_bailar import config, discovery, storage, sweep_state
from pa_bailar.gemini import ExtractionError, GeminiKeyError, ModelPool, daily_budget, quota_day
from pa_bailar.instagram import InstagramClient, InstagramError, is_not_visible, is_rate_limited
from pa_bailar.logs import setup_logging
from pa_bailar.models import AccountClassification, GeminiUsage

CACHE_FILE = config.PRIVATE_DIR / "discovery.json"
REPORT_FILE = config.PRIVATE_DIR / "discovery_report.md"
# The Instagram app's quota is about 200 calls an hour, shared with the daily sweep: ~100 an hour here,
# a pause whenever Meta reports the app past USAGE_PAUSE_PERCENT of it, and none around the sweep's times.
SECONDS_BETWEEN_INSTAGRAM_CALLS = 36
USAGE_PAUSE_PERCENT = 60
USAGE_PAUSE_SECONDS = 10 * 60
QUIET_PAUSE_SECONDS = 5 * 60  # rechecks while the daily sweep has the quota (discovery.near_sweep)

log = logging.getLogger("discover")


def gemini_allowance(pool: ModelPool) -> int:
    """Flash-Lite requests discovery may still use today, over the models it asks (config.TRIAGE_MODELS, each with its
    own quota). The key's quota is shared with the sweeps, whose usage is on the sweep-state branch, not in this
    computer's state/: the daily budgets, minus what the sweeps used, what discovery used, and
    config.DISCOVERY_LEAVES_FOR_SWEEPS for today's later sweeps."""
    sweep_state.refresh()
    by_sweeps = GeminiUsage.model_validate(sweep_state.read(config.GEMINI_USAGE_FILE.name, {})).on(quota_day()).requests
    left = sum(daily_budget(model) - by_sweeps.get(model, 0) - pool.used(model) for model in config.TRIAGE_MODELS)
    return max(0, left - config.DISCOVERY_LEAVES_FOR_SWEEPS)


def check_profiles(
    instagram: InstagramClient, todo: list[str], cache: dict[str, discovery.DiscoveredAccount], today: str
) -> None:
    """Ask Instagram whether each account is a business (its profile and dance hint) or personal, paced and paused
    around the sweeps and Instagram's quota; stops at its rate limit. The cache is saved after each one."""
    for count, username in enumerate(todo, start=1):
        time.sleep(SECONDS_BETWEEN_INSTAGRAM_CALLS if count > 1 else 0)
        while discovery.near_sweep(config.now_bogota()):
            log.info("  The daily sweep is about to run or running: pausing Instagram checks 5 min")
            time.sleep(QUIET_PAUSE_SECONDS)
        while instagram.app_usage_percent >= USAGE_PAUSE_PERCENT:
            log.info("  Instagram app at %s%% of its hourly quota: pausing 10 min", instagram.app_usage_percent)
            time.sleep(USAGE_PAUSE_SECONDS)
            instagram.app_usage_percent = 0  # the next call reports the real value again
        try:
            profile = instagram.fetch_profile(username)
        except InstagramError as error:
            if is_rate_limited(error):
                log.warning("Instagram rate limit reached (%s): stopping. Run again in an hour to continue.", error)
                break
            if not is_not_visible(error):
                log.warning("  @%s: %s (will retry next run)", username, error)
                continue
            cache[username] = discovery.DiscoveredAccount(username=username, status="personal", checked_on=today)
        else:
            hint = discovery.profile_hint(profile)
            cache[username] = discovery.DiscoveredAccount(
                username=username, status="business", profile=profile, dance_hint=hint
            )
            log.info("  [%s/%s] @%s business%s", count, len(todo), username,
                     f", dance hint {hint}" if hint else "")  # fmt: skip
        discovery.save_cache(CACHE_FILE, cache)


def classify(pool: ModelPool, cache: dict[str, discovery.DiscoveredAccount], max_gemini: int) -> None:
    """Classify the business accounts with a dance hint (strongest hint first), at most `max_gemini` and within
    what the sweeps leave of today's quota. Stops at the first Gemini failure; the cache is saved after each one."""
    to_classify = [a for a in cache.values() if a.status == "business" and a.dance_hint and not a.classification]
    to_classify.sort(key=lambda a: -a.dance_hint)
    allowance = gemini_allowance(pool)
    if to_classify and allowance < max_gemini:
        log.info(
            "Gemini: %s classifications today at most, leaving the daily sweeps %s Flash-Lite requests",
            allowance,
            config.DISCOVERY_LEAVES_FOR_SWEEPS,
        )
    for account in to_classify[: min(max_gemini, allowance)]:
        if account.profile is None:  # business accounts always have one; nothing to classify otherwise
            continue
        try:
            classification, model = pool.generate(
                config.TRIAGE_MODELS, discovery.classify_prompt(account.profile), AccountClassification
            )
        except GeminiKeyError as error:
            log.warning(
                "  classification stopped: Gemini's API key doesn't work (%s): replace it in .env and run again", error
            )
            break
        except (ExtractionError, genai_errors.APIError, httpx2.TransportError) as error:
            # Out of quota, or Gemini busy or unreachable: what's classified so far is saved.
            log.warning("  classification stopped: %s (run again later to continue)", error)
            break
        account.classification, account.classified_by = classification, model
        log.info("  @%s → %s, Bogotá: %s", account.username, classification.kind, classification.in_bogota)
        discovery.save_cache(CACHE_FILE, cache)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m pa_bailar discover", description=__doc__.splitlines()[0])
    parser.add_argument("export", type=Path, help="following.html or following.json from your Instagram export")
    parser.add_argument("--max-instagram", type=int, default=220, help="Instagram profile checks this run")
    parser.add_argument(
        "--max-gemini", type=int, default=250, help="Gemini classifications this run (shares the daily quota)"
    )
    parser.add_argument(
        "--recheck-personal",
        type=int,
        default=0,
        help="ask Instagram again about this many accounts marked personal (one call each; a verdict goes stale)",
    )
    args = parser.parse_args(argv)
    setup_logging()

    following = discovery.parse_following(args.export)
    already = set(storage.read_accounts())
    cache = discovery.load_cache(CACHE_FILE)
    log.info(
        "%s followed accounts · %s already checked · %s already in accounts.txt",
        len(following),
        len(cache),
        len(already),
    )

    instagram = InstagramClient.from_env()
    pool = ModelPool(config.require_env("GEMINI_API_KEY"))

    # 1. Instagram: business or personal? (dance-looking usernames first), then the "personal" ones due again.
    today = config.now_bogota().date().isoformat()
    new = [u for u in discovery.by_likelihood(following) if u not in cache and u not in already]
    again = [u for u in discovery.recheck_candidates(cache, today) if u not in already]
    todo = new[: args.max_instagram] + again[: args.recheck_personal]
    if again and args.recheck_personal:
        log.info("Rechecking %s of %s accounts marked personal", min(len(again), args.recheck_personal), len(again))
    check_profiles(instagram, todo, cache, today)

    # 2. Gemini: classify business accounts with a dance hint, within what the sweeps leave
    classify(pool, cache, args.max_gemini)

    REPORT_FILE.write_text(discovery.report_markdown(cache, already, len(following)), encoding="utf-8")
    remaining = len([u for u in following if u not in cache and u not in already])
    log.info("\nReport: %s · %s accounts still to check on Instagram", REPORT_FILE, remaining)


if __name__ == "__main__":
    main()
