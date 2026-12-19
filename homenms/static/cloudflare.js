"use strict";
// Visitors to your domains, from Cloudflare's analytics: the server reads them every 5 minutes.
const CF_RANGES = [[24, "24 hours"], [168, "7 days"], [720, "30 days"]];
const cf = { hours: 24, shown: null };
const ANSWERS = { 200: "OK", 204: "No content", 206: "Part of a file", 301: "Moved for good", 302: "Moved for now", 303: "See other",
  304: "Not changed (the browser's copy)", 307: "Moved for now", 308: "Moved for good", 400: "Bad request", 401: "Needs a login",
  403: "Refused", 404: "Not found", 405: "Not allowed", 429: "Too many requests", 499: "Visitor gave up",
  500: "Site error", 502: "Site unreachable", 503: "Site unavailable", 504: "Site too slow", 520: "Site sent nonsense",
  521: "Site refused Cloudflare", 522: "Site timed out", 523: "Site unreachable", 524: "Site too slow", 525: "Site's HTTPS failed", 526: "Site's certificate is bad" };
const regionNames = (() => { try { return new Intl.DisplayNames(undefined, { type: "region" }); } catch { return null; } })();

function country(code) {
  if (!code || code === "XX") return "Unknown";
  if (code === "T1") return "Tor network";
  const flag = /^[A-Z]{2}$/.test(code) ? String.fromCodePoint(...[...code].map(c => 0x1F1A5 + c.charCodeAt(0))) : "";
  let name = code;
  try { name = regionNames?.of(code) ?? code; } catch { /* not a country code */ }
  return `${flag} ${name}`.trim();
}
const count = n => n == null ? "–" : Number(n).toLocaleString(undefined, n >= 10000 ? { notation: "compact", maximumFractionDigits: 1 } : { maximumFractionDigits: 0 });
function share(part, whole) {
  if (!whole) return "–";
  const percent = 100 * part / whole;
  if (part && percent < 0.1) return "under 0.1%";
  return `${percent.toLocaleString(undefined, { maximumFractionDigits: percent < 10 ? 1 : 0 })}%`;
}

function figure(label, value, note) {
  return el("div", { className: "cf-figure" }, el("span", { className: "muted" }, label), el("b", {}, value), note ? el("small", { className: "muted" }, note) : null);
}

// A list with a faint bar under each row showing its share of the top one.
function ranked(title, list, row, empty) {
  const box = el("div", { className: "cf-list" }, el("h4", {}, title));
  if (!list) return box;
  if (list.error) { box.append(el("p", { className: "muted" }, `⚠ ${list.error}`)); return box; }
  if (!list.items.length) { box.append(el("p", { className: "muted" }, empty)); return box; }
  const top = Math.max(...list.items.map(i => i.count), 1);
  box.append(el("ol", {}, ...list.items.map(item => {
    const [name, title] = row(item);
    const li = el("li", { title: title || name }, el("span", {}, name), el("span", { className: "muted" }, count(item.count)));
    li.style.setProperty("--share", `${Math.max(2, 100 * item.count / top)}%`);
    return li;
  })));
  return box;
}

function security(s) {
  const box = el("div", { className: "cf-list cf-security" }, el("h4", {}, "Security events"));
  if (!s) return box;
  if (s.error) { box.append(el("p", { className: "muted" }, `⚠ ${s.error}`)); return box; }
  if (!s.count) { box.append(el("p", { className: "muted" }, "None: nothing was blocked or challenged.")); return box; }
  box.append(el("p", {}, Object.entries(s.kinds).sort((a, b) => b[1] - a[1]).map(([k, n]) => `${k} ${count(n)}`).join(" · ")),
    el("ol", { className: "events" }, ...s.recent.map(e => el("li", { title: [e.host, e.path].filter(Boolean).join("") },
      el("div", {}, el("span", { className: "muted" }, e.ts ? clock(e.ts, true) : ""), " ", el("b", {}, e.action), e.source ? ` by ${e.source}` : ""),
      el("div", { className: "muted" }, country(e.country), " · ", el("code", {}, e.path || "/"))))));
  return box;
}

function zoneCard(z, data) {
  const t = z.totals, lists = z.lists || {}, sec = lists.security;
  const card = el("article", { className: "card cf-zone" });
  const read = z.updated ? `read ${ago(data.now - z.updated)}` : "not read yet";
  card.append(el("div", { className: "heading" }, el("h3", {}, z.domain), el("span", { className: "muted" }, read)));
  if (z.error) card.append(el("div", { className: "message" }, `⚠ Couldn't read Cloudflare: ${z.error}`,
    z.updated ? ` (these figures are from ${ago(data.now - z.updated)})` : ""));
  if (!t) { if (!z.error) card.append(el("p", { className: "muted" }, "Reading…")); return card; }
  card.append(el("p", { className: "cf-when muted" }, "Last 24 hours"), el("div", { className: "cf-figures" },
    figure("Requests", count(t.requests)),
    figure("Visits", count(t.visits), "arrivals from elsewhere"),
    figure("Data sent", format(t.bytes, "B")),
    figure("From Cloudflare's cache", share(t.cached, t.requests)),
    figure("Server errors", count(t.errors), t.errors ? share(t.errors, t.requests) : null),
    figure("Security events", sec && !sec.error ? `${count(sec.count)}${sec.more ? "+" : ""}` : "–")));
  const series = [{ key: "requests", label: "Requests", color: "var(--if0)" }, { key: "visits", label: "Visits", color: "var(--if2)" }]
    .map(s => ({ ...s, points: z.series[s.key] ?? [] }));
  const range = CF_RANGES.find(r => r[0] === cf.hours)[1];
  card.append(el("h4", {}, data.bucket > 3600 ? `Per hour (averaged over ${data.bucket / 3600} hours)` : "Per hour"),
    series[0].points.length ? legend(series) : null,
    series[0].points.length ? lineChart(series, { ...data, unit: "", height: 150, range: [0, 10], label: `Requests and visits per hour to ${z.domain}, last ${range}` })
      : el("p", { className: "muted" }, "Each hour's figures appear here once it's over."),
    series[0].points.length ? chartTable(series, "") : null);
  const hostCount = new Set((lists.pages?.items || []).map(p => p.host)).size;
  card.append(el("div", { className: "cf-lists" },
    ranked(lists.pages_only === false ? "Most requested" : "Most viewed pages", lists.pages,
      p => [hostCount > 1 ? `${p.host}${p.path}` : p.path || "/", `${p.host}${p.path}`], "No pages viewed."),
    ranked("Countries", lists.countries, c => [country(c.country)], "No visitors."),
    ranked("Answers", lists.answers, a => [`${a.status} ${ANSWERS[a.status] ?? ""}`.trim()], "No requests."),
    security(sec)));
  return card;
}

function cfRanges() {
  $("cf-ranges").replaceChildren(...CF_RANGES.map(([h, label]) => el("button", {
    "aria-pressed": String(h === cf.hours), onclick: () => { cf.hours = h; cf.shown = null; cfRanges(); cfRefresh(); } }, label)));
}

async function cfRefresh() {
  try {
    const data = await api("/api/cloudflare", { hours: cf.hours });
    $("cloudflare").hidden = !data.enabled;
    if (!data.enabled) return;
    // Drawn again only when there's a new reading, so a graph being read isn't redrawn under the pointer.
    const key = JSON.stringify([cf.hours, data.zones.map(z => [z.updated, z.failed])]);
    if (key === cf.shown) return;
    cf.shown = key;
    $("zones").replaceChildren(...data.zones.map(z => zoneCard(z, data)));
  } catch (error) {
    $("zones").replaceChildren(el("div", { className: "message" }, `⚠ ${error.message}`));
  }
}

$("cf-mark").replaceChildren(vendorIcon("cloudflare"));
cfRanges();
every(60000, cfRefresh);
