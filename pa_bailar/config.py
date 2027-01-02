"""Paths, settings and secrets for the backend.

Secrets come from environment variables: from .env (repository root) locally, from GitHub Actions secrets on CI.
"""

import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent  # the repository
ENV_FILE = ROOT_DIR / ".env"
load_dotenv(ENV_FILE)

# ---------- Files ----------
# Public output, read by the website: the data/ folder of the site repository (pa-bailar.github.io).
# Locally a clone next to this repository (Code/pa-bailar-web); on CI the workflow checks the site out
# and sets DATA_DIR.
DATA_DIR = Path(os.environ.get("DATA_DIR") or ROOT_DIR.parent / "pa-bailar-web" / "data").resolve()
EVENTS_FILE = DATA_DIR / "events.json"
META_FILE = DATA_DIR / "meta.json"
# The images live in their own repository (pa-bailar/media, media_store.py): the workflow copies them into
# data/flyers/ and data/previews/ before a run and pushes what changed after it; the site repository ignores them.
FLYERS_DIR = DATA_DIR / "flyers"
# Past events, archived instead of deleted (storage.archive_events): their records by the year of their last day
# (archive/<year>.json, in the site repository) and a small copy of their flyers (archive/flyers/, in the media one).
ARCHIVE_DIR = DATA_DIR / "archive"
ARCHIVE_FLYERS_DIR = ARCHIVE_DIR / "flyers"
# Backend-only input and state (on CI the state is kept in this repository's sweep-state branch).
ACCOUNTS_FILE = ROOT_DIR / "accounts.txt"
STATE_DIR = ROOT_DIR / "state"
PRIVATE_DIR = ROOT_DIR / "private"  # your own files (Instagram export, keys): git-ignored
PROCESSED_POSTS_FILE = STATE_DIR / "processed_posts.json"
ACCOUNT_STATE_FILE = STATE_DIR / "accounts.json"
GEMINI_USAGE_FILE = STATE_DIR / "gemini_usage.json"
RUN_HISTORY_FILE = STATE_DIR / "run_history.json"  # each sweep in short, for the health checks (health.py)
# Events taken off the site by hand ("Ocultar", Sweep.hide_event): never published again from the same posts.
HIDDEN_EVENTS_FILE = STATE_DIR / "hidden_events.json"
# The admin requests that changed events (Agregar, a story, Ocultar), for the admin page's history (changes.py).
ADMIN_RUNS_FILE = STATE_DIR / "admin_runs.json"
# The accounts' stories: when each was last looked at, what the readers have left, the latest nights
# (models.StoriesState).
STORIES_FILE = STATE_DIR / "stories.json"

# ---------- Instagram (Meta Graph API) ----------
GRAPH_API_URL = "https://graph.facebook.com/v26.0"
POSTS_PER_ACCOUNT = 10  # regular sweep; one API call per account regardless of this number
# The admin tools look for a post among this many of the account's latest (one API call): `admin why`, add-post.
ADMIN_POST_SEARCH = 50
SITE_URL = "https://pa-bailar.github.io"  # the public site, for links to events in the admin tools' answers
# The site repository's open data PRs (the sweep's, label `data`): where to look when a sweep's data didn't reach the
# site (health.unpublished_runs).
SITE_DATA_PRS_URL = "https://github.com/pa-bailar/pa-bailar.github.io/pulls?q=is%3Apr+is%3Aopen+label%3Adata"
# The admin page (admin-web/): "Ocultar"'s answer links to it with a post filled in, to publish it again in one tap.
ADMIN_URL = "https://pa-bailar-admin.jzamorac-9.workers.dev"
# Instagram's quota for our app, as a share used (0-100, from its usage headers, over a rolling hour; at 100 every
# call fails until the hour rolls on). The sweep stops before a read that would take it past the ceiling: the share
# now plus the next read's expected cost (instagram_usage.ReadCosts), never starting one at the ceiling or above. Until
# 9 Oct 2026 it stopped flat at 90%: that morning Meta took three times its usual time per read (a median 4.3 s,
# against 1.6 s), the sweep reached 90% after 28 accounts and 23 waited; on a normal day the forecast lets a few more
# in. discover pauses earlier (its own setting).
INSTAGRAM_USAGE_CEILING = 98
# The expected cost of a read: the highest of this run's last few (each read's share before and after it, in the same
# header), and this before the run has measured one (a slow day's cost, so the first read never overshoots). Meta's
# cost of a read is its processing time ("total_time"): ~1.3% normally (8 Oct 2026), about three times that on the slow
# morning of 9 Oct.
INSTAGRAM_READ_COST = 4
INSTAGRAM_COST_WINDOW = 5
# Each account is read about once a day (pipeline.Sweep._due_accounts): a sweep reads the accounts whose turn
# has come, those that waited longest first, and stops at its share (a third of the accounts plus a margin, for the
# three daily sweeps) or Instagram's limit; whoever it didn't reach is first next time. Quiet accounts (no post in
# QUIET_AFTER_DAYS), occasional ones (below) and unproductive ones (UNPRODUCTIVE_AFTER_POSTS of their posts on record,
# PROCESSED_RETENTION_DAYS, and none an event) take their turn every other day, dormant ones (no post in
# DORMANT_AFTER_DAYS) once a week: each read is an Instagram call that rarely finds anything new, and each costs ~1.3%
# of the app's hourly allowance whatever it asks for (measured 8 Oct 2026; 128 accounts then: the owner chose the
# quiet and unproductive tiers over a third sweep, then added one on 9 Oct when Meta slowed down, and the occasional
# tier that evening). 22 h: an account keeps its sweep, the same one the next day finds it due (a 6:30 read is due
# at 4:30, past the 3:00 sweep: 20.5 h; 2 h of slack for a late start or a long run), and no sweep of the same day reads
# it again. At 20 h (until 9 Oct 2026) a 6:30 read was due at 2:30, so the 3:00 sweep took the 6:30 sweep's accounts for
# good, and an account the 21:00 sweep missed once stayed in the morning: the evening sweep, the one that catches the
# day's posts before that night's events, lost its accounts (the bug-squash pass of 9 Oct 2026). Every other day:
# 46 h, the same sweep two days later.
SWEEP_EVERY_HOURS = 22
QUIET_SWEEP_EVERY_HOURS = 46
# A sweep with room in its share also reads the accounts due within this many hours (Sweep._due_accounts), closest to
# their turn first, up to its share and Instagram's forecast stop. Without it the 3:00 sweep had no account due (a 6:30
# read is due at 4:30) and read none on 10 Oct 2026, while the 6:30 one, on a slow Meta morning (~4% a read), stopped
# at 95% with 10 accounts left. 3 h takes a 6:30 read at 3:00 (1.5 h ahead) and never a 3:00 read at 21:00 (4 h ahead)
# nor a 21:00 read at 6:30 (12.5 h): the evening sweep keeps its accounts.
READ_AHEAD_HOURS = 3
QUIET_AFTER_DAYS = 30  # 45 until 8 Oct 2026
# Occasional accounts (the owner, 9 Oct 2026, to save Instagram reads without missing events): last post 8 to 29 days
# ago, every other day too, unless something of theirs waits for their next read (pipeline.sweep.hours_overdue,
# busy_accounts): an event on the site that hasn't ended, a post for Flash, an unreadable post, their first sweep.
# Posted within the week: daily. Replayed on the sweeps of 3–9 Oct: 16 of 134 accounts in it, ~8 fewer reads a day
# (7%), and not one event post read later. Over the lookback (DEFAULT_LOOKBACK_DAYS), so none of their posts is
# still re-read when the tier starts; 46 h between reads is well inside it, so no new post is missed.
OCCASIONAL_AFTER_DAYS = 8
UNPRODUCTIVE_AFTER_POSTS = 10
DORMANT_SWEEP_EVERY_HOURS = 164  # a bit under a week
DORMANT_AFTER_DAYS = 180
EXTRA_ACCOUNTS_PER_RUN = 5  # over each sweep's share, so a few late accounts still get read
# Short-notice accounts (the owner, 17 Oct 2026): bars and venues that announce a night the same day or the day before.
# Read at 3:00 or 6:30, a post at noon about that night waited for the next morning's read, after the event, and was
# discarded as "ya pasó" (@quemaquequema three times, @ritmomoderno once, 10–16 Oct). Their turn is the evening sweep
# (the last of SWEEP_TIMES): the sweeps before it don't read one, read-ahead never takes one, and the evening sweep
# reads them first among its due accounts, so its share and Instagram's stop push regular accounts to the next sweep
# instead, with no extra read (pipeline.sweep.short_notice_accounts, Sweep._due_accounts). From history, not a hand
# list: a turn's read found a post of the account already past within SHORT_NOTICE_MISS_DAYS (a first read's records
# don't count: a new account's first sweep reads posts a month old, a bar's the past week's nights; they're those within
# SHORT_NOTICE_FIRST_READ_HOURS of its earliest record), or it announces its events (its earliest post's day to the
# event's first day, over its events on the site: the last EVENT_RETENTION_DAYS) a median under SHORT_NOTICE_DAYS ahead
# over at least SHORT_NOTICE_MIN_EVENTS of them. On the real state of 17 Oct 2026 that's 4 of 128 accounts: the two
# misses, @originalstepdance (median 1 day over 3 events, one the same day) and @ladiezluxury_outlet (1.5 over 4). The
# next ones announce 2 days ahead (bilongocolombia, meetinghousebogota, restaurantecasadecitas), which a morning read
# catches; 2 events instead of 3 adds none, and 3 keeps one or two events from deciding. Not bars by default: of the 35
# bars, 19 have events on the site and 2 of those announce under 2 days ahead (most 3 days to weeks). Replayed over the
# next four days: 3 accounts move to 21:00, 4 regular ones from 6:30 to 3:00 (the morning's room), and 21:00 reads 46–47
# of its 48 (43–44 before), the same 333 reads in all.
SHORT_NOTICE_DAYS = 2
SHORT_NOTICE_MIN_EVENTS = 3
SHORT_NOTICE_MISS_DAYS = 30
SHORT_NOTICE_FIRST_READ_HOURS = 12
# Never starved: a sweep before the evening reads a short-notice account once it's this far past its turn (30 h since
# its last read, at the daily 22 h): one the evening sweep missed (Instagram's stop, a sweep that didn't run) is read at
# the next 3:00 (30 h after a 21:00 read), and back at 21:00 the next day.
SHORT_NOTICE_WAIT_HOURS = 8
# Reads for Flash beyond the turn (pipeline.Sweep._upgrade_by_urgency; 17 Oct 2026): after the accounts whose turn it
# is, while Flash can upgrade, Instagram's forecast stop has room and time remains, a sweep also reads the accounts it
# didn't read that hold provisional posts of events not over yet, soonest event first, at most this many a run, only
# to re-read those posts with Flash (not their turn: nothing else of theirs is read, their turn doesn't move). Until
# then only the posts of accounts read in their turn were upgraded: since read-ahead (#189) the 6:30 sweep usually reads
# no account, so its third of Flash went unused while 32 provisional posts waited (events on 18–19 Oct among them).
# Ten reads are ~13% of Instagram's hour at the usual ~1.3% a read, about 12 Flash requests at one or two posts a read.
UPGRADE_READS_PER_RUN = 10
# How deep such a read goes, and a turn's read of an account holding such a post (any read costs Instagram about the
# same, whatever it asks: section 14 of docs/ARCHITECTURE.md): back to the oldest of those posts, counted from the
# account's posts read since it (`processed_at`), plus a margin for posts never recorded; at least a turn's
# POSTS_PER_ACCOUNT and at most this. A provisional post older than the lookback was never fetched again (Level Up's
# congress of 13 Nov and La-33's night of 21 Nov, read on 3–4 Oct, kept a lighter model's reading for good).
UPGRADE_READ_MARGIN_POSTS = 5
UPGRADE_READ_MAX_POSTS = 50
# A provisional post such a read (or a turn's, gone back for it) doesn't return, deleted or deeper than it goes, is
# counted on its record (`upgrade_misses`, in a row); after this many it isn't waited for any more: it keeps its
# lighter reading, and a read that finds it anyway (its turn's, within the lookback) still upgrades it. Until 22 Oct
# 2026 such a post was waited for until its event ended: a reel of @salsaysonoficial, never among its last 16 posts,
# cost a read in each of the 15 sweeps of 17–22 Oct (1–2% of Instagram's hour each).
UPGRADE_MISSES_BEFORE_GIVING_UP = 3
# Flash's second opinion on the triage (pipeline.Sweep._check_triage; the owner, 17 Oct 2026): Flash-Lite's triage
# decides alone whether a post announces an event, and a wrong "no" loses the event for good (Flash never sees it). 119
# posts were ruled out in the week to 17 Oct and nobody knew how many were events. So once the accounts are read,
# before the upgrades and only while Flash can be used as for one (the upgrades' gate: budget left beyond the later
# sweeps' share, time left; paused as busy, the run's one wait for it), Flash extracts up to this many of the posts the
# triage ruled out this run, as fetched (no other Instagram read): accounts that post events first, unproductive ones
# last, the newest first. An event found is stored as any Flash reading and counted (`triage_misses`). Until 22 Oct it
# came after the upgrades, with what they left, and never ran: Flash is used up every quota day (36 of 36) and
# provisional posts always wait (24 that week), so `triage_checked` was 0 in all 15 sweeps of 17–22 Oct. Now a fixed
# share before them (the owner, 22 Oct 2026): one a run, three of Flash's 36 a day, the upgrades take the rest. It
# didn't wait for a busy Flash at first, and Flash was paused as busy at that point in every sweep, so it still never
# ran (0 in the six sweeps of 21–22 Oct); since 22 Oct it waits as the upgrades do (the owner). It's
# there to measure the triage's misses for about two weeks: keep it or drop it then (early Nov 2026), on what it found.
# Off since 12 Nov 2026 (the owner): 39 checks found 1 event in 23 Oct–12 Nov, while 42 upcoming events waited for
# Flash's upgrade (about one a sweep, Google's 503s); its ~5 Flash requests a day go to the upgrades. The code stays:
# the values it ran with (1, and {"06:30": 3}) turn it back on.
TRIAGE_CHECKS_PER_RUN = 0
# More of them in some sweeps (by config.SWEEP_TIMES' clock; the others take TRIAGE_CHECKS_PER_RUN): at 6:30 Flash
# answers, while at 21:00 and 3:00 Google's 503 "overloaded" outlasted the run's wait for it in 4 of the 6 sweeps of
# 27-28 Oct, so the second opinion read 2 posts in two days. Three at 6:30 (the owner, 28 Oct 2026): two more Flash
# requests a day, from the 6:30 sweep's own third. Empty since 12 Nov 2026 (off, above).
TRIAGE_CHECKS_AT: dict[str, int] = {}
# How many of the run's ruled-out posts (with their images) are held for it meanwhile, the likeliest kept.
TRIAGE_CHECKS_HELD = 12
# A health notice when Flash found this many events the triage had ruled out in the last TRIAGE_MISS_RUNS runs (about
# three days): the triage's prompt or model may need a look (docs/ARCHITECTURE.md, 7.1). Silent while the check is off.
TRIAGE_MISSES_NOTICE = 2
TRIAGE_MISS_RUNS = 9
MAX_IMAGES_PER_POST = 10  # monthly schedules often show an event on slide 5 or later; still one request
OCR_MIN_SCORE = 0.6  # pieces of text read with less confidence are left out (stray marks on a photo; ocr.py)
OCR_ROW_OVERLAP = 0.6  # pieces this close (in line heights) to a row's first piece share its row (ocr.group_rows)
# Videos' preview clips (clips.py): when an event's image comes from a video (a reel, or a carousel's video slide),
# a short silent clip of it plays on the site. Made with ffmpeg (on GitHub's runners; locally FFMPEG or the PATH);
# without ffmpeg there are just no clips.
PREVIEWS_DIR = DATA_DIR / "previews"
CLIP_SECONDS = 6
CLIP_WIDTH = 480
CLIP_MAX_DOWNLOAD_MB = 80  # longer videos are skipped
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
HTTP_TIMEOUT_SECONDS = 30
TOKEN_CHECK_RETRY_SECONDS = (15, 45)  # before asking again when Meta doesn't answer the sweep's first call

# ---------- Accounts' stories (story_readers.py, story_turns.py, pipeline/story_night.py) ----------
# Many nights, bars' above all, are announced only in stories, which Meta's API doesn't give (the owner, 22 Dec 2026:
# day 1 of the trial found 7 clear events missing from the site among 240 stories of 135 accounts). Two readers outside
# Meta give them, on free plans only (the owner pays for nothing): RapidAPI first, Apify when it fails, runs out, or
# finds nothing where there usually is something. Unofficial, and with no login or token of ours: either
# can stop working without notice, so losing them only loses the stories. Each is used only with its key set.
RAPIDAPI_STORIES_HOST = "instagram-downloader-scraper-reels-igtv-posts-stories.p.rapidapi.com"
RAPIDAPI_MONTHLY_REQUESTS = 1_000  # the free plan's hard limit; one request an account. Its answers say what's left
RAPIDAPI_AT_ONCE = 4  # requests in parallel: each takes 4 to 13 s (22 Dec 2026)
RAPIDAPI_TIMEOUT_SECONDS = 60
# Before each new try after a "too many requests" that isn't the month's end: over a minute in all, the longest window
# of its limits short of the month. Refused requests don't count for the month (24 Dec 2026).
RAPIDAPI_RETRY_SECONDS = (5, 20, 45)
APIFY_STORIES_ACTOR = "lance_api~instagram-stories-highlights-scraper-api"
APIFY_MONTHLY_USD = 5.0  # the free plan's monthly credit: it stops there, no card on the account
APIFY_USD_PER_ACCOUNT = 0.007  # an account looked at, with stories or not; no charge per run (22 Dec 2026)
APIFY_USD_KEPT = 0.10  # never spent: its count of what's used comes a little late
APIFY_ACCOUNTS_PER_RUN = 20  # about 5 s an account; the free plan takes up to 50
APIFY_TIMEOUT_SECONDS = 280  # its synchronous call ends at 300
# What an account's stored events say of the next one that comes back without it: the styles (Sweep._usual_styles) or
# a bar's place (common.usual_place) that this share of them have, with this many or more to go by. The address and the
# area are written in more ways (a street, the mall it's in): most of those that give one is enough.
USUAL_MIN_EVENTS = 3
USUAL_SHARE = 0.8
USUAL_PLACE_DETAIL_SHARE = 0.6
# The nights (the evening sweep's weekday, Monday 0): the accounts whose stories announce events, on every one of them;
# all the others only on the full one, Thursday, when the weekend is announced. A story lasts 24 hours, so consecutive
# nights leave no gap from Tuesday night to Saturday night. About 910 requests a month with 25 of the first and 110 of
# the others. Whoever a full night didn't reach is looked at on the next one.
STORY_NIGHTS = (2, 3, 4, 5)
STORY_FULL_NIGHT = 3
STORY_NIGHT_HOURS = 5  # from the evening sweep's time: until 2:00, before the 3:00 sweep
STORY_ACTIVE_DAYS = 28  # an account is one of the first while a story of its announced an event in this many days
# When a night's RapidAPI answers are all "nothing" over at least this many accounts, it's the reader that is broken (it
# says the same of an account without stories, a private one and one that doesn't exist).
STORY_EMPTY_NIGHT_ACCOUNTS = 15
STORY_IMAGES_PER_TRIAGE = 8  # an account's stories in one Flash-Lite request, to say which announce an event
STORY_SPLITS_PER_NIGHT = 5  # of those Gemini refuses, asked again story by story: at most 40 requests more
STORY_IMAGE_SIZE = (1080, 1920)
# A story's picture or video comes from Instagram's servers, not from a reader: another try takes time, never a reader's
# request nor one of Gemini's. The readers' links often point at a server inside some internet provider (Naples, Bogotá,
# Kyiv), which may not answer GitHub: on 25 Dec 2026 one refused the same picture for 2.5 minutes.
# Instagram's general server gives the same file with the same signed link (checked, 27 Dec 2026).
INSTAGRAM_FILES_HOST = "scontent.cdninstagram.com"
STORY_DOWNLOAD_TIMEOUT_SECONDS = (10, 15)  # to connect, and without receiving anything
# For the whole file: a server that drips never meets the limit above, and one such file would hold the night (shown by
# a local server, 1 Jan 2027). The slowest account of the first six nights took 41 s with all its files and its look.
STORY_DOWNLOAD_WHOLE_SECONDS = 60
STORY_DOWNLOAD_WAITS = (0, 5)  # seconds before each new try, at the general server
STORY_DOWNLOAD_RETRY_BUDGET_SECONDS = 120  # a night's, for all of them: with Instagram down, the night goes on
# Two flyers whose hashes differ in at most this many bits (of 64) look the same. Never proof alone: a weekly flyer with
# only its date changed differs in 0 (measured, 22 Dec 2026), so it counts only between events of the same day.
SAME_FLYER_BITS = 4
SAME_EVENT_SUSPECTS = 3  # stored events a new one is compared with, at most: one Gemini request each
# When the night's last Gemini request may start isn't a number of its own (a fixed 20 minutes until 1 Jan 2027: on
# 31 Dec they ran out with 38 accounts' stories fetched and never looked at). It comes from who waits for the run
# (story_turns.reading_ends): an owner's request, for REQUEST_WAIT_MINUTES at most (admin.yml's WAIT_MINUTES), and the
# next sweep. Less what comes after the reading, STORIES_CLOSING_MINUTES: the last request, the data PR and its merge
# (the workflow's MERGE_TIMEOUT_MINUTES). tests/test_workflows.py holds these to the workflows' own.
REQUEST_WAIT_MINUTES = 110
STORIES_CLOSING_MINUTES = 30
# A reader's requests may each hang for their whole timeout: with 135 accounts due and one that never answered, the
# night was over before the backup was asked for one (the audit of 23 Dec 2026). After this many failures in a row
# (four at once) it's down tonight; a slow one stops in time for the backup (StoryNight._first_until).
STORY_READER_FAILURES = 8
STORY_RETRY_MARGIN_SECONDS = 60  # of the night, left at least for another try to be worth waiting for a busy model
# A Flash-Lite busy on every attempt is skipped this long that night, not gemini.BUSY_PAUSE_SECONDS: with 15 minutes, a
# replay under Google's overload (23 Dec 2026) lost 12 of 62 accounts, the time being up before the pause. Its 500
# requests a day allow it (Flash's 20 don't).
STORY_LITE_PAUSE_SECONDS = 90
STORY_TRIES_AGAIN = 6  # rounds over the accounts something failed for, at most
STORY_NIGHTS_KEPT = 20  # the latest nights' records in state/stories.json

# ---------- Gemini ----------
# Free-tier limits as shown in AI Studio (aistudio.google.com/rate-limit): update them here if Google changes the
# quotas. The model ids: list them with the API (client.models.list()); one listed may still be refused to this key
# (gemini-2.5-flash: "no longer available to new users", 6 Oct 2026).


@dataclass(frozen=True)
class ModelLimit:
    requests_per_minute: int
    requests_per_day: int


# The free tier's limits per model (AI Studio's rate-limit page, 6 Oct 2026): each model has its own daily quota.
MODEL_LIMITS = {
    "gemini-3.8-flash": ModelLimit(requests_per_minute=5, requests_per_day=20),
    "gemini-3.6-flash": ModelLimit(requests_per_minute=5, requests_per_day=20),
    "gemini-3-flash-preview": ModelLimit(requests_per_minute=5, requests_per_day=20),
    "gemini-3.5-flash-lite": ModelLimit(requests_per_minute=15, requests_per_day=500),
    "gemini-3.1-flash-lite": ModelLimit(requests_per_minute=15, requests_per_day=500),
    # The backups (BACKUP_MODEL_TIMEOUTS), on the sweep's project (21 Nov 2026). Gemma's own limit is 30 a minute,
    # but only 16,000 tokens a minute: an extraction with its images takes about 6,000-7,000, so two a minute.
    "gemini-4-hydrogen": ModelLimit(requests_per_minute=5, requests_per_day=20),
    "gemma-4-26b-a4b-it": ModelLimit(requests_per_minute=2, requests_per_day=14_400),
    "gemma-4-31b-it": ModelLimit(requests_per_minute=2, requests_per_day=14_400),
}
# Lite-only mode (GEMINI_LITE_ONLY=1, a repository variable on CI): Flash-Lite also does extraction, as final
# results, not provisional ones. For when Flash isn't available, e.g. if Google took it out of the free tier.
LITE_ONLY = os.environ.get("GEMINI_LITE_ONLY", "").strip() == "1"
# Each model has its own quota, so each role takes several, in order (the owner, 6 Oct 2026: Flash's 40 a day were
# the binding limit while 3.7 and 3.6 Flash and a second Flash-Lite sat unused). Roles:
LITE_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
TRIAGE_MODELS = LITE_MODELS  # cheap yes/no: does the post announce an event?
# Full details, best quality: Flash of this generation (40 a day; the bake-off's baseline). Lite-only mode:
# Flash-Lite, as final results.
# Not gemini-3.7-flash: deprecated on 9 Oct 2026, its calls are answered by 3.8 Flash (checked: response model_version),
# so in the pool it only spent 3.8's quota under another name, and its own budget of 20 was never real.
# Nor gemini-3.5-flash: deprecated on 9 Oct 2026 the same way, answered by 3.6 Flash (checked: model_version).
FLASH_MODELS = ("gemini-3.8-flash", "gemini-3.6-flash")
EXTRACTION_MODELS = LITE_MODELS if LITE_ONLY else FLASH_MODELS
# Are two flyers of the same day the same event (pipeline/twins.py)? A yes, no or unsure; Flash-Lite got 7 of 7 real
# pairs right (22 Dec 2026). An older Flash after them: at 21:00 Google's 503s are common, and without an answer a
# story's event isn't published.
SAME_EVENT_MODELS = LITE_MODELS if LITE_ONLY else (*LITE_MODELS, "gemini-3-flash-preview")
# When those are out: saved, then upgraded on a later run (none in lite-only mode). An older Flash first (its reads
# weren't compared with this generation's yet: a 6 Oct bake-off met Google's overload), then hydrogen (a backup),
# then Flash-Lite, then Google's Gemma (backups: only once both Flash-Lites are out, before the external providers).
PROVISIONAL_MODELS: tuple[str, ...] = (
    ()
    if LITE_ONLY
    else ("gemini-3-flash-preview", "gemini-4-hydrogen", *LITE_MODELS, "gemma-4-26b-a4b-it", "gemma-4-31b-it")
)
# Backups (the owner, 26 Nov 2026: "used if possible, and if not, not"): models that are often overloaded, used when
# they answer and never in a sweep's way when they don't. Each gets one attempt per post with its own timeout (in
# seconds here), no wait for its per-minute limit; one that fails (busy, a timeout, a refused request, no valid JSON)
# is skipped for the rest of the run, and its failure counts as if it hadn't been tried: the next model goes on as
# before, and a post with every other model out of quota still reaches the external providers. Provisional only.
# gemini-4-hydrogen: a Flash-sized model, 20 a day; on gold (26 Nov) 21 of 22 events in 10 posts, but 45 s a post
# (8-170 s: 8 of 10 under 36 s, 2 over 140 s) and often 503 "high demand": 60 s keeps the quick answers, and one that
# hangs costs a run a minute once. Gemma 4 on Gemini's API (14,400 a day; the same models OpenRouter gives us 50 of):
# 503 "high demand" on every gold post on 21 and 26 Nov.
BACKUP_MODEL_TIMEOUTS = {"gemini-4-hydrogen": 60, "gemma-4-26b-a4b-it": 60, "gemma-4-31b-it": 60}
DAILY_BUDGET_MARGIN = 2  # requests kept unused per model, for manual runs and retries


def _batch_posts(value: str | None) -> int:
    """GEMINI_BATCH_POSTS as a number of posts per request, from 1 (off) to MAX_EXTRACTION_BATCH_POSTS; anything else
    is 1, so a typo can't make the sweep send a dozen posts in one request."""
    text = (value or "").strip()
    return min(int(text), MAX_EXTRACTION_BATCH_POSTS) if text.isdigit() and int(text) > 0 else 1


# Batched extraction (the owner, 9 Oct 2026): Flash's requests per day (20 per model) are the binding limit, not its
# tokens (250,000 a minute, barely used), and each post that announces events takes one. With this over 1, the posts of
# one account that the triage passed in a run are read up to this many per request (pipeline/batches.py, batching.py):
# each post's answer is checked, and any post the answer misses, mixes up with another, finds no event in or can't be
# read is read again alone, never dropped; so is a later post with an event on a day an earlier post of the batch
# announced that the rules wouldn't merge (a flyer's reminder: one by one, Gemini links them; batching.repeats_earlier).
# 1 (the default) is off: one request per post, as before. A repository variable on CI (GEMINI_BATCH_POSTS). Measured
# on the test set with Flash-Lite before switching it on (docs/ARCHITECTURE.md, 7.2).
MAX_EXTRACTION_BATCH_POSTS = 3
EXTRACTION_BATCH_POSTS = _batch_posts(os.environ.get("GEMINI_BATCH_POSTS"))
# A batch's images in all (each post's own: MAX_IMAGES_PER_POST): a post that would take a batch past this goes in the
# next one, so a long carousel isn't read in the same answer as others (a long answer is cut off: MAX_TOKENS).
EXTRACTION_BATCH_MAX_IMAGES = 10
# A post no model gives valid JSON for (gemini.UnreadableAnswerError) is retried on this many runs, then recorded as
# rejected: each run spends Flash's small quota on it.
UNREADABLE_RUNS = 3
# discover (run on your computer) shares the Gemini key with the sweeps, but its usage isn't in theirs: it
# reads what the sweeps used today (sweep-state branch) and leaves them at least this many Flash-Lite requests.
DISCOVERY_LEAVES_FOR_SWEEPS = 250
PACING_MARGIN_SECONDS = 0.5  # added to 60 / requests_per_minute between calls to the same model
GEMINI_TIMEOUT_SECONDS = 120  # one request; a stuck call fails instead of hanging the run
# Said on every client: google-genai 3 moved its default to v1, which lacks some preview models (the backups and
# the older Flash read there), and a 404 takes a model out for the day.
GEMINI_API_VERSION = "v1beta"
QUOTA_TIMEZONE = "America/Los_Angeles"  # Gemini daily quotas reset at midnight Pacific time
# A sweep whose upgrades find Flash only paused as busy waits for the pause to end, once (Sweep._wait_for_flash), if
# this much of its time budget (MAX_RUN_MINUTES) is still left after the wait: for the upgrades themselves.
FLASH_WAIT_MARGIN_SECONDS = 4 * 60

# ---------- External providers (the last resort) ----------
# Models outside Gemini, on OpenAI-compatible chat APIs (external.py), used only for the extraction, when Flash and
# Flash-Lite are both out of today's quota or not available to the key. Never for the triage: with Flash-Lite out
# and Flash out too, the post goes straight to the extraction, which decides alone (Groq's tokens per minute don't
# fit a triage and an extraction of the same post). Their answers are always provisional (re-read with Gemini on a
# later run, as Flash-Lite's are).
# Providers are tried in this order, each only if its key is set. Lite-only mode keeps them as the last resort
# (their reads are then re-read by Flash-Lite). `admin bakeoff` compares the models with Flash, to re-check them
# from time to time: free models come and go without notice. The list stays explicit: nothing switches by itself.


@dataclass(frozen=True)
class ExternalModel:
    name: str
    # Structured output (OpenRouter): `response_format` json_schema (strict) and `provider.require_parameters`, so
    # only providers that honor the schema serve it. Otherwise json_object, with the schema in the prompt. Either way
    # the answer is checked against the Pydantic schema.
    structured: bool = False


@dataclass(frozen=True)
class ExternalProvider:
    name: str  # also the prefix of the model recorded for a post: "groq:qwen/qwen3.8-27b"
    url: str  # its chat/completions endpoint
    key_env: str  # the environment variable with its key: unset, the provider is skipped
    models: tuple[ExternalModel, ...]  # in order of preference
    requests_per_minute: int
    daily_requests: int  # our budget: kept under the provider's free daily limit
    tokens_per_minute: int | None = None  # paced by an estimate of each request's tokens (external.py)
    daily_tokens: int | None = None
    max_images: int | None = None  # per request: the first ones are sent
    # OpenRouter's routing: one request names several models (`models`, at most 3) and OpenRouter tries the next one
    # itself when a model is rate-limited, down or fails. Models of the same output mode go in one request.
    routing: bool = False


EXTERNAL_PROVIDERS = (
    # Groq's free plan (console.groq.com/docs/rate-limits, 2026-10-05): 30 requests/minute and 1,000/day, but only
    # 8,000 tokens/minute and 200,000/day; each image counts as 2,048 input tokens, and a request takes at most 3.
    # Its only vision model: qwen/qwen3.8-27b. JSON mode works with images.
    ExternalProvider(
        name="groq",
        url="https://api.groq.com/openai/v1/chat/completions",
        key_env="GROQ_API_KEY",
        models=(ExternalModel("qwen/qwen3.8-27b"),),
        requests_per_minute=30,
        daily_requests=900,
        tokens_per_minute=8_000,
        daily_tokens=180_000,
        max_images=3,
    ),
    # OpenRouter's free models without credit on the account: 20 requests/minute and 50/day, all free models
    # together. Free models come and go: qwen/qwen3.8-27b:free went paid-only on 2026-10-05 (it answered 404), so
    # check with `admin bakeoff --discover`. Gemma takes only json_object; `openrouter/free` routes to a random free
    # model that takes the schema (strict json_schema with require_parameters): the very last try.
    ExternalProvider(
        name="openrouter",
        url="https://openrouter.ai/api/v1/chat/completions",
        key_env="OPENROUTER_API_KEY",
        models=(
            ExternalModel("google/gemma-4-31b-it:free"),
            ExternalModel("google/gemma-4-26b-a4b-it:free"),
            ExternalModel("openrouter/free", structured=True),
        ),
        requests_per_minute=20,
        daily_requests=40,
        routing=True,
    ),
)
EXTERNAL_TIMEOUT_SECONDS = 60  # one request, then the next model: no retries
EXTERNAL_IMAGE_TOKENS = 2_048  # an image's input tokens, for the token estimate (Groq's count)
EXTERNAL_ANSWER_TOKENS = 800  # an answer's tokens, estimated before the request (the real count replaces it)
# The smallest request the sweep sends to a token-limited provider (an extraction without images: its prompt and
# schema, about 4,200 tokens, and the answer; a test keeps it a floor): a provider with fewer of its daily tokens
# left can't be asked today (ExternalTier.has_budget), so no post downloads its images just to be skipped.
EXTERNAL_MIN_REQUEST_TOKENS = 5_000
# When a provider's per-minute tokens are used, wait for them at most this long; longer, and the post goes on without
# it. A minute: Groq's 8,000 tokens a minute fit one extraction (about 7,250 tokens with one image), so each
# extraction waits for the one before to leave the minute.
EXTERNAL_MAX_WAIT_SECONDS = 60
# The most one post may spend on the last resort, waits included (also never past the run's time budget): Groq's
# wait and request (60 + 60 s), then OpenRouter only if a request (60 s) still fits.
EXTERNAL_MAX_SECONDS_PER_POST = 180
# A model that fails this many times in a run (busy upstream, a 5xx, a timeout, an answer that isn't the schema's
# JSON) is set aside for the rest of the run.
EXTERNAL_FAILURES_TO_QUARANTINE = 2
EXTERNAL_USAGE_FILE = STATE_DIR / "external_usage.json"  # today's use per provider (the day is UTC's)
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"  # `admin bakeoff --discover`: the free models now

# ---------- Flyers ----------
FLYER_MAX_SIZE = (1080, 1350)  # 4:5, Instagram's tallest feed ratio
# 75: measured on all 152 flyers (5 Oct 2026), 15% smaller than 80 with no visible difference in their fine print
# (SSIM 0.990 against 0.995; a side-by-side at 2× zoom showed none). Lower starts to cost text edges for little.
FLYER_WEBP_QUALITY = 75
# The archive's copy: enough to recognize the flyer, about a fifth of its size.
ARCHIVE_FLYER_MAX_SIZE = (480, 600)
ARCHIVE_FLYER_WEBP_QUALITY = 60

# ---------- Pipeline ----------
DEFAULT_LOOKBACK_DAYS = 7
# The most a run may look back (--days, the workflow's `days` input): anyone able to start the workflow
# can't make one run spend the day's quotas on old posts. New accounts get BACKFILL_DAYS on their own.
MAX_LOOKBACK_DAYS = 30
# When the daily sweep starts (Bogotá time, README "What starts the sweep"): all three by cron-job.org
# (SWEEP_TRIGGER), one job each; each must match (GitHub's own schedule isn't used: it never fired here while the
# repository was private, and it starts late or drops runs; the owner, 9 Oct 2026). Other jobs that use the
# Instagram app's hourly quota (discover) keep clear of these times so the sweep finds it free. The morning one was
# 09:00 until 7 Oct 2026: Google's Flash refused 97% of weekday 9:00 requests as busy (the owner). The 3:00 one was
# added on 9 Oct 2026 (the owner): Meta took three times its usual time per read that morning, so the 6:30 sweep reached
# Instagram's hourly limit with 23 accounts left; a third sweep reads a third of the accounts each, and at 3:00 Meta and
# Google are quiet. It's the first of the Gemini quota day, which starts at midnight Pacific: 2:00 Bogotá, or 3:00 sharp
# in the Pacific's winter (November to March), when cron-job.org's call (on the minute) and the job's start (seconds to
# minutes after it) still fall in the new day.
SWEEP_TIMES = ("03:00", "06:30", "21:00")
SWEEP_TRIGGER = "cron-job.org"  # what starts each of them: the health warning for a missed one names it
# The first day each time ran: health.missed_sweeps judges a time only from then (the 3:00 one, added on 9 Oct 2026,
# raised "no sweep at 03:00" that very night, before it had ever been due). A time missing here is judged as far back
# as the history goes.
SWEEP_TIMES_SINCE = {"03:00": "2026-10-10"}
# Flash's few daily requests are shared by every sweep of a Gemini quota day (midnight to midnight Pacific: the 3:00,
# 6:30 and 21:00 sweeps fall in one). A sweep leaves the later ones of that day an equal share each (flash_reserve in
# pipeline/sweep.py): before, the morning's (academies, few posts) could take them all and the evening's (the busy
# organizers and bars) got none (the owner, 6 Oct 2026). A scheduled sweep starting within this margin of a run is
# that run (it started a little early), not a later one. 60 until 9 Oct 2026: a run by hand at 20:05 took the 21:00
# sweep's whole share (the bug-squash pass).
LATER_SWEEP_MARGIN_MINUTES = 30
# A scheduled sweep (SWEEP_TIMES) runs within this long of its time: a run can wait for one before it, and takes up to
# ~45 minutes. The health check's missed sweeps (health.missed_sweeps), the sweep a run belongs to
# (pipeline.sweep.scheduled_sweep) and the status page's (status.sweep_slot) go by it.
SWEEP_WINDOW_HOURS = 3
# A sweep that changed the site's events opens a data PR, which merges itself when the site's `ci` passes (a few
# minutes). The next sweep checks that it landed (health.unpublished_runs): an earlier sweep that changed events and
# ended at least this long before this one started, while the site's data (data/meta.json on its main) is older than
# that sweep's end by more than this too, never reached the site. Within it, its PR may still be merging. Added on 17
# Oct 2026: five data PRs failed their `ci` on 10-12 Oct and stayed open for a week, their events never on the site,
# while every run succeeded and the health checks were green (the wait for an open data PR didn't see them).
DATA_PUBLISH_MARGIN_MINUTES = 60
# A newly added account is swept more deeply until all of these posts have been analyzed
# (it can take a few runs if the daily Gemini budget runs out); then it joins the regular sweep.
BACKFILL_POSTS = 30
BACKFILL_DAYS = 30

# A run stops starting new Gemini work after this long and leaves the rest for the next run, inside the
# sweep step's 35-minute timeout (the job's is 90): the steps after it still save the state and the data. No request
# starts after it (EventExtractor's deadline), so a run ends at most one Gemini request and one pause later (120 s +
# 60 s), and the last resort never starts a request (or a wait) that wouldn't end before it.
MAX_RUN_MINUTES = 30

# Events over several consecutive days (a congress, a festival weekend) have an end_date: at most this many
# days in all. A longer range is dropped as a misreading (normalize.py), and the event keeps its first day.
MAX_EVENT_DAYS = 7
# A workshop series (a finite program on separate, non-consecutive dates, every one of them written in the post: a
# "programa intensivo" on four Sundays) is one event with its `sessions`: from MIN to MAX sessions, the last one at
# most MAX_SERIES_DAYS days in all after the first (4 months). Anything longer is a course: not published.
MIN_SERIES_SESSIONS = 2
MAX_SERIES_SESSIONS = 12
MAX_SERIES_DAYS = 123
# New series are listed for a look in `admin status` (and the admin page) this long after first published.
NEW_SERIES_DAYS = 14

# ---------- Retention ----------
# Events whose last day was more than this many days ago leave the site: archived (storage.archive_events), their
# full flyers and clips deleted (the media repository's history keeps them until it's reset).
EVENT_RETENTION_DAYS = 60
# Records of analyzed posts are forgotten after this many days. Must exceed BACKFILL_DAYS and the lookback:
# older posts are never fetched again, so forgetting them can't cause a second analysis.
PROCESSED_RETENTION_DAYS = 45

# ---------- The admin page's history (changes.py) ----------
# What happened to which event in a run (added, merged, corrected, cancelled...), kept with the run for the admin page's
# "Historial": at most this many per run, the most telling first (changes.KIND_ORDER); the rest are only counted.
RUN_CHANGES_KEPT = 80
# Kept for the latest runs only (a week of sweeps): older records keep their counts, so run_history.json stays small.
CHANGES_KEPT_RUNS = 14
# The admin requests' runs kept (state/admin_runs.json).
ADMIN_RUNS_KEPT = 20

BOGOTA_TZ = ZoneInfo("America/Bogota")


def now_bogota() -> datetime:
    """The current time in Bogotá: dates and "today" are always Bogotá's, wherever the code runs."""
    return datetime.now(BOGOTA_TZ)


def bogota_date(moment: datetime) -> date:
    """The day a moment falls on in Bogotá: Instagram's times are UTC, and a post at 9 p.m. is that day's."""
    return moment.astimezone(BOGOTA_TZ).date()


def optional_env(name: str) -> str | None:
    """An environment variable that may be unset (an optional service's key): None when it's missing or empty."""
    return os.environ.get(name, "").strip() or None


def require_env(name: str) -> str:
    """Return a required environment variable or stop with a clear message."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing environment variable {name}. Set it in {ENV_FILE} or as a GitHub secret.")
    return value
