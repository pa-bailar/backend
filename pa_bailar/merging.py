"""One event, many posts: match a newly extracted event to a stored one and merge them.

Academies often announce the same event several times (a flyer, then a video, then a reminder), and an
organizer and its venue, or two collaborators, may each post it. Those posts must end up as ONE event that
lists all of them in `media`, under the account that posted it first.
"""

from datetime import date

from . import config
from .models import EventDetails, EventMedia, ExtractedEvent, StoredEvent, series_problems
from .normalize import GUESSED_PLACE_DOUBT, GUESSED_STYLES_DOUBT
from .text import fold, folded_words

_DETAIL_FIELDS = list(EventDetails.model_fields)
# Logistics a later post may correct (rescheduled, new prices): the newest post's value wins. Everything
# else keeps the first known value (the flyer's title beats a reminder's caption) and is only filled in
# when missing (a venue "to be confirmed" on the flyer, given later in a reminder).
_UPDATABLE_FIELDS = {"date", "end_date", "weekday", "start_time", "end_time", "prices"}
# What a single day can't change in an event over several days: a post about one of its days (a teacher's
# class, one night, one session of a workshop series) is part of the event, not a new date for it.
_RANGE_FIELDS = {"date", "end_date", "weekday", "start_time", "end_time"}
# An event's first and last day, and a workshop series' sessions, taken together from one post (merge_into).
_DAY_FIELDS = {"date", "end_date", "sessions"}
_EMPTY: tuple[object, ...] = (None, "", [])


# Main post first: flyers (images and carousels), then videos, then stories (a crop of a screenshot, linked to a
# profile rather than a post): a post's flyer is the cover whenever the event has one.
_MEDIA_ORDER = {"VIDEO": 1, "STORY": 2}


def ordered_media(media: list[EventMedia]) -> list[EventMedia]:
    """An event's posts, main post first: flyers (images and carousels) before videos, stories last, and the
    newest first within each, so the latest flyer is the event's cover (a corrected or updated flyer replaces
    the first announcement)."""
    newest_first = sorted(media, key=lambda item: item.published, reverse=True)
    return sorted(newest_first, key=lambda item: _MEDIA_ORDER.get(item.media_type, 0))  # stable: newest first


def _days(event: EventDetails) -> tuple[str, str] | None:
    """The event's first and last day (the same for a one-day event); None without a date."""
    return (event.date, event.end_date or event.date) if event.date else None


def _within(day: str, event: EventDetails) -> bool:
    """Whether the event takes place that day: one of a series' sessions, or a day from its first to its last."""
    if event.sessions:
        return day in event.session_dates
    days = _days(event)
    return days is not None and days[0] <= day <= days[1]


def share_a_day(a: EventDetails, b: EventDetails) -> bool:
    """Whether two events share a day: the same date, a day within an event over several days, or one of a
    workshop series' sessions (the days between them aren't the series')."""
    if a.sessions or b.sessions:
        series, other = (a, b) if a.sessions else (b, a)
        return any(_within(day, other) for day in series.session_dates)
    days_a, days_b = _days(a), _days(b)
    if days_a is None or days_b is None:
        return False
    return days_a[0] <= days_b[1] and days_b[0] <= days_a[1]


def _multi_day(event: EventDetails) -> bool:
    """Over several days: consecutive ones (end_date), or a workshop series' sessions."""
    return bool(event.end_date or event.sessions)


# A congress's or festival's nights are events of their own (the owner, 17 Nov 2026): CASINEA's socials, each
# announced in its own post with its venue, time and door price, were folded into the congress, so the site showed
# one card of workshops and competitions and no socials, and the congress took a social's venue and cover.
_GATHERINGS = {"congress", "festival"}
_NIGHTS = {"social", "party"}


def night_apart(a: EventDetails, b: EventDetails) -> bool:
    """Whether one is a one-day social or party and the other a congress or festival: two events, whatever links them
    (the rules, Gemini's same_as). A post about a congress's teacher or its competition still joins the congress."""
    return any(
        gathering.event_type in _GATHERINGS and night.event_type in _NIGHTS and not _multi_day(night)
        for gathering, night in ((a, b), (b, a))
    )


def _same_series(a: EventDetails, b: EventDetails) -> bool:
    """Two workshop series of one account are the same program when most sessions match (at least half of the
    shorter one's), with the same start time on a session they share when both give one, and the same title or
    distinctive title words in common: two levels of one academy's intensive on the same Sundays ("Nivel 1",
    "Nivel 2") have different times, or a title that tells them apart."""
    shared = sorted(set(a.session_dates) & set(b.session_dates))
    if 2 * len(shared) < min(len(a.session_dates), len(b.session_dates)):
        return False
    times_a = {s.date: s.start_time for s in a.sessions or []}
    times_b = {s.date: s.start_time for s in b.sessions or []}
    if any(times_a[day] and times_b[day] and times_a[day] != times_b[day] for day in shared):
        return False
    return fold(a.title) == fold(b.title) or _share_title(a, b)


def _session_of(series: EventDetails, other: EventDetails) -> bool:
    """A post about one session of a workshop series (a reminder, "sesión 3"): one of its session days, no clash
    in start time with that session, and the same title, a distinctive title word in common, or the same venue
    (both known) at the same start time."""
    day = other.date
    if not day or other.end_date or other.sessions or day not in series.session_dates:
        return False
    session = next(s for s in series.sessions or [] if s.date == day)
    same_time = bool(other.start_time) and other.start_time == session.start_time
    if other.start_time and session.start_time and not same_time:
        return False
    if fold(series.title) == fold(other.title) or title_words(series.title) & title_words(other.title):
        return True
    venues = _key(series.venue), _key(other.venue)
    return all(venues) and venues[0] == venues[1] and same_time


def looks_like_same_event(stored: StoredEvent, account: str, candidate: EventDetails) -> bool:
    """Rule-based fallback when Gemini didn't link the post: same account and a day in common, plus
    - for two one-day events: the same start time, or, when a start time is missing, the same title or one
      title inside the other (_same_title: "Acere" and "Salsoteca DC - Acere");
    - when either lasts several days: the same title, or distinctive title words in common (a festival
      and a post about its teacher), never the start time alone (a festival weekend has several nights);
    - a workshop series and a post about one of its sessions: _session_of; two series: _same_series.
    Never a congress or festival and a night of it (night_apart).
    """
    if stored.account != account or not share_a_day(stored, candidate) or night_apart(stored, candidate):
        return False
    if stored.sessions and candidate.sessions:
        return _same_series(stored, candidate)
    if stored.sessions or candidate.sessions:
        series, other = (stored, candidate) if stored.sessions else (candidate, stored)
        return _session_of(series, other)
    if _multi_day(stored) or _multi_day(candidate):
        return fold(stored.title) == fold(candidate.title) or _share_title(stored, candidate)
    if stored.start_time and candidate.start_time:
        return stored.start_time == candidate.start_time
    return _same_title(stored, candidate)


def _same_title(a: EventDetails, b: EventDetails) -> bool:
    """The same title, or one inside the other: the shorter title's distinctive words all in the longer one, which
    only adds a name around them ("Acere" and "Salsoteca DC - Acere": a venue's series before each night's act; two
    month schedules of @elgocepagano listed every night twice, 5 Oct 2026). Not when the extra words name a kind of
    event ("Social con Juan" and "Masterclass con Juan" are two events), when the titles name different kinds ("Taller
    con Juan": _kinds), nor when both venues are known and differ."""
    if fold(a.title) == fold(b.title):
        return True
    venues = _key(a.venue), _key(b.venue)
    if all(venues) and venues[0] != venues[1]:
        return False
    kinds = _kinds(a.title), _kinds(b.title)
    if all(kinds) and not kinds[0] & kinds[1]:
        return False
    shorter, longer = sorted((title_words(a.title), title_words(b.title)), key=len)
    return bool(shorter) and shorter <= longer and not (longer - shorter) & _EVENT_WORDS


# The kinds of event a title may name, in Spanish and English (folded). "Social con Juan" and "Taller con Juan" the
# same day are two events, a workshop and the night's social; their kind words are common words (below), dropped
# before comparing, so they looked the same (the audit of 7 Oct 2026). A party and a social are one kind: an academy's
# "Fiesta" is its social. A concert too: a band's night ("Fiesta con Zafra" and "Zafra en concierto" at a bar the same
# day, "Fiesta de aniversario" and "Concierto de aniversario": the bug hunt of 7 Oct 2026).
_KIND_WORDS = {
    "night": (
        *("social", "sociales", "fiesta", "fiestas", "party", "rumba", "rumbas", "milonga", "milongas"),
        *("concierto", "conciertos", "recital"),
    ),
    "class": ("taller", "talleres", "clase", "clases", "workshop", "workshops", "masterclass", "master", "curso"),
    "practice": ("practica", "practicas"),
    "competition": ("competencia", "competition", "campeonato", "concurso", "batalla", "battle", "torneo"),
    "show": ("show", "gala", "muestra"),
}
_KIND_OF_WORD = {word: kind for kind, words in _KIND_WORDS.items() for word in words}


def _kinds(title: str) -> set[str]:
    """The kinds of event a title names ("Clase y social con Juan": class and night)."""
    return {_KIND_OF_WORD[word] for word in folded_words(title) if word in _KIND_OF_WORD}


# Words every dance event's title shares: they don't tell two events apart.
# Compared folded (no accents). Place names too: "Bogotá" in a title doesn't name @bogotadanceclub.
_COMMON_WORDS = {
    *("social", "sociales", "clase", "clases", "taller", "talleres", "workshop", "fiesta", "noche", "baile"),
    *("bailes", "evento", "dance", "gran"),
    *("bachata", "salsa", "kizomba", "zouk", "tango", "merengue", "champeta", "cumbia", "urbano", "urbana"),
    *("sensual", "dominicana", "calena"),
    *("los", "las", "del", "con", "por", "para", "una", "uno", "the", "and", "nuestro", "nuestra", "este", "esta"),
    *("bogota", "colombia", "cali", "medellin"),
}
# Kinds and occasions of events: within one account "Aniversario" names its anniversary, but across accounts
# two "Halloween Party" or "Festival … 2026" titles are as likely two events as one.
_EVENT_WORDS = {
    *("congress", "congreso", "festival", "fest", "party", "parties", "fiestas", "halloween", "navidad"),
    *("navideno", "navidena", "aniversario", "anniversary", "internacional", "international", "edicion"),
    *("edition", "tour", "night", "nights", "noches", "workshops", "master", "masterclass", "masterclasses"),
    *("intensivo", "intensive", "bootcamp", "competencia", "competition", "campeonato", "championship"),
    *("concurso", "batalla", "battle", "encuentro", "gala", "show", "especial", "special", "weekend"),
    *("cumpleanos", "fin", "ano", "nuevo", "clausura", "lanzamiento", "inauguracion", "retiro"),
}


def _key(text: str | None) -> str:
    """Letters and digits only, folded: 'Distrito Social' → 'distritosocial', '@ludance.studios' → 'ludancestudios'."""
    return "".join(char for char in fold(text) if char.isalnum())


def title_words(title: str, across_accounts: bool = False) -> set[str]:
    """A title's distinctive words: no common words, nothing with a digit (years, "100%", "5to"), and across
    accounts no kind of event either (`_EVENT_WORDS`)."""
    words = folded_words(title)
    ignored = _COMMON_WORDS | _EVENT_WORDS if across_accounts else _COMMON_WORDS
    return {word for word in words if len(word) >= 3 and word not in ignored and not any(c.isdigit() for c in word)}


def _share_title(a: EventDetails, b: EventDetails, across_accounts: bool = False) -> bool:
    """Two or more distinctive title words in common, most of the shorter title's ("Level Up … Fusion Congress")."""
    words_a, words_b = title_words(a.title, across_accounts), title_words(b.title, across_accounts)
    shared = words_a & words_b
    return len(shared) >= 2 and len(shared) / (min(len(words_a), len(words_b)) or 1) >= 0.6


def _names_account(event: EventDetails, account: str) -> bool:
    """Whether the event names this account: its organizer, venue or contact is the account (or the account's
    name starts with it, 'Bachatamanía' for @bachatamania_bogota), or its title does (_title_names)."""
    handle = _key(account)
    names = [_key(event.organizer), _key(event.venue), _key(event.contact)]
    if any(len(name) >= 5 and (handle.startswith(name) or name.startswith(handle)) for name in names):
        return True
    return _title_names(event, account)


def _title_names(event: EventDetails, account: str) -> bool:
    """Whether the event's title names this account, in one word or in two or three in a row ("DJ set Salsa Culto"
    names @salsaculto: @elgocepagano's calendar, 7 Oct 2026)."""
    handle = _key(account)
    words = title_words(event.title, across_accounts=True)
    if any(len(word) >= 5 and handle.startswith(_key(word)) for word in words):
        return True
    every = folded_words(event.title)
    runs = {"".join(every[start:end]) for start in range(len(every)) for end in range(start + 2, start + 4)}
    return any(len(run) >= 8 and handle.startswith(run) for run in runs)


def looks_like_shared_event(stored: StoredEvent, account: str, candidate: EventDetails) -> bool:
    """Rule-based match across accounts (an organizer and its venue, or two collaborators, each posting the
    flyer): a day in common, no clash in start time (compared between one-day events only) or venue, and one of
      - one event names the other's account, plus the same start time or a title word in common; or, when a
        title names it, the same venue for one-day events (a venue's calendar listing an organizer's night). Being
        held at the other account's venue names it too, but isn't enough with the venue alone: an academy's
        afternoon workshop at a bar isn't the bar's night (review, 7 Oct 2026);
      - the same venue (both known), plus the same start time and a title word in common, or two or more
        distinctive title words in common, kinds of events aside ("Level Up … Fusion Congress"), or counting
        them as long as one word in common isn't one ("Tour de la Salsa — Capítulo 001" and "Primer capítulo del
        Tour de la Salsa", the second without a time: 7 Oct 2026).
    Titles alone never merge two accounts' events: "Halloween Party" or "Festival … 2026" may be two events. Nor
    does anything merge a congress or festival and a night of it (night_apart).
    """
    if stored.account == account or not share_a_day(stored, candidate) or night_apart(stored, candidate):
        return False
    one_day = not _multi_day(stored) and not _multi_day(candidate)
    if one_day and stored.start_time and candidate.start_time and stored.start_time != candidate.start_time:
        return False
    venues = _key(stored.venue), _key(candidate.venue)
    if all(venues) and venues[0] not in venues[1] and venues[1] not in venues[0]:
        return False
    same_time = one_day and bool(stored.start_time) and stored.start_time == candidate.start_time
    # With an account named or the same venue and time, any title word in common will do ("Halloween").
    shared = title_words(stored.title) & title_words(candidate.title)
    if _names_account(stored, account) or _names_account(candidate, stored.account):
        titled = _title_names(stored, account) or _title_names(candidate, stored.account)
        return same_time or bool(shared) or (one_day and all(venues) and titled)
    if not all(venues):  # without the same venue, titles alone don't tie two accounts' posts together
        return False
    if same_time and shared:
        return True
    return _share_title(stored, candidate, across_accounts=True) or (
        _share_title(stored, candidate) and bool(shared - _EVENT_WORDS)
    )


def listed_twice(event: EventDetails, other: EventDetails) -> bool:
    """Whether a reading of one post gives the same event twice: the same title, days, times and venue (a flyer's two
    slides). Events of one post are never merged afterwards (find_existing), so both would stay: "Los Melódicos" of 19
    Dec 2026 was on the site twice for two days."""
    return (
        fold(event.title) == fold(other.title)
        and (event.date, event.end_date, event.sessions) == (other.date, other.end_date, other.sessions)
        and (event.start_time, event.end_time) == (other.start_time, other.end_time)
        and fold(event.venue or "") == fold(other.venue or "")
        and fold(event.address or "") == fold(other.address or "")
    )


def find_existing(
    events: list[StoredEvent],
    account: str,
    candidate: ExtractedEvent,
    post_id: str,
    announced: frozenset[str] | set[str] = frozenset(),
) -> StoredEvent | None:
    """The stored event this extracted one refers to, if any. Gemini's `same_as` wins over the rules when the two
    share a day (refused_link); the same account's events come before other accounts' (no Gemini request: Gemini
    only sees this account's).

    A post read again (an upgrade, "Volver a leer") is the event it announced before (`announced`) on its day when
    the rules don't see it, if there's one such event: Flash-Lite read the doors (18:00) and Flash the show (23:00),
    and the re-read made a second event, which then took over with a new id (review, 7 Oct 2026).

    Events that already contain `post_id` are never matched: two events announced in the same post
    are different events, even if they share a date and time. Nor is a congress or festival and a night of it
    (night_apart), even linked by Gemini.
    """
    others = [e for e in events if all(m.post_id != post_id for m in e.media)]
    linked = _linked(others, account, candidate)
    if linked and share_a_day(linked, candidate) and not night_apart(linked, candidate):
        return linked
    same_account = next((e for e in others if looks_like_same_event(e, account, candidate)), None)
    if same_account:
        return same_account
    before = [
        e
        for e in others
        if e.id in announced and e.account == account and share_a_day(e, candidate) and not night_apart(e, candidate)
    ]
    if len(before) == 1:
        return before[0]
    return next((e for e in others if looks_like_shared_event(e, account, candidate)), None)


def _linked(events: list[StoredEvent], account: str, candidate: ExtractedEvent) -> StoredEvent | None:
    """The event of this account Gemini linked the candidate to (`same_as`), if it's among `events`."""
    if not candidate.same_as:
        return None
    return next((e for e in events if e.id == candidate.same_as and e.account == account), None)


def known_by_title(events: list[StoredEvent], account: str, title: str, day: str) -> StoredEvent | None:
    """The account's stored event of that day with this title, near enough (_same_words): what a quick look at a story
    gives is enough to know it's on the site already."""
    for event in events:
        if event.account != account or not _within(day, event):
            continue
        if _same_words(event.title, title) if _multi_day(event) else _same_words(event.title, title, contained=True):
            return event
    return None


def _same_words(stored: str, title: str, contained: bool = False) -> bool:
    """The same title, or most of its distinctive words (`contained`: all of the shorter one's), no other kind of event
    named in it."""
    if fold(stored) == fold(title):
        return True
    kinds = _kinds(stored), _kinds(title)
    if all(kinds) and not kinds[0] & kinds[1]:
        return False
    shorter, longer = sorted((title_words(stored), title_words(title)), key=len)
    if not shorter or (longer - shorter) & _EVENT_WORDS:
        return False
    shared = shorter & longer
    return shared == shorter if contained else len(shared) >= 2 and len(shared) / len(shorter) >= 0.6


def announced_only_in_stories(event: StoredEvent) -> bool:
    return all(item.media_type == "STORY" for item in event.media)


def same_night_suspects(
    events: list[StoredEvent], account: str, candidate: EventDetails, post_id: str, from_story: bool
) -> list[StoredEvent]:
    """Stored events a new one may repeat although the rules don't say so, when a story is one of the two (the owner,
    22 Dec 2026: an event announced in a story and later in a post must not show twice): a day in common, and the same
    account, the same venue, or one naming the other's account. pipeline/twins.py settles each by its flyer. Between two
    posts of an account Gemini's same_as does it already (the prompt lists what the account announced); a story's event
    often has another title ("Aires de Navidad" and "Fiesta de Navidad con Punto Baré") or no time.
    Never a congress and a night of it (night_apart), nor an event this same post announces. The same account's
    first."""

    def related(event: StoredEvent) -> bool:
        if event.account == account:
            return True
        venues = _key(event.venue), _key(candidate.venue)
        if all(venues):
            return venues[0] in venues[1] or venues[1] in venues[0]
        return _names_account(event, account) or _names_account(candidate, event.account)

    found = [
        event
        for event in events
        if (from_story or any(item.media_type == "STORY" for item in event.media))
        and all(item.post_id != post_id for item in event.media)
        and share_a_day(event, candidate)
        and not night_apart(event, candidate)
        and related(event)
    ]
    return sorted(found, key=lambda event: event.account != account)[: config.SAME_EVENT_SUSPECTS]


def refused_link(
    events: list[StoredEvent], account: str, candidate: ExtractedEvent, post_id: str
) -> StoredEvent | None:
    """The known event Gemini linked the candidate to when they share no day: never merged (a post about something
    else that mentions the event in passing would move it, and a series could lose its sessions), so the candidate
    goes through the rules like any other, and may be a reschedule worth a look."""
    others = [e for e in events if all(m.post_id != post_id for m in e.media)]
    linked = _linked(others, account, candidate)
    return linked if linked and not share_a_day(linked, candidate) else None


def already_stored(events: list[StoredEvent], account: str, candidate: ExtractedEvent, post_id: str) -> bool:
    """Whether an extracted event is one already stored: one this post announced before (read again, a day in
    common) or another post's (find_existing). A past event is published only then (Sweep._discard_reasons)."""
    own = any(any(m.post_id == post_id for m in e.media) and share_a_day(e, candidate) for e in events)
    return own or find_existing(events, account, candidate, post_id) is not None


def matches_hidden(hidden: StoredEvent, account: str, candidate: ExtractedEvent, post_id: str) -> bool:
    """Whether an extracted event is one taken off the site by hand (models.HiddenEvent): read again from one of
    its posts (the same event by the same-account rules: a post can announce several events on one day, a workshop
    at 16:00 and a social at 21:00, and hiding one keeps the other), linked to it by Gemini (with a day in common),
    or the same event by the merging rules (a later reminder of it, another account's post of it). Anything else is
    a new event, even from the same account."""
    same_post = post_id in {media.post_id for media in hidden.media} and share_a_day(hidden, candidate)
    if same_post and (
        looks_like_same_event(hidden, hidden.account, candidate) or fold(hidden.title) == fold(candidate.title)
    ):
        return True
    linked = candidate.same_as == hidden.id and hidden.account == account
    if linked and share_a_day(hidden, candidate) and not night_apart(hidden, candidate):
        return True
    return looks_like_same_event(hidden, account, candidate) or looks_like_shared_event(hidden, account, candidate)


def merge_into(
    stored: StoredEvent,
    candidate: EventDetails,
    media: EventMedia,
    correcting: bool = False,
    only_missing: bool = False,
) -> StoredEvent:
    """Add a post to an existing event: fill in what it was missing, and take dates, times and prices from
    the post if it's the newest one announcing the event (an older post re-analyzed never overrides). A post
    about one day of an event over several days (no range of its own, a day within the event's) leaves its
    days and times as they are.

    The first and last day go together: the newest post's days replace both (one day, as posted, drops the
    old last day), and an older post only gives a missing last day to an event that starts the same day. Styles the
    safeguards guessed are replaced by the ones a model read (_styles_and_doubts), and so is a deduced place (_place).

    `correcting`: Flash re-reading a post of an event that only lighter models read so far (Sweep._add_event): what
    it read replaces what they did, title included, as if it were the newest post.

    `only_missing`: a story joining an event a post announces (Sweep._add_event): it's usually newer, but it shows less
    and a lighter model may have read it, so it only fills in what's missing, never changes the day, the time or a
    price."""
    others = [m for m in stored.media if m.post_id != media.post_id]
    is_newest = correcting or (not only_missing and all(media.published >= other.published for other in others))
    one_of_its_days = _multi_day(stored) and not _multi_day(candidate) and share_a_day(stored, candidate)
    updates: dict[str, object] = {}
    for field in _DETAIL_FIELDS:
        current, new = getattr(stored, field), getattr(candidate, field)
        if field in _DAY_FIELDS or new in _EMPTY or (one_of_its_days and field in _RANGE_FIELDS):
            continue
        if only_missing and field == "doubts":  # "sin hora", of a story whose event has its time in the post
            continue
        updatable = correcting or field in _UPDATABLE_FIELDS
        if current in _EMPTY or (is_newest and updatable and new != current):
            updates[field] = new
    if candidate.date and not one_of_its_days and not (only_missing and stored.date):
        if is_newest or not stored.date:
            updates |= {"date": candidate.date, "end_date": candidate.end_date, "sessions": candidate.sessions}
        elif _completes_series(stored, candidate):
            first = (candidate.sessions or [])[0]
            updates |= {
                **{field: getattr(candidate, field) for field in ("date", "end_date", "sessions", "weekday")},
                "start_time": first.start_time or stored.start_time,
                "end_time": first.end_time or stored.end_time,
            }
        elif not stored.end_date and candidate.end_date and not candidate.sessions and candidate.date == stored.date:
            updates["end_date"] = candidate.end_date
    updates |= _place(stored, candidate, updates)
    updates |= _styles_and_doubts(stored, candidate, updates)
    updates["media"] = ordered_media([*others, media])
    merged = stored.model_copy(update=updates)
    if not _valid_range(merged):  # a new date the old last day doesn't fit (rescheduled): one day, as posted
        merged.end_date, merged.sessions = None, None
    return merged


def _place(stored: EventDetails, candidate: EventDetails, updates: dict[str, object]) -> dict[str, object]:
    """The place deduced from a bar's other events (GUESSED_PLACE_DOUBT) gives way, whole, to one a model read, and
    never fills in part of one; the doubt stays only while the event's place is the deduced one."""
    fields = ("venue", "address", "area")
    deduced = GUESSED_PLACE_DOUBT in stored.doubts
    candidate_deduced = GUESSED_PLACE_DOUBT in candidate.doubts
    place: dict[str, object] = {}
    if deduced and not candidate_deduced and (candidate.venue or candidate.address):
        same = bool(candidate.venue) and _key(candidate.venue) == _key(stored.venue)  # read now: its address stays
        place = {field: getattr(candidate, field) or (getattr(stored, field) if same else None) for field in fields}
        deduced = False
    elif candidate_deduced and (stored.venue or stored.address):
        place = {field: getattr(stored, field) for field in fields}
    elif candidate_deduced:
        deduced = True
    current = updates.get("doubts", stored.doubts)
    doubts = [doubt for doubt in current if doubt != GUESSED_PLACE_DOUBT] if isinstance(current, list) else []
    return place | {"doubts": [*doubts, GUESSED_PLACE_DOUBT] if deduced else doubts}


def _styles_and_doubts(stored: EventDetails, candidate: EventDetails, updates: dict[str, object]) -> dict[str, object]:
    """Styles the safeguards guessed (GUESSED_STYLES_DOUBT) give way to styles a model read in the new post; the
    doubt stays only while the event's styles are guessed ones."""
    stored_guessed = GUESSED_STYLES_DOUBT in stored.doubts
    candidate_guessed = GUESSED_STYLES_DOUBT in candidate.doubts
    styles: dict[str, object] = {}
    if stored_guessed and candidate.styles and not candidate_guessed:
        styles["styles"] = candidate.styles
    guessed = candidate_guessed if "styles" in updates or styles else stored_guessed
    current = updates.get("doubts", stored.doubts)
    doubts = [doubt for doubt in current if doubt != GUESSED_STYLES_DOUBT] if isinstance(current, list) else []
    return styles | {"doubts": [*doubts, GUESSED_STYLES_DOUBT] if guessed else doubts}


def _completes_series(stored: EventDetails, candidate: EventDetails) -> bool:
    """An older post with a whole workshop series (the program's flyer) for an event stored from a post about one
    of its sessions: the event becomes the series."""
    return (
        bool(candidate.sessions)
        and not stored.sessions
        and not stored.end_date
        and _within(stored.date or "", candidate)
    )


def _valid_range(event: EventDetails) -> bool:
    """No end_date, or one after the first day and within MAX_EVENT_DAYS of it (normalize.parse_end_date); a
    workshop series: its sessions follow the rules (models.series_problems)."""
    if event.sessions:
        return not series_problems(event)
    if not event.end_date:
        return True
    if not event.date:
        return False
    days = (date.fromisoformat(event.end_date) - date.fromisoformat(event.date)).days + 1
    return 1 < days <= config.MAX_EVENT_DAYS


def _richness(event: StoredEvent) -> tuple[int, int]:
    """How much an event says: its details filled in, then its title's length (the fuller one is kept)."""
    filled = sum(1 for field in _DETAIL_FIELDS if getattr(event, field) not in _EMPTY)
    return filled, len(event.title)


def merge_duplicates(events: list[StoredEvent]) -> tuple[list[StoredEvent], list[tuple[str, str]]]:
    """Stored events of one account that the rules say are one (looks_like_same_event), merged: the fuller one is
    kept and takes the other's posts (merge_into). Every run does this on load, so a duplicate the rules let through
    once (or one made before a rule improved) is repaired on the next run. Two events that share a post are never
    merged (one post announcing two events). Returns the events and (kept id, dropped id) pairs."""
    result: list[StoredEvent] = []
    merged: list[tuple[str, str]] = []
    for event in events:
        posts = {m.post_id for m in event.media}
        twin = next(
            (
                kept
                for kept in result
                if not posts & {m.post_id for m in kept.media} and looks_like_same_event(kept, event.account, event)
            ),
            None,
        )
        if twin is None:
            result.append(event)
            continue
        keep, drop = (twin, event) if _richness(twin) >= _richness(event) else (event, twin)
        for item in drop.media:
            keep = merge_into(keep, drop, item)
        result[result.index(twin)] = keep
        merged.append((keep.id, drop.id))
    return result, merged


def detach_post(events: list[StoredEvent], post_id: str) -> list[StoredEvent]:
    """Remove a post from every event (used before re-analyzing it). Events left without posts disappear."""
    result = []
    for event in events:
        remaining = [m for m in event.media if m.post_id != post_id]
        if remaining:
            result.append(
                event if len(remaining) == len(event.media) else event.model_copy(update={"media": remaining})
            )
    return result
