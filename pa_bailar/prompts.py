"""The prompts sent to Gemini: what counts as an event, how to classify and extract it.

Kept apart from the code that calls Gemini, so wording can be tuned without touching the logic.
"""

from .models import STYLES

_POST_CONTEXT = """Instagram account: @{account}
Post published: {published} (Bogotá time)
Today: {today}

Caption:
\"\"\"{caption}\"\"\"{account_rules}"""

# Added to the post's context only for the accounts accounts.txt marks (account_options): every other account's
# prompt stays as it is. Strict on purpose: a bar posts its regular nights all the time, and each post read
# spends quota.
BAR_RULES = """

This account is a BAR or club, open every week. Its regular nights are NOT events: the nights it holds every week
or most weeks ("viernes de salsa", "noche de…" with its resident DJs, "todos los jueves", "este sábado rumba",
"hoy abrimos"), happy hours, menus and drink offers. Only a special one-time occasion counts: a live band or
orchestra, a guest artist or DJ announced by name as the night's draw, the bar's anniversary, a holiday party
(Halloween, Navidad, Año Nuevo…), a workshop or class with a guest teacher, a competition or a show. A live band,
orchestra or guest artist named for a specific date IS special, even if the bar has live music most weeks: never
is_recurring. When unsure whether a night is special, it isn't. Its nights are a "party" (type), not a "social",
unless the post announces a dancers' social; a live band or orchestra's night is a "concert"."""

FOCUS_RULES = """

Only events for dancing {styles} count for this account: the music or the class is mainly {styles}. Its other
nights (reggaeton, electronic, crossover, rock, pop…) don't."""


def account_rules(bar: bool, focus: tuple[str, ...]) -> str:
    """The prompts' extra rules for an account accounts.txt marks as a bar or limits to some styles ("" otherwise)."""
    rules = BAR_RULES if bar else ""
    if focus:
        rules += FOCUS_RULES.format(styles=" or ".join(focus))
    return rules


_EVENT_DEFINITION = """An event is a single DANCE occasion on a specific date that anyone can attend. An event over
several consecutive days (a congress, a festival weekend, an intensive "del 7 al 11", "10, 11 y 12 de octubre")
is ONE event, from its first to its last day.

What counts:
- socials and parties: "social", "noche de salsa/bachata", "rumba", "fiesta", "previa", anniversaries
  ("aniversario"), Halloween or holiday parties; concerts and live bands for social or partner dancing (a
  salsa orchestra, a bachata or merengue band, son, timba, kizomba, tango, champeta…); dance congresses
  and festivals; competitions and battles ("concurso", "batalla"); shows and galas;
- one-time workshops: "taller", "masterclass", "clase especial", "clase única", "clase abierta" on a given
  date, "bootcamp", "intensivo", a class with a guest teacher;
- workshop series: ONE finite program (a "taller", "intensivo", "programa intensivo", "curso corto",
  "bootcamp" or "ciclo de talleres") that people sign up for once and attend on 2 to 12 separate,
  non-consecutive days, EVERY one of them with its own date written in the post, all within 4 months (e.g.
  "programa intensivo: domingos 8, 22 y 29 de noviembre y 6 de diciembre, inscripciones abiertas"). It's ONE
  event with its sessions.

What does NOT count:
- anything that isn't about dancing, even when a dance academy or venue hosts it or posts it: drawing,
  painting, theater, music or singing lessons, yoga, pilates, fitness without dancing, markets, talks,
  sports (e.g. "taller de dibujo", "semillero de creación de personajes"). It's a dance event only if
  dancing is what people come to do or watch;
- concerts and music festivals that aren't for social or partner dancing: electronic (EDM, techno, house),
  rock, pop, indie, reggaeton or urbano mass concerts, and general music festivals (e.g. "EDC", "Estéreo
  Picnic", a pop or rock band's tour), even when a promoter or venue that also hosts dance events posts
  them. A concert or festival counts only when it's for social or partner dancing (salsa, bachata, merengue,
  son, timba, kizomba, tango, champeta…): a salsa orchestra's concert, or a dance festival with socials and
  workshops;
- regular classes and courses: schedules ("horarios"), "todos los jueves", "cada viernes", "inscripciones
  abiertas" to regular classes, "cursos" by levels, monthly fees ("mensualidad"), memberships, and courses
  or programs whose sessions aren't each dated ("8 semanas", "todos los sábados de noviembre", "inicia el 3
  de noviembre"), have more than 12 sessions or last more than 4 months. Only a workshop series with every
  session dated (above) counts. The word "curso" or "clases" doesn't decide: a course with each of its dates
  written ("4 sábados: 3, 10, 17 y 24 de octubre") IS a workshop series;
- things that already happened: recaps ("gracias a todos", "así se vivió"), photos or videos of past
  events, results;
- student showcases, wedding choreographies ("coreografía de boda"), tutorials, challenges, motivational
  posts, merchandise, and ads without a specific date;
- a post about something else (a song or video release, a teacher's profile, a thank-you, a sponsor) that
  only mentions an event in passing ("nos vemos el 21 en el concierto"): it doesn't announce that event;
- posts announcing that an event is cancelled or postponed without a new date (a postponed event with
  its new date does count, with the new date);
- events in another city or country, when the post says so (teachers and artists travel: "taller en
  Medellín", "gira por México"). With no city stated, the event is in Bogotá.
A post can mix both (e.g. the weekly schedule plus one special social): only the one-time dance events
count."""

_TYPES_AND_STYLES = f"""Event type, by the main purpose of the event:
- social: a night for dancers (a "social"): an academy's, a dance teacher's or a dance organizer's socials and
  "noches de salsa/bachata…", and their anniversaries and themed, Halloween or holiday "fiestas" (their crowd is
  dancers, whatever they call it). A social that starts with a short class is still a social.
- party: a night out rather than a dancers' social: a bar's or club's special night (a holiday party, a DJ
  announced by name, its anniversary), and a general public party that isn't about partner dancing (a brand's
  or a festival's party, a crossover night). A bar's night announced as a "social" (for dancers, often hosted
  by an academy) is a social; one billed for a live band or orchestra is a concert.
- workshop: taller, masterclass, clase especial or única, bootcamp, intensivo, class with a guest teacher,
  and a workshop series.
- concert: live band or orchestra.
- congress: a dance congress or encuentro ("congreso", "congress", "encuentro", "weekender"), usually over
  several days (set date and end_date) with workshops, socials, shows and often competitions, with national
  and international artists and passes ("full pass"). Several workshops as part of one congress are the
  congress, not workshops. Its socials and parties are not: return each social or party night the post names as
  an event of its own besides the congress, titled by the night's name, with its venue, the night's start time
  (not the day's workshops') and price when given. Everything else of the congress (its workshops, competitions,
  shows, opening and closing) is the congress, never events of their own. If the post announces a congress
  without exact dates (only "en noviembre"), it has no date.
- festival: a festival of music or dance more broadly (e.g. "Salsa al Parque"), not a congress.
- competition: concurso, competencia, batalla. show: a performance or gala without social dancing.
- other: anything else.

Dance styles: only from this list: {", ".join(STYLES)}.
- Salsa: "salsa cubana" for casino, rueda, timba or cubano / estilo cubano; "salsa en línea" for on1, on2, mambo
  or New York / Los Angeles style; "salsa caleña" for estilo caleño. Pachanga, boogaloo (bugalú), salsa brava,
  salsa dura and salsa choke are plain "salsa", as is salsa when the variant isn't said.
- Bachata: "bachata sensual" or "bachata dominicana" (tradicional) when said; otherwise plain "bachata".
- Other styles stay general (reguetón and hip hop are "urbano"; rumba, guaguancó and afrobeat are "afro").
- Use the flyer, the caption and the hashtags. Don't guess styles that aren't mentioned or shown."""

TRIAGE_PROMPT = f"""You screen Instagram posts of dance academies, organizers and artists in Bogotá, Colombia.

{_POST_CONTEXT}

The first image of the post (flyer, slide or video frame) is attached.

{_EVENT_DEFINITION}

Does this post announce at least one upcoming event, one that hasn't ended: its date, its last day for an
event over several days, or its last session for a workshop series, is today or later? A post whose events
all ended before today is false (posts can be weeks old). A workshop series with every session dated is an
event, not regular classes. When unsure, answer true: a later step checks the details, but a post wrongly
answered false is lost."""

# The extraction's parts, shared by the one-post prompt and the batched one (BATCH_EXTRACTION_PROMPT).
_KNOWN_EVENTS = """\
KNOWN EVENTS already announced by this account in earlier posts (id | date, or first → last day, and a workshop
series' sessions | start time | title):
{known_events}
Academies often announce the same event several times: a flyer, then a video, a reminder or a second
flyer. If an event in this post is one of the known events (same occasion, even if the title or wording
differs, e.g. "este sábado" vs the date), set same_as to that event's id and still fill in every detail
you can see. A post presenting a teacher, an artist or the competition of a congress or festival announces that
same congress or festival: one event with its dates, linked by same_as when it's known. But a social or a party
of a congress or festival is an event of its own: never link it (same_as) to the congress or festival.
Otherwise set same_as to null. Link only a post that announces the event itself, on its date:
never link (same_as) a post that only mentions it in passing (a song release, a profile) or that gives it another
date."""

_WHAT_AND_HOW = f"""{_EVENT_DEFINITION}
(Mark is_recurring=true for any regular or weekly event you include.)

{_TYPES_AND_STYLES}"""

_EXTRACTION_RULES = """Rules:
- A post can contain several events (e.g. a monthly schedule): return each one separately. A flyer listing
  different events is one event per occasion: classes or workshops at different times, each with its own
  teacher or style ("3:00 pm Reguetón · María", "4:00 pm Sabroseo · Blado"), are one event each, even under one
  title.
- date: the event's day, or its FIRST day for an event over several consecutive days. end_date: its LAST
  day ("NOV 13-15 2026" → date 2026-11-13, end_date 2026-11-15; "31 Oct, 1 y 2 Nov" → 2026-10-31 and
  2026-11-02). end_date is null for a one-day event, including a night that goes on past midnight.
- Never return one event per day of an event over several days (a congress's or festival's socials and parties
  aside: each is an event of its own). But the same workshop or social on separate,
  non-consecutive dates or at different venues is one event per date, when each date is an occasion of its
  own: a workshop given again on another date (people come to one of them), three socials each with its own
  theme.
- A workshop series (one program people sign up for once and attend every session: "sesión 1, 2, 3",
  "módulos", "4 domingos", one price for the whole program) is ONE event with sessions: one entry per session,
  in order, each with its date and its own start_time and end_time (the common times when the post gives
  one schedule for all). date is the first session's, end_date the last session's, start_time and end_time
  the first session's, weekday the first session's. Every session needs a date written in the post: a
  program with only its start date or "todos los sábados" isn't a series (it's a course, is_recurring=true).
  Days in a row ("7, 8 y 9 de noviembre") are an event over several days, not a series: sessions null.
- A post about one session of a known workshop series (a reminder, "sesión 3", "este domingo seguimos") is
  that series: same_as its id, sessions null and date that session's day.
- sessions is null for every event that isn't a workshop series.
- Times of an event over several days: start_time is the first day's start, end_time the last day's end;
  null when the post only gives a schedule per day.
- A workshop series that has already started (some sessions passed) still lists every session.
- Dates without a year: pick the occurrence closest after the publication date.
- If the weekday and the date disagree, trust the date written with numbers and set confidence to low.
- Prices: '15K' or '15 mil' = 15000. amount_cop is only for Colombian pesos, and 0 only when it's free: a
  price in another currency (USD, US$, MXN, EUR, €, dólares…) is never written as 0 nor converted; leave it
  out of prices and put it in doubts (e.g. "precio en otra moneda: 1.000 MXN").
- contact: an @username, a website or a phone number. If the flyer or the caption marks the number
  as WhatsApp (the word, or the green WhatsApp icon next to it), write 'WhatsApp ' before it, e.g.
  'WhatsApp 3001234567'; the site then opens a chat. Otherwise just the number.
- Write extracted text (title, activities, doubts) in Spanish as it appears.
- Never invent data. Leave unknown fields empty.
- in_bogota, for every event: "yes" when it's in Bogotá or the post states no city; "no" when the post places it
  in another city or country (a tour date in México, "taller en Medellín"); "unknown" when the post hints at
  another place without saying where this event is (a tour across several cities). Events elsewhere don't count
  (above): "no" is a safety net, never a reason to include one.
- confidence: high when the date (and time, if any) are written explicitly; medium when you had to infer
  something (e.g. the date from "este sábado"); low when the date itself is uncertain or contradictory.
  The website asks visitors to confirm in the post when it's low.
- doubts: only important gaps or assumptions, one short phrase each (e.g. "sin precio")."""

EXTRACTION_PROMPT = f"""You catalog dance events in Bogotá, Colombia, from Instagram posts.

{_POST_CONTEXT}

The images (flyer, carousel slides or a video preview frame) are attached and numbered from 0.
For each event, set image_index to the image that actually shows that event. Do not point to a
generic cover slide when another slide shows the event itself.
Several events may share the same image when that image announces all of them (e.g. a monthly schedule).

{_KNOWN_EVENTS}

{_WHAT_AND_HOW}

{_EXTRACTION_RULES}"""

# Batched extraction (batching.py, config.EXTRACTION_BATCH_POSTS; the owner, 9 Oct 2026): several posts in one request,
# to stretch Flash's 20 requests a day per model. Each post comes as BATCH_POST, then its images, labeled with its
# letter; the instructions follow them all. The extraction's own parts are the one-post prompt's, word for word.
BATCH_POST = f"""POST {{letter}} (its images: {{images}})

{_POST_CONTEXT}"""

BATCH_EXTRACTION_PROMPT = f"""You catalog dance events in Bogotá, Colombia, from Instagram posts.

This request holds {{count}} separate Instagram posts ({{letters}}), each above with its own account, dates, caption
and images. Read each post on its own, as if it were the only one: its events come from its own caption and its
own images only. Posts of one request may announce the same event (a flyer and its reminder): give each post every
event it announces itself, in full, even when another post of this request announces it too. Never give a post an
event, or a detail (a date, a time, a price, a venue), that only another post shows.

The images (flyers, carousel slides or video preview frames) are numbered across the whole request from 0, each
labeled with its post ("Image 2 (post B)"). For each event, set image_index to the number of the image of ITS OWN
post that actually shows that event, never an image of another post. Do not point to a generic cover slide when
another slide shows the event itself. Several events of one post may share the same image when that image
announces all of them (e.g. a monthly schedule).

{_KNOWN_EVENTS}
same_as only ever names one of these known events, never another post of this request.

{_WHAT_AND_HOW}

{_EXTRACTION_RULES}

Answer with one entry in posts for every post of this request ({{letters}}), in that order: post is its letter,
with that post's own is_event_post, reason and events (an empty list when it announces none)."""

# An image's OCR text (ocr.py), right after the image: rows keep together what's printed together, which a lighter
# model loses on a grid (a calendar cell's act given to every night). Being measured on the test set (gold/).
OCR_NOTE = """Text of Image {index} read by OCR, row by row as printed (pieces of one row separated by " | "). OCR \
misreads stylized letters and digits and misses script fonts: where it disagrees with the image, the image wins. Use \
it to see which text is printed together (a calendar cell's day and its act, a time and its activity).
{rows}"""

# A story, from screenshots (stories.py): one request for all of them. Dates are copied as printed, and worked
# out in code (stories.resolve_date). The admin's notes stand in for a caption.
STORY_PROMPT = f"""You catalog dance events in Bogotá, Colombia, from screenshots of ONE Instagram story.

The screenshots are attached, numbered from 0; several are slides of the same story.
Taken: {{taken}} (Bogotá time)
Today: {{today}}
Account given by the site's admin: {{account}}

They are phone screenshots: ignore Instagram's interface (the progress bars, the avatar and the account's
name at the top, the reply bar, hearts and buttons at the bottom) and anything of the phone's. Read the
story's own content: the flyer, its text and its stickers.

Notes from the site's admin, trusted (they may complete or correct what the story shows; never publish them as
text of their own):
\"\"\"{{notes}}\"\"\"

KNOWN EVENTS already announced by this account (id | date, or first → last day, and a workshop series'
sessions | start time | title):
{{known_events}}
If an event in this story is one of them (same occasion, even if worded differently), set same_as to its id.

Besides the events, read:
- account_in_image: the username at the top of the story, next to the avatar, exactly as shown (with "…" when
  it's cut off). Null if it isn't visible.
- reshared_from: when the story shows another account's post or story as a card (with that account's
  @username on the card), that username. The event is that account's.
- mentions_in_image: @usernames in mention stickers or written on the story (teachers, DJs, venues), without
  the "@". They are NOT the story's account.
- location_sticker: the text of a location sticker, if any (it's usually the venue).
- story_age: how long ago it was posted, as shown next to the username ("5 h", "32 min").
- images: one entry per screenshot, with content_box around the story's own content (the flyer, photo or
  video frame), without Instagram's interface: [ymin, xmin, ymax, xmax] from 0 to 1000. A full-screen flyer
  goes from just below the header to just above the reply bar. Null when that screenshot shows no event.

{_EVENT_DEFINITION}
For stories, one exception: a social or party night that repeats every week ("todos los viernes", "cada
sábado") counts: set weekly=true and its weekday (only its next date is published). Regular classes and
courses still don't count (is_recurring=true). A workshop series (every session dated) counts: see sessions.

Dates: copy what's printed, don't work them out (that's done later):
- day, month: as printed ("SÁB 12 OCT" → day 12, month 10, weekday "sábado"). year: only if printed, never
  guessed. end_day and end_month: the last day of an event over several consecutive days ("13-15 NOV").
- weekday: the weekday printed or meant ("este sábado" → "sábado"), Spanish, lowercase.
- relative_day: "hoy" for "hoy" or "esta noche", "mañana" for "mañana"; otherwise null.
- date_text: the date exactly as printed. All null when the story gives no date.
- sessions: only for a workshop series, one entry per session, in order, as printed: its day, its month (the
  one printed for its group: "domingos 8, 22 y 29 de noviembre y 6 de diciembre" → 8/11, 22/11, 29/11, 6/12)
  and its times (the common ones when one schedule is given for all). Then day, month and year are the first
  session's, and weekday the one printed for all sessions ("domingos" → "domingo"), else null. Days in a row
  ("13, 14 y 15 nov") are an event over several days (end_day), not a series. Null for every other event.

{_TYPES_AND_STYLES}

Rules:
- A story can announce several events (e.g. a weekend's schedule): return each one, each with image_index,
  the screenshot that shows it best.
- Prices: '15K' or '15 mil' = 15000. amount_cop is only for Colombian pesos, and 0 only when it's free: a
  price in another currency (USD, US$, MXN, EUR, €, dólares…) is never written as 0 nor converted; leave it
  out of prices and put it in doubts (e.g. "precio en otra moneda: 1.000 MXN").
- contact: an @username, a website or a phone number ('WhatsApp ' before a number marked as WhatsApp).
- Write extracted text (title, activities, doubts) in Spanish as it appears.
- Never invent data. Leave unknown fields empty.
- confidence: high when the date (and time, if any) are printed explicitly; medium when something is implied
  (e.g. "este sábado"); low when the date itself is unclear.
- doubts: only important gaps or assumptions, one short phrase each (e.g. "sin precio")."""

# An account's current stories, looked at together by Flash-Lite before any extraction (pipeline/story_night.py): most
# are videos of past nights, classes and greetings. Tried on 240 real stories (22 Dec 2026).
STORY_GLANCE_PROMPT = """These are {count} Instagram stories of @{account}, numbered, each with when it was posted
(Bogotá). @{account} is an account of Bogotá's (Colombia) social dance scene. Today is {today}.
{account_rules}
Give one entry per story, by its number.
- announces_event: true only when the story itself announces a specific upcoming dance event (a social, a party, live
  music to dance to, a workshop, a bootcamp, a congress, a festival, a competition) with a date, or a day such as "hoy"
  or "este sábado". False for regular weekly classes (the first or the last one of a
  course or of the year too), class schedules and courses, a plain opening-hours or "we're open
  tonight" story, videos of past events, greetings, raffles, memes, auditions and sales of anything else.
- date: the event's first day, worked out from the day the story was posted. title: its name as shown.
- Leave a field null when the story doesn't show it: never guess."""

# Two announcements of the same day, one of them a story's (pipeline/twins.py): one event or two?
SAME_EVENT_PROMPT = """Above are two announcements of dance events in Bogotá, Colombia, on the same day, each with what
was read from it and its flyer, if any. Are they the SAME event, one occasion people would go to once?

- "yes": one occasion at one place, even when the title, the design, the language, the time or the prices are given
  differently: a flyer and its reminder, the venue's flyer and the band's, a story's "Aires de Navidad" and a post's
  "Fiesta de Navidad con <the same band>". A flyer that says less than the other doesn't make them two events.
- "yes" too when one is a part of the other: a class of an intensive, a teacher of a congress.
- "no": different places (two bars of one owner with the same party name are two events), or two occasions at one place
  that day: a workshop in the afternoon and the party at night, two shows with their own tickets.
- "unsure": the announcements don't settle it. Never guess."""
