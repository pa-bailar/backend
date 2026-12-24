"""Read and write data/events.json, the processed-posts state, the accounts list and flyer images.

Every load and save goes through the Pydantic models, so a malformed file is never written.
"""

import hashlib
import io
import json
from pathlib import Path
from typing import Any

from PIL import Image
from pydantic import TypeAdapter

from . import config
from .account_options import AccountOptions, parse_line
from .merging import ordered_media
from .models import AccountState, GeminiUsage, HiddenEvent, ProcessedPost, StoredEvent, StoriesState

_events_adapter = TypeAdapter(list[StoredEvent])
_processed_adapter = TypeAdapter(dict[str, ProcessedPost])
_accounts_adapter = TypeAdapter(dict[str, AccountState])
_hidden_adapter = TypeAdapter(dict[str, HiddenEvent])


def read_json(path: Path, default: Any) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def write_json(path: Path, data: Any) -> None:
    """Write atomically: a crash mid-write leaves the previous file intact instead of a truncated one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Always LF line endings so files are identical on Windows and on the Linux CI runner.
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(path)


# ---------- events ----------


def load_events() -> list[StoredEvent]:
    return _events_adapter.validate_python(read_json(config.EVENTS_FILE, []))


def save_events(events: list[StoredEvent]) -> None:
    """Events by date and time; each event's posts in their order (merging.ordered_media), so every
    event follows it, including events stored before the order last changed."""
    ordered = [
        event.model_copy(update={"media": ordered_media(event.media)})
        for event in sorted(events, key=lambda event: (event.date or "9999", event.start_time or ""))
    ]
    write_json(config.EVENTS_FILE, _events_adapter.dump_python(ordered, mode="json"))


# ---------- run metadata ----------

SCHEMA_VERSION = 1  # bump on breaking changes to events.json


def save_meta(stats: dict[str, Any]) -> None:
    """data/meta.json: when the data was last refreshed (shown on the site), every account swept (the site's
    list of sources, including those without upcoming events) and what the run did."""
    meta = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": config.now_bogota().isoformat(timespec="seconds"),
        "accounts": sorted(read_accounts()),
        "stats": stats,
    }
    write_json(config.META_FILE, meta)


def published_at() -> str | None:
    """When the site's data was published: data/meta.json's `generated_at` (Bogotá time), read before a sweep rewrites
    it, so the site's main as the workflow checked it out. None without one."""
    value = read_json(config.META_FILE, {}).get("generated_at")
    return value if isinstance(value, str) else None


def data_fingerprint() -> str:
    """A hash of what a data PR carries: data/events.json and the archive's records. The workflow opens one when they
    changed (meta.json alone doesn't count, and the images live in their own repository), so a run changed the site's
    data when this differs from before it."""
    digest = hashlib.sha256()
    for path in [config.EVENTS_FILE, *sorted(config.ARCHIVE_DIR.glob("*.json"))]:
        digest.update(path.name.encode() + b"\0")
        digest.update(path.read_bytes() if path.exists() else b"")
    return digest.hexdigest()


# ---------- processed posts ----------


def load_processed_posts() -> dict[str, ProcessedPost]:
    return _processed_adapter.validate_python(read_json(config.PROCESSED_POSTS_FILE, {}))


def save_processed_posts(processed: dict[str, ProcessedPost]) -> None:
    write_json(config.PROCESSED_POSTS_FILE, _processed_adapter.dump_python(processed, mode="json"))


# ---------- events hidden by hand ----------


def load_hidden_events() -> dict[str, HiddenEvent]:
    return _hidden_adapter.validate_python(read_json(config.HIDDEN_EVENTS_FILE, {}))


def save_hidden_events(hidden: dict[str, HiddenEvent]) -> None:
    write_json(config.HIDDEN_EVENTS_FILE, _hidden_adapter.dump_python(hidden, mode="json"))


# ---------- accounts' stories ----------


def load_stories_state() -> StoriesState:
    return StoriesState.model_validate(read_json(config.STORIES_FILE, {}))


def save_stories_state(state: StoriesState) -> None:
    write_json(config.STORIES_FILE, state.model_dump())


# ---------- account state (backfill) ----------


def load_account_state() -> dict[str, AccountState]:
    return _accounts_adapter.validate_python(read_json(config.ACCOUNT_STATE_FILE, {}))


def save_account_state(accounts: dict[str, AccountState]) -> None:
    write_json(config.ACCOUNT_STATE_FILE, _accounts_adapter.dump_python(accounts, mode="json"))


# ---------- Gemini usage (requests per model on the current quota day) ----------


def load_gemini_usage() -> GeminiUsage:
    return GeminiUsage.model_validate(read_json(config.GEMINI_USAGE_FILE, {}))


def save_gemini_usage(usage: GeminiUsage) -> None:
    write_json(config.GEMINI_USAGE_FILE, usage.model_dump())


# ---------- External providers' usage (per provider on the current UTC day: external.py) ----------


def load_external_usage() -> dict[str, Any]:
    usage: dict[str, Any] = read_json(config.EXTERNAL_USAGE_FILE, {})
    return usage


def save_external_usage(usage: dict[str, Any]) -> None:
    write_json(config.EXTERNAL_USAGE_FILE, usage)


# ---------- accounts ----------


def read_accounts() -> list[str]:
    """Usernames from accounts.txt: one per line, '@' optional, '#' starts a comment."""
    return list(read_account_options())


def read_account_options() -> dict[str, AccountOptions]:
    """Each account in accounts.txt with what its line says besides the name (`bar`, `solo:…`: account_options)."""
    lines = config.ACCOUNTS_FILE.read_text(encoding="utf-8-sig").splitlines()
    return dict(parsed for line in lines if (parsed := parse_line(line)))


ADDED_BY_ADMIN = "# Added with the admin tools (admin add-account, sweep --post)"
_ADDED_BY_ADMIN_BEFORE = "# Added with the admin tools (admin add-account, add-post)"  # renamed when found


def add_account(account: str) -> bool:
    """Add an account to accounts.txt, in the admin tools' section (created before the commented-out notes at
    the end, if needed). False if it's already swept."""
    if account in read_accounts():
        return False
    lines = config.ACCOUNTS_FILE.read_text(encoding="utf-8").splitlines()
    lines = [ADDED_BY_ADMIN if line == _ADDED_BY_ADMIN_BEFORE else line for line in lines]
    if ADDED_BY_ADMIN in lines:
        at = lines.index(ADDED_BY_ADMIN) + 1
        while at < len(lines) and lines[at].strip() and not lines[at].startswith("#"):
            at += 1  # after the section's last account
        lines.insert(at, account)
    else:
        # Before the first "# ----" separator (the notes that aren't swept), or at the end.
        at = next((i for i, line in enumerate(lines) if line.startswith("# ----")), len(lines))
        while at > 0 and not lines[at - 1].strip():
            at -= 1
        lines[at:at] = ["", ADDED_BY_ADMIN, account]
    config.ACCOUNTS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return True


# ---------- flyers ----------


def save_flyer(image_bytes: bytes, name: str) -> str:
    """Save a compressed WebP copy (Instagram image links expire). Returns the path relative to data/."""
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    config.FLYERS_DIR.mkdir(parents=True, exist_ok=True)
    image.thumbnail(config.FLYER_MAX_SIZE)
    path = config.FLYERS_DIR / f"{name}.webp"
    image.save(path, "WEBP", quality=config.FLYER_WEBP_QUALITY)
    return path.relative_to(config.DATA_DIR).as_posix()


def archive_events(events: list[StoredEvent]) -> int:
    """Keep past events instead of deleting them (the owner, 5 Oct 2026: "it could be useful later"). Each record
    goes to archive/<year of its last day>.json (in the site repository, read by no page), with a small copy of
    each flyer in archive/flyers/ (in the media repository); the clips go. An event archived again (a later run)
    replaces its record. Returns how many were archived."""
    by_year: dict[str, list[StoredEvent]] = {}
    for event in events:
        media = [item.model_copy(update={"flyer": _archive_flyer(item.flyer), "preview": None}) for item in event.media]
        year = (event.last_day or event.date or "0000")[:4]
        by_year.setdefault(year, []).append(event.model_copy(update={"media": media}))
    for year, archived in by_year.items():
        path = config.ARCHIVE_DIR / f"{year}.json"
        known = {event.id: event for event in _events_adapter.validate_python(read_json(path, []))}
        known |= {event.id: event for event in archived}
        ordered = sorted(known.values(), key=lambda event: (event.date or "", event.start_time or "", event.id))
        write_json(path, _events_adapter.dump_python(ordered, mode="json"))
    return len(events)


def load_archived_events() -> list[StoredEvent]:
    """Every archived event, of every year: what an account's past ones say of it (Sweep._usual_styles)."""
    return [
        event
        for path in sorted(config.ARCHIVE_DIR.glob("*.json"))
        for event in _events_adapter.validate_python(read_json(path, []))
    ]


def _archive_flyer(flyer: str | None) -> str | None:
    """The archive's small copy of a flyer (made once), as a path relative to data/. None without the flyer file or
    when it can't be read: the record is archived all the same, and one bad file never stops the run's clean-up."""
    if not flyer:
        return None
    target = config.ARCHIVE_FLYERS_DIR / Path(flyer).name
    if not target.exists():
        source = config.DATA_DIR / flyer
        if not source.exists():
            return None
        try:
            image = Image.open(source).convert("RGB")
        except OSError:  # PIL's UnidentifiedImageError too
            return None
        image.thumbnail(config.ARCHIVE_FLYER_MAX_SIZE)
        target.parent.mkdir(parents=True, exist_ok=True)
        image.save(target, "WEBP", quality=config.ARCHIVE_FLYER_WEBP_QUALITY)
    return target.relative_to(config.DATA_DIR).as_posix()


def remove_unused_flyers(events: list[StoredEvent]) -> int:
    """Delete flyer and clip files no event points to. Returns how many were deleted."""
    used = {path for event in events for media in event.media for path in (media.flyer, media.preview) if path}
    files = [*config.FLYERS_DIR.glob("*.webp"), *config.PREVIEWS_DIR.glob("*.mp4")]
    unused = [path for path in files if path.relative_to(config.DATA_DIR).as_posix() not in used]
    for path in unused:
        path.unlink()
    return len(unused)
