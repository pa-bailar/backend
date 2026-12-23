// @ts-check
// Pieces of the admin page that only turn data into HTML, kept apart from app.js (which needs the browser) so
// the tests can check them in Node (test/render.test.mjs). Everything that comes from the data is escaped.

/**
 * One new workshop series, as status.json's `new_series` lists it (pa_bailar/status.py new_series).
 * @typedef {{ id: string, title: string, account: string, sessions: string, url?: string | null,
 *   sources?: { kind: string, link?: string | null }[] }} Series
 */

/**
 * Text made safe for HTML, in an element or an attribute.
 * @param {unknown} text
 */
export const escapeHtml = (text) => String(text ?? "").replace(/[&<>"']/g, (char) => `&#${char.charCodeAt(0)};`);

/**
 * Only http(s) links are linked (a link in the data could be anything).
 * @param {unknown} link
 * @returns {string | null}
 */
const safeLink = (link) => (/^https?:\/\//i.test(String(link ?? "")) ? String(link) : null);

/**
 * "Series nuevas": workshop series first published in the last two weeks (status.json's `new_series`,
 * pa_bailar/status.py new_series), each with its sessions, where it came from, its link on the site, and a one-tap
 * "Ocultar" (data-hide-event, handled in app.js: it opens a hide-event request). Empty when there are none.
 * @param {Series[] | null | undefined} series
 */
export function seriesCard(series) {
  if (!Array.isArray(series) || !series.length) return "";
  const items = series
    .map((item) => {
      const sources = (item.sources ?? [])
        .map((source) => {
          const link = safeLink(source.link);
          const label = source.kind === "story" ? "historia" : "publicación";
          return link ? `<a href="${escapeHtml(link)}" target="_blank" rel="noopener">${label}</a>` : "";
        })
        .filter(Boolean)
        .join(", ");
      const site = safeLink(item.url);
      const title = site
        ? `<a href="${escapeHtml(site)}" target="_blank" rel="noopener">${escapeHtml(item.title)}</a>`
        : escapeHtml(item.title);
      return `<li class="series__item">
        <div><b>${title}</b> <span class="muted">@${escapeHtml(item.account)}</span></div>
        <div class="small">${escapeHtml(item.sessions)}${sources ? ` · de ${sources}` : ""}</div>
        <div class="tool__buttons"><button class="button button--outline" type="button"
          data-hide-event="${escapeHtml(item.id)}" data-title="${escapeHtml(item.title)}">Ocultar del sitio</button></div>
      </li>`;
    })
    .join("");
  return `<section class="card"><h2>Series nuevas</h2>
    <p class="small muted">Talleres en varias fechas publicados en las últimas dos semanas: revisa que estén bien.
      Ocultar los quita del sitio y los barridos no los vuelven a publicar.</p>
    <ul class="series">${items}</ul></section>`;
}

const WEEKDAYS = ["domingo", "lunes", "martes", "miércoles", "jueves", "viernes", "sábado"];
const SHORT_WEEKDAYS = ["dom", "lun", "mar", "mié", "jue", "vie", "sáb"];
const MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];

/**
 * A moment in Bogotá time, as the owner reads it: "hoy 9:00 p. m.", "ayer 9:12 a. m.", "sábado 4/10, 9:00 a. m.".
 * @param {string} iso
 * @param {Date} [now]
 */
export function when(iso, now = new Date()) {
  const bogota = (/** @type {Date} */ date) => new Date(date.toLocaleString("en-US", { timeZone: "America/Bogota" }));
  const moment = bogota(new Date(iso));
  const today = bogota(now);
  const hours = moment.getHours();
  const hour = `${hours % 12 || 12}:${String(moment.getMinutes()).padStart(2, "0")} ${hours < 12 ? "a. m." : "p. m."}`;
  const startOfDay = (/** @type {Date} */ date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const days = Math.round((startOfDay(moment) - startOfDay(today)) / 86_400_000);
  if (days === 0) return `hoy ${hour}`;
  if (days === -1) return `ayer ${hour}`;
  if (days === 1) return `mañana ${hour}`;
  return `${WEEKDAYS[moment.getDay()]} ${moment.getDate()}/${moment.getMonth() + 1}, ${hour}`;
}

/**
 * The site's data, as status.json's `site_data` gives it (pa_bailar/status.py site_data): when it was last published
 * (as the latest sweep found it when it started), and the earlier sweeps whose data never reached it (their data PR
 * didn't merge: health.unpublished_runs).
 * @typedef {{ published_at: string, checked_at?: string | null, prs_url?: string | null,
 *   missing?: { finished_at: string, run_url?: string | null }[] }} SiteData
 */

/**
 * "Datos publicados: hoy 3:40 a. m."; in the warning's color when earlier sweeps' data never reached the site, with
 * how many and since when, and a link to the site's open data PRs (status.py site_data_line says the same). Empty
 * when status.json doesn't have it (a backend from before 17 Oct 2026, or no sweep recorded it yet).
 * @param {SiteData | null | undefined} site
 * @param {Date} [now]
 */
export function publishedLine(site, now = new Date()) {
  if (!site?.published_at) return "";
  const text = `Datos publicados: ${escapeHtml(when(site.published_at, now))}`;
  const missing = Array.isArray(site.missing) ? site.missing : [];
  if (!missing.length) return `<p class="small muted">${text}</p>`;
  const first = escapeHtml(when(missing[0].finished_at, now));
  const lost =
    missing.length === 1
      ? `faltan los del barrido de ${first}`
      : `faltan los de ${missing.length} barridos con cambios, desde el de ${first}`;
  const link = safeLink(site.prs_url);
  const prs = link
    ? `<a href="${escapeHtml(link)}" target="_blank" rel="noopener">PR «data» abiertos</a>`
    : "PR «data» abiertos";
  return `<p class="small warn">⚠️ ${text}; ${lost}: revisa los ${prs} del sitio.</p>`;
}

const READER_NAMES = /** @type {Record<string, string>} */ ({ rapidapi: "RapidAPI", apify: "Apify" });

/**
 * The stories read by themselves, as status.json's `stories` gives them (pa_bailar/status.py stories_of): the last night
 * and what each reader's free month had left.
 * @typedef {{ last: { at: string, due: number, read: Record<string, number>, unread: number, events_new: number,
 *   events_merged: number, problems?: string[] }, active: number,
 *   readers: Record<string, { left: number, resets_at: string }> }} Stories
 */

/**
 * "Historias (hoy 9:25 p. m.): 135 cuentas leídas, 3 nuevos, 2 unidos. Este mes quedan 865 lecturas en RapidAPI y US$3,2
 * en Apify." status.py stories_line says the same (tests/fixtures/stories_lines.json).
 * @param {Stories} stories
 * @param {Date} [now]
 */
export function storiesText(stories, now = new Date()) {
  const { last, readers } = stories;
  const read = Object.values(last.read ?? {}).reduce((sum, number) => sum + number, 0);
  const parts = [
    amount(read, "cuenta leída", "cuentas leídas"),
    amount(last.events_new ?? 0, "nuevo", "nuevos"),
    amount(last.events_merged ?? 0, "unido", "unidos"),
    count(last.unread ?? 0, "cuenta sin leer", "cuentas sin leer"),
  ].filter(Boolean);
  const left = Object.entries(readers ?? {}).map(([name, reader]) => {
    const dollars = String(Number(reader.left.toFixed(1))).replace(".", ",");
    const what = name === "rapidapi" ? `${reader.left.toFixed(0)} lecturas` : `US$${dollars}`;
    return `${what} en ${Object.hasOwn(READER_NAMES, name) ? READER_NAMES[name] : name}`;
  });
  const month = left.length ? ` Este mes quedan ${left.join(" y ")}.` : "";
  return `Historias (${when(last.at, now)}): ${parts.join(", ")}.${month}`;
}

/**
 * The line in the sweeps card; in the warning's color when most of the accounts weren't read. Empty before the first
 * night (or from an older backend).
 * @param {Stories | null | undefined} stories
 * @param {Date} [now]
 */
export function storiesLine(stories, now = new Date()) {
  if (!stories?.last?.at) return "";
  const failed = 2 * (stories.last.unread ?? 0) > (stories.last.due ?? 0);
  return `<p class="small ${failed ? "warn" : "muted"}">${failed ? "⚠️ " : ""}${escapeHtml(storiesText(stories, now))}</p>`;
}

const amount = (number, one, many) => `${number} ${number === 1 ? one : many}`;
const count = (number, one, many) => (number ? amount(number, one, many) : "");

/**
 * A run in short ("2 nuevos, 1 unido, …") and whether it had problems: status.py run_summary says the same, both
 * checked against tests/fixtures/run_lines.json (until 12 Nov 2026 the two copies had drifted apart).
 * @param {Record<string, any>} run a run of status.json's `sweeps.recent`
 * @returns {{ text: string, problems: boolean }}
 */
export function runSummary(run) {
  const problems = [
    run.rate_limited && "límite de Instagram",
    run.out_of_time && "sin tiempo",
    count(run.failed_accounts?.length ?? 0, "cuenta sin leer", "cuentas sin leer"),
    count(run.post_errors ?? 0, "error", "errores"),
  ].filter(Boolean);
  const parts = [
    amount(run.events_new ?? 0, "nuevo", "nuevos"), // "1 nuevos" until 17 Oct 2026
    amount(run.events_merged ?? 0, "unido", "unidos"),
    run.pending ? `${run.pending} en espera` : "",
    run.instagram_usage ? `Instagram ${run.instagram_usage}%` : "",
    count(run.provisional ?? 0, "provisional", "provisionales"),
    count(run.upgraded ?? 0, "releída con Flash", "releídas con Flash"),
    count(run.upgrade_reads ?? 0, "cuenta leída para Flash", "cuentas leídas para Flash"),
    count(run.triage_checked ?? 0, "descarte revisado con Flash", "descartes revisados con Flash"),
    count(run.triage_misses ?? 0, "evento rescatado", "eventos rescatados"),
    ...problems,
  ].filter(Boolean);
  return { text: parts.join(", "), problems: problems.length > 0 };
}

/**
 * A run in the sweeps card: its mark, when, the summary and a link to its log.
 * @param {Record<string, any>} run
 * @param {Date} [now]
 */
export function runItem(run, now = new Date()) {
  const { text, problems } = runSummary(run);
  const mark = problems ? `<span class="warn" title="Con problemas">⚠️</span>` : `<span class="ok" title="Bien">✅</span>`;
  const url = safeLink(run.run_url);
  const link = url ? ` · <a href="${escapeHtml(url)}" target="_blank" rel="noopener">ver</a>` : "";
  return `<li>${mark} <span class="when">${when(run.finished_at, now)}</span>: ${escapeHtml(text)}${link}</li>`;
}

/**
 * An event's day, short: "2026-10-11" → "sáb 11 oct". Anything else, as it is (escaped by the caller).
 * @param {unknown} day
 */
export function shortDate(day) {
  const parts = String(day ?? "").match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!parts) return String(day ?? "");
  const date = new Date(Date.UTC(Number(parts[1]), Number(parts[2]) - 1, Number(parts[3])));
  return `${SHORT_WEEKDAYS[date.getUTCDay()]} ${date.getUTCDate()} ${MONTHS[date.getUTCMonth()]}`;
}

/**
 * One change in a run, as status.json's `history` lists it (pa_bailar/status.py history_of, changes.py).
 * @typedef {{ kind: string, id: string, title: string, account: string, date?: string | null,
 *   detail?: string | null, url?: string | null }} Change
 * One run in the history: a sweep (its `slot`, "03:00", "06:30" or "21:00", or none: an extra one) or an admin
 * request.
 * `changes` is null for a run recorded before they were kept ("sin detalle").
 * @typedef {{ kind: string, slot?: string | null, finished_at: string, run_url?: string | null,
 *   target?: string | null, error?: string | null, changes?: Change[] | null, left_out?: number,
 *   counts?: Record<string, number> }} HistoryRun
 */

/**
 * What can happen to an event (changes.py ChangeKind), in the order a run's summary lists them: its label, the
 * summary's words (one, many) and its color (`tone`). `onSite`: the event is on the site after it, so it's linked.
 * @type {Record<string, { label: string, one: string, many: string, tone: string, onSite: boolean }>}
 */
export const CHANGE_KINDS = {
  cancelled: { label: "Cancelado", one: "cancelado", many: "cancelados", tone: "off", onSite: false },
  flagged: { label: "Revisar", one: "por revisar", many: "por revisar", tone: "wait", onSite: true },
  hidden: { label: "Oculto", one: "oculto", many: "ocultos", tone: "off", onSite: false },
  restored: { label: "Restaurado", one: "restaurado", many: "restaurados", tone: "add", onSite: true },
  new: { label: "Nuevo", one: "nuevo", many: "nuevos", tone: "add", onSite: true },
  provisional: { label: "Provisional", one: "provisional", many: "provisionales", tone: "wait", onSite: true },
  corrected: { label: "Corregido", one: "corregido", many: "corregidos", tone: "fix", onSite: true },
  updated: { label: "Actualizado", one: "actualizado", many: "actualizados", tone: "fix", onSite: true },
  dropped: { label: "Quitado", one: "quitado", many: "quitados", tone: "off", onSite: false },
  merged: { label: "Unido", one: "unido", many: "unidos", tone: "merge", onSite: true },
  duplicate: { label: "Duplicado", one: "duplicado unido", many: "duplicados unidos", tone: "merge", onSite: true },
  kept_hidden: { label: "Sigue oculto", one: "sigue oculto", many: "siguen ocultos", tone: "quiet", onSite: false },
  reread: { label: "Releído", one: "releído", many: "releídos", tone: "quiet", onSite: true },
  archived: { label: "Archivado", one: "archivado", many: "archivados", tone: "quiet", onSite: false },
};

/**
 * The admin requests that run in the sweep workflow (changes.py AdminAction).
 * @type {Record<string, string>}
 */
const REQUESTS = {
  post: "Agregar publicación",
  post_again: "Volver a leer",
  story: "Agregar historia",
  hide_event: "Ocultar evento",
  hide_story: "Ocultar historia",
  stories: "Historias de la noche",
};

/**
 * What ran: "Barrido de la madrugada" (the 3:00 sweep), "Barrido de la mañana" (6:30), "Barrido de la noche" (21:00),
 * "Barrido extra" (by hand), or the admin request ("Agregar publicación"…).
 * @param {HistoryRun} run
 */
export function runLabel(run) {
  if (run.kind !== "sweep") return Object.hasOwn(REQUESTS, run.kind) ? REQUESTS[run.kind] : "Pedido";
  const hour = Number(String(run.slot ?? "").split(":")[0]);
  if (!run.slot || Number.isNaN(hour)) return "Barrido extra";
  if (hour < 5) return "Barrido de la madrugada";
  return hour < 12 ? "Barrido de la mañana" : hour < 18 ? "Barrido de la tarde" : "Barrido de la noche";
}

/**
 * A run's summary: "3 nuevos · 2 unidos · 1 corregido", in CHANGE_KINDS' order; "Sin cambios" when none.
 * @param {Record<string, number> | null | undefined} counts
 */
export function changesSummary(counts) {
  const parts = Object.entries(CHANGE_KINDS)
    .filter(([kind]) => Number(counts?.[kind]) > 0)
    .map(([kind, words]) => {
      const number = Number(counts?.[kind]);
      return `${number} ${number === 1 ? words.one : words.many}`;
    });
  return parts.length ? parts.join(" · ") : "Sin cambios";
}

/** @param {Change} item */
function changeItem(item) {
  const kind = Object.hasOwn(CHANGE_KINDS, item.kind) ? CHANGE_KINDS[item.kind] : null;
  const label = kind ? kind.label : item.kind;
  const link = kind?.onSite ? safeLink(item.url) : null;
  const title = link
    ? `<a class="change__title" href="${escapeHtml(link)}" target="_blank" rel="noopener">${escapeHtml(item.title)}</a>`
    : `<span class="change__title">${escapeHtml(item.title)}</span>`;
  const meta = [`@${escapeHtml(item.account)}`, item.date ? escapeHtml(shortDate(item.date)) : ""].filter(Boolean);
  const detail = item.detail ? `<span class="change__detail">${escapeHtml(item.detail)}</span>` : "";
  return `<li class="change">
      <span class="tag tag--${kind ? kind.tone : "quiet"}">${escapeHtml(label)}</span>
      <span class="change__body">${title}<span class="change__meta">${meta.join(" · ")}</span>${detail}</span>
    </li>`;
}

/**
 * One run, collapsible: what ran, when and its summary; open, what it did to which event.
 * @param {HistoryRun} run
 * @param {boolean} open
 * @param {Date} now
 */
function historyRun(run, open, now) {
  const summary = run.error ? "No se pudo" : changesSummary(run.counts);
  let body;
  // A failed request says why, and still lists what it changed before failing (stored duplicates merged on load).
  const error = run.error ? `<p class="small warn">⚠️ ${escapeHtml(String(run.error).replaceAll("`", ""))}</p>` : "";
  if (!Array.isArray(run.changes)) body = run.error ? "" : `<p class="small muted">Sin detalle: es de antes del historial.</p>`;
  else if (!run.changes.length) body = run.error ? "" : `<p class="small muted">Ningún evento cambió.</p>`;
  else body = `<ul class="changes">${run.changes.map(changeItem).join("")}</ul>`;
  body = error + body;
  const leftOut = Number(run.left_out) > 0 ? `<p class="small muted">Y ${escapeHtml(run.left_out)} más, solo contados.</p>` : "";
  // What a request was about: a post's link; an event's or a story's id only when no change already names it.
  const target = safeLink(run.target);
  const named = !target && run.target && !run.changes?.length;
  const links = [
    target ? `<a href="${escapeHtml(target)}" target="_blank" rel="noopener">la publicación</a>` : "",
    named ? `<code>${escapeHtml(run.target)}</code>` : "",
    safeLink(run.run_url) ? `<a href="${escapeHtml(run.run_url)}" target="_blank" rel="noopener">ver en GitHub</a>` : "",
  ].filter(Boolean);
  const footer = links.length ? `<p class="run__links small muted">${links.join(" · ")}</p>` : "";
  return `<details class="run"${open ? " open" : ""}>
    <summary class="run__summary">
      <span class="run__what">${escapeHtml(runLabel(run))}</span>
      <span class="run__when">${escapeHtml(when(run.finished_at, now))}</span>
      <span class="run__counts${run.error ? " warn" : ""}">${escapeHtml(summary)}</span>
    </summary>
    <div class="run__body">${body}${leftOut}${footer}</div>
  </details>`;
}

/**
 * "Historial": the latest sweeps and admin requests (status.json's `history`), newest first, each a collapsible
 * row (native <details>: no script) that opens to what happened to which event. The section itself is collapsed
 * until opened; inside it, the newest run is open. Empty when status.json has no history (older backends).
 * @param {HistoryRun[] | null | undefined} history
 * @param {Date} [now]
 */
export function historyCard(history, now = new Date()) {
  if (!Array.isArray(history)) return "";
  const runs = history.length
    ? history.map((run, index) => historyRun(run, index === 0, now)).join("")
    : `<p class="small muted">Todavía no hay nada registrado: aparece después del próximo barrido.</p>`;
  return `<details class="card history">
    <summary class="history__summary"><h2>Historial</h2>
      <span class="small muted">Qué pasó con cada evento en los últimos barridos y pedidos</span></summary>
    <div class="history__runs">${runs}</div>
  </details>`;
}
