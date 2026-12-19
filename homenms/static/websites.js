"use strict";
// Web pages checked from here: icon, name, how often they answered, and up or down. Click one for its response times.
const RANGES = [[1, "1 hour"], [6, "6 hours"], [24, "24 hours"], [168, "7 days"]];
const WINDOWS = [[24, "24 hours"], [168, "7 days"], [720, "30 days"]];  // availability
const open = { name: null, hours: 24 };
let sites = [], available = { now: 0, devices: {} };
let siteWanted = wantedCard("site");  // arriving from the Home page's alarm
const badge = status => el("span", { className: `status ${status}` }, el("i", { "aria-hidden": "true" }, STATUS[status][0]), STATUS[status][1]);
const latency = d => d.metrics.find(m => m.key === "http.latency");

function icon(d) {
  // The site's own icon, or its first letter if it has none (or hasn't been fetched yet).
  const letter = el("span", { className: "letter", "aria-hidden": "true" }, d.name.trim()[0]?.toUpperCase() ?? "?");
  const img = el("img", { src: `/api/favicon?${new URLSearchParams({ device: d.name, v: Math.floor(Date.now() / 3600000) })}`, alt: "", width: 24, height: 24 });
  img.addEventListener("error", () => img.replaceWith(letter));
  return el("span", { className: "favicon" }, img);
}

// --- availability: the share of checks a site answered ---
// Never rounded up to 100% while it missed a check.
function percent(a) {
  if (a.up === a.checks) return "100%";
  const p = 100 * a.up / a.checks;
  return p >= 99 ? `${(Math.floor(p * 100) / 100).toFixed(2)}%` : `${(Math.floor(p * 10) / 10).toFixed(1)}%`;
}
const span = s => s < 5400 ? `${Math.max(1, Math.round(s / 60))} min` : s < 172800 ? `${Math.round(s / 3600)} hours` : `${Math.round(s / 86400)} days`;
// The checks in the last day, week or 30 days, and what time they cover: less, for a site added since.
function within(d, hours) {
  const a = available.devices[d.name]?.[hours];
  if (!a?.checks) return null;
  const seconds = available.now - a.since, whole = seconds >= hours * 3600 * 0.98 - 3600;
  return { ...a, text: whole ? WINDOWS.find(w => w[0] === hours)[1] : span(seconds) };
}
function cloudflareMark() {  // the site's answers came through Cloudflare
  const mark = vendorIcon("cloudflare", true);
  mark?.setAttribute("aria-label", "through Cloudflare");
  return mark && el("span", { className: "via", title: "Goes through Cloudflare" }, mark);
}

function row(d) {
  const time = latency(d), expanded = open.name === d.name, month = within(d, 720);
  const button = el("button", { className: "site", "aria-expanded": String(expanded), onclick: () => toggle(d.name) },
    icon(d),
    el("span", { className: "about" }, el("span", { className: "name" }, d.name, d.facts?.Through === "Cloudflare" ? cloudflareMark() : null),
      el("span", { className: "muted" }, (d.url || d.host).replace(/^https?:\/\//, "").replace(/\/$/, ""),
        d.status === "down" && d.checks[0]?.error ? el("span", { className: "problem" }, ` · ${d.checks[0].error}`) : null)),
    el("span", { className: "figure", title: month ? `Answered ${month.up.toLocaleString()} of ${month.checks.toLocaleString()} checks in the last ${month.text}` : "" },
      el("b", {}, month ? percent(month) : "–"), el("small", {}, month ? `available, ${month.text}` : "available")),
    el("span", { className: "figure latency" }, el("b", {}, d.status === "down" || !time ? "–" : format(time.value, "ms")), el("small", {}, "to answer")),
    badge(d.status));
  const item = el("li", { className: expanded ? "open" : "" }, button);
  item.dataset.name = d.name;
  if (expanded) item.append(details(d));
  return item;
}

function details(d) {
  const box = el("div", { className: "more" });
  const failed = d.checks.find(c => !c.ok);
  const facts = [["Problem", failed?.error], ...["Answer", "Blocked by", "Sends you to", "Certificate", "Server"].map(k => [k, d.facts[k]]),
    ["Last checked", d.last_poll ? ago(Date.now() / 1000 - d.last_poll) : "never"], ["Checked every", `${d.poll_interval}s`]].filter(([, v]) => v);
  const ranges = el("div", { className: "segmented", role: "group", "aria-label": "Time range" }, ...RANGES.map(([hours, label]) =>
    el("button", { "aria-pressed": String(hours === open.hours), onclick: () => { open.hours = hours; render(); } }, label)));
  const chart = el("div", {}, el("div", { className: "muted" }, "Loading…"));
  // Each time once: a site added three days ago has the same three days in its week and its 30 days.
  const windows = WINDOWS.map(([hours]) => within(d, hours)).filter((a, i, all) => a && all.findIndex(b => b?.text === a.text) === i);
  const availability = windows.length ? el("div", { className: "availability" }, ...windows.map(a => el("div", {},
    el("b", {}, percent(a)), el("span", { className: "muted" }, ` last ${a.text}`),
    el("div", { className: "muted small" }, a.up === a.checks ? `all ${a.checks.toLocaleString()} checks answered`
      : `down about ${span((a.checks - a.up) * d.poll_interval)} (${(a.checks - a.up).toLocaleString()} of ${a.checks.toLocaleString()} checks)`)))) : null;
  box.append(el("div", { className: "alerts-wrap" }, ...d.alerts.filter(a => !a.includes("check failed")).map(a => el("div", { className: "message warn" }, a))),
    ...(availability ? [el("h3", {}, "Availability"), availability] : []),
    el("h3", {}, "Response time"), ranges, chart, el("dl", { className: "facts" }, ...facts.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])));
  // The worst status in each stretch of time: any check that found it down shades that stretch.
  api("/api/history", { device: d.name, metric: ["http.latency", "status"], worst: ["status"], hours: open.hours }).then(data => {
    const series = [{ key: "http.latency", label: "Response time", color: "var(--if0)", points: data.series["http.latency"] ?? [] }];
    const down = (data.series.status ?? []).map(([t, v]) => [t, v === 0 ? 1 : 0]);
    const shown = down.some(p => p[1]) ? [...series, { label: "Down", color: "var(--critical)", band: true, points: down, tip: v => v > 0 ? "" : null }] : series;
    chart.replaceChildren(...[legend(shown)].filter(Boolean), series[0].points.length
      ? lineChart(shown, { ...data, unit: "ms", height: 160, label: `Response time of ${d.name}` })
      : el("div", { className: "muted" }, "No answers in this time."), chartTable(series, "ms"));
  }).catch(error => chart.replaceChildren(el("div", { className: "message" }, error.message)));
  return box;
}

function toggle(name) {
  open.name = open.name === name ? null : name;
  render();
}

function render() {
  const list = $("sites");
  if (!sites.length) {
    list.replaceChildren(el("li", { className: "empty muted" }, "No websites yet. Add them on the Admin page."));
    return;
  }
  const focused = document.activeElement?.closest?.("li")?.dataset.name;
  list.replaceChildren(...sites.map(row));
  if (focused) [...list.children].find(li => li.dataset.name === focused)?.querySelector("button.site")?.focus();
}

async function refresh() {
  const summary = $("summary");
  try {
    const data = await api("/api/devices");
    const fresh = data.devices.filter(d => d.type === "website");
    // Redraw only when something changed, so an open graph isn't reloaded for nothing.
    const key = d => [d.name, d.status, d.last_poll];
    if (JSON.stringify(fresh.map(key)) === JSON.stringify(sites.map(key))) return;
    if (fresh.length) available = await api("/api/availability", { device: fresh.map(d => d.name) });
    sites = fresh;
    const count = s => sites.filter(d => d.status === s).length;
    summary.className = "";
    summary.textContent = [`${count("up")} up`, count("warning") && `${count("warning")} warning`, count("down") && `${count("down")} down`,
      count("pending") && `${count("pending")} checking`].filter(Boolean).join(" · ");
    render();
    const wanted = siteWanted && [...$("sites").children].find(li => li.dataset.name === siteWanted);
    if (wanted) { siteWanted = null; flashCard(wanted); }
  } catch (error) {
    summary.className = "error";
    summary.textContent = `⚠ Not updating: can't reach the server (${error.message})`;
  }
}
every(30000, refresh);
