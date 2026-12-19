"use strict";
// The computer this app runs on: its history over the last day or week (the main thing), with what it reads now in
// the graphs' keys; the temperature, which opens its own history; and its log.
const RANGES = [[24, "24 hours"], [168, "7 days"]];
const COLORS = ["var(--if0)", "var(--if1)", "var(--if2)", "var(--if6)", "var(--if4)", "var(--if3)"];
let hours = 24, info = null, drawn = "", logSources = [];

const bytes = n => format(n, "B");
const metric = key => info.state.metrics.find(m => m.key === key);
const limitOf = key => info.limits[key];

// A bar for a share of something, with a mark where its limit is.
function usage(percent, limit, label) {
  const over = limit != null && percent >= limit;
  return el("div", { className: `usage${over ? " over" : ""}`, role: "meter", "aria-valuemin": 0, "aria-valuemax": 100,
    "aria-valuenow": Math.round(percent), "aria-label": label },
    el("div", { className: "fill", style: { width: `${Math.min(100, Math.max(0, percent))}%` } }),
    limit != null ? el("div", { className: "limit", style: { left: `${Math.min(100, limit)}%` }, title: `Limit ${limit}%` }) : null);
}
const limitText = (key, unit = "%") => limitOf(key) == null ? "No limit set" : `Limit ${format(limitOf(key), unit)}`;
function tile(title, value, over, ...rest) {
  return el("article", { className: `card now-tile${over ? " over" : ""}` }, el("h3", {}, title),
    el("div", { className: "big" }, value, over ? el("span", { className: "flag" }, " over its limit") : null), ...rest.filter(Boolean));
}

// The temperature, beside the computer's name: a bar against its limit, and its history in a popup.
function showNow() {
  const temperature = metric("temperature"), cards = [];
  if (temperature) {
    const t = tile("Temperature", `${Math.round(temperature.value)} °C`, temperature.warn,
      usage(temperature.value, limitOf("temperature"), "Temperature, out of 100 °C"),
      el("p", { className: "muted" }, limitText("temperature", "°C") + (temperature.value >= 80 ? " · a Raspberry Pi slows itself down from 80 °C" : "")));
    t.querySelector("h3").append(el("span", { className: "more" }, "History ›"));
    // The whole tile opens the popup, by mouse or keyboard.
    Object.assign(t, { tabIndex: 0, title: "Show the temperature over time", onclick: openTemperature,
      onkeydown: event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); openTemperature(); } } });
    t.classList.add("opens");
    t.setAttribute("role", "button");
    t.setAttribute("aria-haspopup", "dialog");
    t.dataset.key = "temperature";
    cards.push(t);
  }
  const focused = document.activeElement?.dataset?.key;  // redrawn every 10 seconds: keep the keyboard's place
  $("now").replaceChildren(...cards);
  if (focused) $("now").querySelector(`[data-key="${focused}"]`)?.focus();
}

// --- temperature over time, in a popup from its tile ---
let temperatureHours = 24;
async function showTemperature() {
  $("temperature-ranges").replaceChildren(...RANGES.map(([h, label]) => el("button", {
    "aria-pressed": String(h === temperatureHours), onclick: () => { temperatureHours = h; showTemperature().catch(() => {}); } }, label)));
  const now = metric("temperature");
  $("temperature-now").textContent = now ? `${Math.round(now.value)} °C now` : "";
  const data = await api("/api/history", { device: info.name, metric: ["temperature"], hours: temperatureHours });
  const points = data.series.temperature ?? [], values = points.map(p => p[1]);
  const series = [{ key: "temperature", label: "Temperature", color: "var(--out)", points }, ...limitLine(data, limitOf("temperature"), "°C")];
  const span = RANGES.find(r => r[0] === temperatureHours)[1];
  $("temperature-chart").replaceChildren(...[legend(series)].filter(Boolean),
    lineChart(series, { ...data, unit: "°C", height: 240, label: `Temperature, last ${span}` }), chartTable(series.slice(0, 1), "°C"));
  const round = v => `${Math.round(v)} °C`;
  $("temperature-note").textContent = [values.length > 1 && `Over the last ${span}: highest ${round(Math.max(...values))}, lowest ${round(Math.min(...values))},`
    + ` average ${round(values.reduce((a, b) => a + b, 0) / values.length)}.`, "A Raspberry Pi slows itself down from 80 °C."].filter(Boolean).join(" ");
}
function openTemperature() {
  $("temperature").showModal();
  showTemperature().catch(error => $("temperature-chart").replaceChildren(el("div", { className: "message" }, error.message)));
}
$("temperature").querySelector(".close").addEventListener("click", () => $("temperature").close());
$("temperature").addEventListener("click", event => { if (event.target === $("temperature")) $("temperature").close(); });  // outside it

function showAbout() {
  const a = info.details.about || {}, state = info.state;
  $("server-name").textContent = info.name;
  $("server-logo").replaceChildren(...[state.vendor && vendorIcon(state.vendor)].filter(Boolean));
  $("server-state").textContent = { up: "● All well", warning: "⚠ Over a limit", down: "✕ Not reading", pending: "Starting…" }[state.status] ?? state.status;
  $("server-state").className = state.status === "warning" ? "warn-text" : "muted";
  $("about").textContent = [a.Model, a.System, a.Uptime && `up ${a.Uptime}`, a.Python && `Python ${a.Python}`,
    a["App memory"] && `this app uses ${a["App memory"]}`, a.Database && `database ${a.Database}`, state.facts.Note].filter(Boolean).join(" · ");
  $("alerts").replaceChildren(...state.alerts.map(text => el("li", {}, `⚠ ${text}`)));
  $("alerts").hidden = !state.alerts.length;
}

// --- history: graphs as tiles, to move, widen and hide as on the Nerd Zone ---
const list = words => words.length < 2 ? words.join("") : `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
const capital = text => text.charAt(0).toUpperCase() + text.slice(1);
function limitLine(data, value, unit, name = "Limit") {
  if (value == null) return [];
  const points = [];
  for (let t = Math.ceil(data.since / data.bucket) * data.bucket; t <= data.now; t += data.bucket) points.push([t, value]);
  return [{ label: `${name} (${format(value, unit)})`, color: "var(--critical)", dashed: true, points }];
}
// Everything measured in percent on one graph: CPU, memory, swap and each disk, each in a colour of its own
// (kept by what it is, so it doesn't change when a reading comes or goes). One red line per limit: a limit
// shared by all is just "Limit"; different ones are named after whose they are.
function percentGraph(s, keys) {
  const disks = s.metrics.filter(m => m.group === "storage");
  const share = where => (info.details.disks || []).some(x => x.where === where && x.network);
  const series = [["cpu", "CPU"], ["memory", "Memory"], ["swap", "Swap"]].map(([key, label], n) => ({ key, label, color: COLORS[n] }))
    .filter(x => keys.has(x.key))
    .concat(disks.map((m, i) => ({ key: m.key, label: `${share(m.label) ? "Share" : "Disk"} ${m.label}`, color: COLORS[(3 + i) % COLORS.length] })));
  const kinds = [["cpu", "CPU", "CPU"], ["memory", "memory", "memory"], ["disk", "disk", "disks"]]
    .filter(([kind]) => kind === "disk" ? disks.length : keys.has(kind));
  const byValue = new Map();
  for (const [kind, word] of kinds) if (limitOf(kind) != null) byValue.set(limitOf(kind), [...(byValue.get(limitOf(kind)) || []), word]);
  const limits = [...byValue].map(([value, words]) => ({ value,
    name: byValue.size === 1 && words.length === kinds.length ? "Limit" : `${capital(list(words))} limit` }));
  // A share that has stopped answering has no reading to draw.
  const notes = (info.details.disks || []).filter(x => x.error).map(x => `⚠ ${x.where}: ${x.error}.`);
  return { id: "percent", title: capital(list(kinds.map(k => k[2]))), unit: "%", series, limits, notes };
}
// What a reading's key says on hover: the sizes behind a percentage, the load behind the CPU.
function detailOf(key) {
  const d = info.details;
  if (key === "cpu") return d.load?.length ? `Load ${d.load.map(n => n.toFixed(2)).join(" · ")} (${d.cores} cores)` : "";
  if (key === "memory" || key === "swap") return d[key] ? `${bytes(d[key].used)} of ${bytes(d[key].total)} in use` : "";
  if (key.startsWith("storage.")) {
    const x = (d.disks || []).find(x => `storage.${x.where}` === key);
    return x?.used != null ? `${bytes(x.used)} used of ${bytes(x.total)}${x.network ? " · a network share" : ""}` : "";
  }
  const i = key.startsWith("if.") && info.state.interfaces.find(i => key === `if.${i.name}.in` || key === `if.${i.name}.out`);
  return i?.speed ? `${format(i.speed, "bps")} link` : "";
}
// The graph's key, with each reading as it is now: redrawn every 10 seconds, the graph itself every minute.
function showKey(t) {
  t.key.replaceChildren(...t.series.map(x => {
    const m = x.key && metric(x.key);
    return el("span", { title: x.key ? detailOf(x.key) : "" },
      el("span", { className: `key${x.dashed ? " dashed" : ""}`, style: x.dashed ? { color: x.color } : { background: x.color } }), x.label,
      m ? el("b", { className: m.warn ? "warn-text" : "" }, ` ${m.unit === "%" ? `${Math.round(m.value)}%` : format(m.value, m.unit)}${m.warn ? " ⚠" : ""}`) : null);
  }));
}
async function showGraphs() {
  const s = info.state, keys = new Set(s.metrics.map(m => m.key));
  const graphs = [];
  if (keys.has("cpu") || keys.has("memory") || s.metrics.some(m => m.group === "storage")) graphs.push(percentGraph(s, keys));
  // Every connection on one graph: a colour each (kept by its place in the list, so it doesn't change with the range), out dashed.
  if (s.interfaces.length) graphs.push({ id: "network", title: "Network", unit: "bps", network: true,
    series: s.interfaces.flatMap((i, n) => [
      { key: `if.${i.name}.in`, label: `${i.name} ↓ in`, color: COLORS[n % COLORS.length], name: i.name },
      { key: `if.${i.name}.out`, label: `${i.name} ↑ out`, color: COLORS[n % COLORS.length], dashed: true, name: i.name }]),
    limits: [{ value: limitOf("traffic") == null ? null : limitOf("traffic") * 1e6 }], notes: [] });
  removeTiles("graph/", graphs.map(g => `graph/${g.id}`));
  const data = await api("/api/history", { device: info.name, metric: graphs.flatMap(g => g.series.map(x => x.key)), hours });
  graphs.forEach((g, rank) => {
    let series = g.series.map(x => ({ ...x, points: data.series[x.key] ?? [] })), idle = [];
    if (g.network) {  // a connection that moved nothing in this time (Wi-Fi switched off, say) is only named underneath
      const moved = name => series.some(x => x.name === name && x.points.some(p => p[1] > 0));
      const names = [...new Set(series.map(x => x.name))];
      idle = names.filter(name => !moved(name));
      if (idle.length === names.length) idle = [];  // all quiet: show them all at zero
      else series = series.filter(x => !idle.includes(x.name));
    }
    // A traffic limit far above the traffic would squash it flat along the bottom: it's named instead.
    const peak = Math.max(0, ...series.flatMap(x => x.points.map(p => p[1])));
    const traffic = g.network ? g.limits[0].value : null, offTop = traffic != null && peak < traffic / 2;
    if (!offTop) series.push(...g.limits.flatMap(l => limitLine(data, l.value, g.unit, l.name)));
    const state = name => s.interfaces.find(i => i.name === name)?.state;
    const notes = [...g.notes,
      idle.length && `Nothing through ${list(idle.map(name => state(name) && state(name) !== "up" ? `${name} (${state(name)})` : name))} in this time.`,
      offTop && `Nothing came near the limit (${format(traffic, g.unit)} each way).`].filter(Boolean);
    const t = getTile(`graph/${g.id}`, rank, { width: 2, most: 4 });
    t.series = series;
    t.key = el("div", { className: "legend" });
    showKey(t);
    t.title.replaceChildren(el("div", {}, el("div", { className: "name", style: { cursor: "default" } }, g.title)));
    t.body.replaceChildren(t.key,
      lineChart(series, { ...data, unit: g.unit, height: 240, label: `${g.title}, last ${RANGES.find(r => r[0] === hours)[1]}` }),
      ...(notes.length ? [el("p", { className: "muted small" }, notes.join(" "))] : []));
  });
}
function showRanges() {
  $("ranges").replaceChildren(...RANGES.map(([h, label]) => el("button", {
    "aria-pressed": String(h === hours), onclick: () => { hours = h; showRanges(); showGraphs(); } }, label)));
}

// --- the log ---
async function refreshLog() {
  logSources = (await api("/api/logs/sources")).filter(s => s.page === "server");
  $("viewer").hidden = !logSources.length;
  if (!logSources.length) return;
  if (!view.source || !logSources.some(s => s.id === view.source.id)) openViewer(logSources[0]);
  else await tickViewer(logSources);
}

async function refresh() {
  try {
    info = await api("/api/system");
    $("summary").className = "";
    if (!info.enabled) {
      $("content").hidden = true;
      $("summary").textContent = "Watching this computer is turned off. Turn it on under This server on the Admin page.";
      return;
    }
    $("summary").textContent = "";
    $("content").hidden = false;
    showAbout();
    showNow();
    for (const t of tiles.values()) if (t.key) showKey(t);  // the readings now, in the graphs' keys
    // Drawn again each minute, or as soon as there's a new kind of reading (the CPU needs two to measure).
    const kinds = JSON.stringify(info.state.metrics.map(m => m.key).sort());
    if (kinds !== drawn) { drawn = kinds; showRanges(); await showGraphs(); }
  } catch (error) {
    $("summary").className = "error";
    $("summary").textContent = `⚠ Not updating: can't reach the server (${error.message})`;
  }
}
every(10000, refresh);
setInterval(() => {
  if (!info?.enabled) return;
  showGraphs().catch(() => {});
  if ($("temperature").open) showTemperature().catch(() => {});
}, 60000);
every(2000, async () => { try { if (info?.enabled) await refreshLog(); } catch { /* next time */ } });
