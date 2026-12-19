"use strict";
// The computer this app runs on: its readings now, against their limits, their history, and its log.
const RANGES = [[1, "1 hour"], [6, "6 hours"], [24, "24 hours"], [168, "7 days"], [720, "30 days"]];
const COLORS = ["var(--if0)", "var(--if1)", "var(--if2)", "var(--if6)", "var(--if4)", "var(--if3)"];
let hours = 6, info = null, drawn = "", logSources = [];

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

function showNow() {
  const tiles = [], d = info.details, cpu = metric("cpu"), memory = metric("memory"), temperature = metric("temperature");
  if (cpu) tiles.push(tile("CPU", `${Math.round(cpu.value)}%`, cpu.warn, usage(cpu.value, limitOf("cpu"), "CPU in use"),
    el("p", { className: "muted" }, [d.load?.length ? `Load ${d.load.map(n => n.toFixed(2)).join(" · ")} (${d.cores} cores)` : null, limitText("cpu")].filter(Boolean).join(" · "))));
  else if (d.load?.length) tiles.push(tile("Load", d.load[0].toFixed(2), false, el("p", { className: "muted" }, `${d.cores} cores · CPU is measured on Linux only`)));
  if (memory) tiles.push(tile("Memory", `${Math.round(memory.value)}%`, memory.warn, usage(memory.value, limitOf("memory"), "Memory in use"),
    el("p", { className: "muted" }, [d.memory && `${bytes(d.memory.used)} of ${bytes(d.memory.total)}`,
      d.swap && `swap ${bytes(d.swap.used)} of ${bytes(d.swap.total)}`, limitText("memory")].filter(Boolean).join(" · "))));
  if (temperature) tiles.push(tile("Temperature", `${Math.round(temperature.value)} °C`, temperature.warn,
    usage(temperature.value, limitOf("temperature"), "Temperature, out of 100 °C"),
    el("p", { className: "muted" }, limitText("temperature", "°C") + (temperature.value >= 80 ? " · a Raspberry Pi slows itself down from 80 °C" : ""))));
  const ifaces = info.state.interfaces;
  if (ifaces.length) tiles.push(tile("Network", ifaces.length === 1 ? (ifaces[0].in == null ? "…" : `↓ ${format(ifaces[0].in, "bps")}`) : `${ifaces.length} connections`, false,
    el("ul", { className: "plain" }, ...ifaces.map(i => el("li", {}, el("b", {}, i.name), ` ${i.state === "up" ? "" : `(${i.state}) `}`,
      i.in == null ? "measuring…" : `↓ ${format(i.in, "bps")} · ↑ ${format(i.out, "bps")}`, i.speed ? el("span", { className: "muted" }, ` · ${format(i.speed, "bps")} link`) : null))),
    el("p", { className: "muted" }, limitOf("traffic") == null ? "No limit set" : `Limit ${limitOf("traffic")} Mbit/s each way`)));
  if (d.disks?.length) tiles.push(tile("Disks", d.disks.length === 1 && d.disks[0].percent != null ? `${Math.round(d.disks[0].percent)}% full` : `${d.disks.length} disks`,
    d.disks.some(x => x.over),
    el("div", { className: "meters" }, ...d.disks.map(x => el("div", {},
      el("div", { className: "row" }, el("span", { title: x.where }, x.where, x.network ? el("span", { className: "muted" }, " (share)") : null),
        el("b", {}, x.error ? `⚠ ${x.error}` : `${Math.round(x.percent)}%`)),
      x.error ? null : usage(x.percent, limitOf("disk"), `${x.where} full`),
      x.error ? null : el("div", { className: "muted small" }, `${bytes(x.used)} used of ${bytes(x.used + x.free)}`)))),
    el("p", { className: "muted" }, limitText("disk"))));
  $("now").replaceChildren(...tiles);
}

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

// --- history ---
function limitLine(data, value, unit, name = "Limit", color = "var(--critical)") {
  if (value == null) return [];
  const points = [];
  for (let t = Math.ceil(data.since / data.bucket) * data.bucket; t <= data.now; t += data.bucket) points.push([t, value]);
  return [{ label: `${name} (${format(value, unit)})`, color, dashed: true, points }];
}
async function showGraphs() {
  const s = info.state, keys = new Set(s.metrics.map(m => m.key));
  const graphs = [];
  // CPU and memory together, across the whole row, each in a colour of its own. The same limit for both is
  // one red line; two different ones are drawn in their reading's colour, so you can tell which is which.
  const busy = [["cpu", "CPU"], ["memory", "Memory"], ["swap", "Swap"]].map(([key, label], n) => ({ key, label, color: COLORS[n] }))
    .filter(x => keys.has(x.key));
  if (keys.has("cpu") || keys.has("memory")) {
    const limited = busy.filter(x => x.key !== "swap" && limitOf(x.key) != null);
    const same = limited.length === 2 && limitOf("cpu") === limitOf("memory");
    graphs.push({ title: keys.has("cpu") && keys.has("memory") ? "CPU and memory" : keys.has("cpu") ? "CPU" : "Memory",
      unit: "%", whole: true, series: busy,
      limits: same ? [{ value: limitOf("cpu") }] : limited.map(x => ({ value: limitOf(x.key), name: `${x.label} limit`,
        color: limited.length === 2 ? x.color : undefined })) });
  }
  if (keys.has("temperature")) graphs.push({ title: "Temperature", unit: "°C", series: [{ key: "temperature", label: "Temperature", color: "var(--out)" }], limit: limitOf("temperature") });
  const disks = s.metrics.filter(m => m.group === "storage");
  if (disks.length) graphs.push({ title: "Disks", unit: "%", series: disks.map((m, i) => ({ key: m.key, label: m.label, color: COLORS[i % COLORS.length] })), limit: limitOf("disk") });
  // Last, as it takes the whole row. Every connection on one graph: a colour each (kept by its place in the list, so it doesn't change with the range), out dashed.
  if (s.interfaces.length) graphs.push({ title: "Network", unit: "bps", network: true, whole: true,
    series: s.interfaces.flatMap((i, n) => [
      { key: `if.${i.name}.in`, label: `${i.name} ↓ in`, color: COLORS[n % COLORS.length], name: i.name },
      { key: `if.${i.name}.out`, label: `${i.name} ↑ out`, color: COLORS[n % COLORS.length], dashed: true, name: i.name }]),
    limit: limitOf("traffic") == null ? null : limitOf("traffic") * 1e6 });
  const data = await api("/api/history", { device: info.name, metric: graphs.flatMap(g => g.series.map(x => x.key)), hours });
  const boxes = graphs.map(g => {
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
    const offTop = g.network && g.limit != null && peak < g.limit / 2;
    if (!offTop) series.push(...(g.limits || [{ value: g.limit }]).flatMap(l => limitLine(data, l.value, g.unit, l.name, l.color)));
    const notes = [idle.length && `Nothing through ${idle.join(" or ")} in this time.`,
      offTop && `Nothing came near the limit (${format(g.limit, g.unit)} each way).`].filter(Boolean);
    return el("article", { className: `card${g.whole ? " whole" : ""}` }, el("h3", {}, g.title), ...[legend(series)].filter(Boolean),
      lineChart(series, { ...data, unit: g.unit, height: g.whole ? 200 : 150, label: `${g.title}, last ${RANGES.find(r => r[0] === hours)[1]}` }),
      ...(notes.length ? [el("p", { className: "muted small" }, notes.join(" "))] : []));
  });
  $("graphs").replaceChildren(...boxes);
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
    // Drawn again each minute, or as soon as there's a new kind of reading (the CPU needs two to measure).
    const kinds = JSON.stringify(info.state.metrics.map(m => m.key).sort());
    if (kinds !== drawn) { drawn = kinds; showRanges(); await showGraphs(); }
  } catch (error) {
    $("summary").className = "error";
    $("summary").textContent = `⚠ Not updating: can't reach the server (${error.message})`;
  }
}
every(10000, refresh);
setInterval(() => { if (info?.enabled) showGraphs().catch(() => {}); }, 60000);
every(2000, async () => { try { if (info?.enabled) await refreshLog(); } catch { /* next time */ } });
