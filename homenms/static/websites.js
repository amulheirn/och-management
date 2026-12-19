"use strict";
// Web pages checked from here: icon, name and up or down. Click one for its response times.
const RANGES = [[1, "1 hour"], [6, "6 hours"], [24, "24 hours"], [168, "7 days"]];
const open = { name: null, hours: 24 };
let sites = [];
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

function row(d) {
  const time = latency(d), expanded = open.name === d.name;
  const button = el("button", { className: "site", "aria-expanded": String(expanded), onclick: () => toggle(d.name) },
    icon(d),
    el("span", { className: "about" }, el("span", { className: "name" }, d.name),
      el("span", { className: "muted" }, (d.url || d.host).replace(/^https?:\/\//, "").replace(/\/$/, ""),
        d.status === "down" && d.checks[0]?.error ? el("span", { className: "problem" }, ` · ${d.checks[0].error}`) : null)),
    el("span", { className: "time" }, d.status === "down" || !time ? "" : format(time.value, "ms")),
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
  box.append(el("div", { className: "alerts-wrap" }, ...d.alerts.filter(a => !a.includes("check failed")).map(a => el("div", { className: "message warn" }, a))),
    ranges, el("h3", {}, "Response time"), chart, el("dl", { className: "facts" }, ...facts.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)])));
  api("/api/history", { device: d.name, metric: ["http.latency"], hours: open.hours }).then(data => {
    const series = [{ key: "http.latency", label: "Response time", color: "var(--if0)", points: data.series["http.latency"] ?? [] }];
    chart.replaceChildren(series[0].points.length
      ? lineChart(series, { ...data, unit: "ms", height: 160, label: `Response time of ${d.name}` })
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
