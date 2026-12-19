"use strict";
// Device data and log lines are untrusted: they only ever reach the page as text nodes.
const $ = id => document.getElementById(id);
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "style") Object.assign(node.style, v);
    else if (k.includes("-") || k === "role") node.setAttribute(k, v);
    else node[k] = v;
  }
  node.append(...children.filter(c => c != null));
  return node;
}
// Bring a card into view and flash it, as when arriving from the Home page's alarm.
function flashCard(node) {
  node.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  node.classList.remove("flash");
  void node.offsetWidth;  // so the animation starts again
  node.classList.add("flash");
  setTimeout(() => node.classList.remove("flash"), 4000);
}
// The name in the address's #device= or #site=, once: the address is tidied straight after.
function wantedCard(key) {
  const name = new URLSearchParams(location.hash.slice(1)).get(key);
  if (name) history.replaceState(null, "", location.pathname + location.search);
  return name;
}
function svg(tag, attrs = {}, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text != null) node.textContent = text;
  return node;
}
// A link to a device's own web page, which opens in a new tab. Only http and https addresses (the config allows no others).
function deviceLink(d) {
  if (!/^https?:\/\//i.test(d.link || "")) return null;
  const icon = svg("svg", { viewBox: "0 0 16 16", width: 14, height: 14, "aria-hidden": "true" });
  icon.append(svg("path", { d: "M9.5 2.5h4v4M13.5 2.5 7.5 8.5M11.5 9.5v3a1 1 0 0 1-1 1h-7a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1h3" }));
  return el("a", { className: "devlink", href: d.link, target: "_blank", rel: "noopener noreferrer", title: `Open ${d.name}'s web page`,
    "aria-label": `Open ${d.name}'s web page`, onclick: event => event.stopPropagation() }, icon);
}
async function api(path, params = {}, signal) {
  const query = new URLSearchParams();
  for (const [k, v] of Object.entries(params))
    for (const item of [v].flat()) if (item != null && item !== "") query.append(k, item);
  const response = await fetch(`${path}?${query}`, { signal });
  if (response.status === 401) location.href = "/login";
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
// Requests that change something; throws the server's own explanation when refused.
async function send(method, path, body) {
  const response = await fetch(path, { method, headers: { "Content-Type": "application/json", "X-HomeNMS": "1" },
    body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : `HTTP ${response.status}`), { status: response.status });
  return data;
}

// --- formatting ---
const TYPES = { firewall: "Firewall", router: "Router / DSL modem", printer: "Printer", camera: "Camera", server: "Server", accesspoint: "Access point", switch: "Network switch", nas: "Storage (NAS)", battery: "Home battery", tv: "TV", alarm: "Alarm hub", car: "Car", website: "Website", other: "Other" };
const STATUS = { up: ["✓", "Up"], warning: ["!", "Warning"], down: ["✕", "Down"], pending: ["…", "Checking"], off: ["–", "Off"] };
function format(value, unit) {
  if (value == null) return "–";
  if (unit === "bps") {
    const units = ["bps", "kbps", "Mbps", "Gbps"];
    let i = 0;
    while (value >= 1000 && i < 3) { value /= 1000; i++; }
    return `${value.toFixed(i && value < 10 ? 1 : 0)} ${units[i]}`;
  }
  if (unit === "B") {
    const units = ["B", "kB", "MB", "GB", "TB"];
    let i = 0;
    while (value >= 1000 && i < 4) { value /= 1000; i++; }
    return `${value.toFixed(i && value < 10 ? 1 : 0)} ${units[i]}`;
  }
  if (unit === "W" && Math.abs(value) >= 1000) return `${(value / 1000).toFixed(2)} kW`;
  const text = value.toLocaleString(undefined, { maximumFractionDigits: Math.abs(value) < 1 ? 2 : Math.abs(value) < 10 ? 1 : 0 });
  return unit === "%" || unit === "/s" ? `${text}${unit}` : unit ? `${text} ${unit}` : text;
}
const clock = (ts, withDay) => new Date(ts * 1000).toLocaleString([], withDay
  ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" } : { hour: "2-digit", minute: "2-digit" });
function ago(seconds) {
  if (seconds < 90) return `${Math.max(0, Math.round(seconds))}s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)}m ago`;
  return seconds < 129600 ? `${Math.round(seconds / 3600)}h ago` : `${Math.round(seconds / 86400)}d ago`;
}

// --- tooltip ---
function showTip(event, title, rows) {
  const tip = $("tooltip");
  // An open modal dialog covers everything outside it, so the tooltip has to live inside.
  (document.querySelector("dialog[open]") || document.body).append(tip);
  tip.replaceChildren(el("div", { className: "muted" }, title), ...rows.map(([value, label, color]) =>
    el("div", {}, color ? el("span", { className: "key", style: { background: color } }) : null, el("b", {}, value), ` ${label}`)));
  tip.hidden = false;
  const box = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(4, Math.min(event.clientX + 14, innerWidth - box.width - 8))}px`;
  tip.style.top = `${Math.max(4, event.clientY - box.height - 12)}px`;
}
const hideTip = () => { $("tooltip").hidden = true; };

// --- line chart: series = [{label, color, points: [[ts, value], ...]}] ---
function niceMax(value, unit) {
  if (unit === "%") return Math.max(100, value);
  if (value <= 0) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 5, 10].find(s => s * power >= value) * power;
}
function lineChart(series, { unit, height, since, now, bucket, label, range }) {  // range: [low, high] to show at least
  const box = el("div", { className: "chart" });
  // A band series (packet loss) isn't a line on the scale: it shades the times when it was above zero.
  const lines = series.filter(s => !s.band), bands = series.filter(s => s.band);
  const points = lines.flatMap(s => s.points);
  if (points.length < 2) {
    box.append(el("div", { className: "empty" }, "Collecting data…"));
    return box;
  }
  const draw = () => {
    const width = box.clientWidth;
    if (!width) return;
    const left = 62, right = 8, top = 8, bottom = 20;
    const start = Math.max(since, Math.min(...points.map(p => p[0]))), end = Math.max(now, start + 1);
    const values = points.map(p => p[1]);
    // Running totals (pages printed) would be a flat line from zero.
    const low = Math.min(...values), high = Math.max(...values);
    let floor = low < 0 ? -niceMax(-low) : unit === "" && low > 0 ? Math.floor(low) : 0;
    let peak = floor > 0 ? Math.max(Math.ceil(high), floor + 2) : floor < 0 && high <= 0 ? 0 : niceMax(high, unit);
    if (range) [floor, peak] = [Math.min(range[0], Math.floor(low / 10) * 10), Math.max(range[1], Math.ceil(high / 10) * 10)];
    const x = ts => left + (Math.max(ts, start) - start) / (end - start) * (width - left - right);
    const y = v => top + (1 - (v - floor) / (peak - floor)) * (height - top - bottom);
    const root = svg("svg", { height, viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": label });
    for (const s of bands) for (const [ts, v] of s.points) if (v > 0 && ts >= start) {
      const x0 = x(ts - bucket / 2), x1 = x(ts + bucket / 2);
      root.append(svg("rect", { class: "band", x: x0.toFixed(1), y: top, width: Math.max(2, x1 - x0).toFixed(1), height: height - top - bottom,
        style: `fill:${s.color}` }));
    }
    // Below zero, the zero line matters more than the halfway one. Skip labels that would touch it.
    const ticks = range ? [floor, (floor + peak) / 2, peak] : floor < 0 ? [0, ...[floor, peak].filter(t => Math.abs(y(t) - y(0)) > 13)] : [floor, (floor + peak) / 2, peak];
    for (const tick of ticks) {
      root.append(svg("line", { class: "gridline", x1: left, x2: width - right, y1: y(tick), y2: y(tick) }),
        svg("text", { x: left - 8, y: y(tick) + 4, "text-anchor": "end" }, format(tick, unit)));
    }
    const long = end - start > 20 * 3600;  // a day's graph starts and ends at the same time of day: give the dates
    root.append(svg("text", { x: left, y: height - 4 }, clock(start, long)),
      svg("text", { x: width - right, y: height - 4, "text-anchor": "end" }, clock(end, long)));
    for (const s of lines) {
      let path = "", last = -Infinity;
      for (const [ts, v] of s.points) {  // break the line where polls were missed
        path += `${ts - last > bucket * 2.5 ? "M" : "L"}${x(ts).toFixed(1)},${y(v).toFixed(1)}`;
        last = ts;
      }
      root.append(svg("path", { d: path, style: `stroke:${s.color}${s.width ? `;stroke-width:${s.width}` : ""}${s.dashed ? ";stroke-dasharray:6 4" : ""}` }));
    }
    const cross = svg("line", { class: "cross", y1: top, y2: height - bottom, visibility: "hidden" });
    root.append(cross);
    const times = [...new Set(points.map(p => p[0]))].sort((a, b) => a - b);
    root.addEventListener("pointermove", event => {
      const at = start + (event.clientX - root.getBoundingClientRect().left - left) / (width - left - right) * (end - start);
      const ts = times.reduce((best, t) => Math.abs(t - at) < Math.abs(best - at) ? t : best);
      cross.setAttribute("x1", x(ts)); cross.setAttribute("x2", x(ts)); cross.setAttribute("visibility", "visible");
      showTip(event, clock(ts, true), series.map(s => {
        const value = s.points.find(p => p[0] === ts)?.[1] ?? (s.band ? 0 : null), text = s.tip ? s.tip(value) : format(value, s.unit ?? unit);
        return text == null ? null : [text, s.label, s.color];  // tip: what to say for a value, or null to say nothing
      }).filter(Boolean));
    });
    root.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); hideTip(); });
    box.replaceChildren(root);
  };
  new ResizeObserver(draw).observe(box);
  return box;
}
// Counts per day: days = [{day: "2026-12-18", value}], value null for a day without readings.
function dailyBars(days, { height = 150, label, what = "pages" }) {
  const box = el("div", { className: "chart daily" });
  const draw = () => {
    const width = box.clientWidth;
    if (!width) return;
    const left = 8, right = 8, top = 18, bottom = 34, gap = 4;
    const slot = (width - left - right) / days.length, peak = Math.max(1, ...days.map(d => d.value || 0));
    const root = svg("svg", { height, viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": label });
    root.append(svg("line", { class: "gridline", x1: left, x2: width - right, y1: height - bottom, y2: height - bottom }));
    days.forEach((d, i) => {
      const x = left + i * slot, date = new Date(`${d.day}T12:00`), wide = slot >= 42 || i % 2 === days.length % 2 || i === days.length - 1;
      const g = svg("g", {});
      if (d.value == null) {
        g.append(svg("text", { x: x + slot / 2, y: height - bottom - 4, "text-anchor": "middle", class: "none" }, "–"));
      } else {
        const h = Math.round(d.value / peak * (height - top - bottom));
        if (h > 0) g.append(svg("rect", { x: x + gap / 2, y: height - bottom - h, width: Math.max(2, slot - gap), height: h, rx: 3, class: "bar" }));
        if (d.value > 0) g.append(svg("text", { x: x + slot / 2, y: height - bottom - h - 5, "text-anchor": "middle", class: "count" }, d.value.toLocaleString()));
      }
      if (wide) {
        g.append(svg("text", { x: x + slot / 2, y: height - bottom + 14, "text-anchor": "middle" }, date.toLocaleDateString([], { weekday: "short" })),
          svg("text", { x: x + slot / 2, y: height - bottom + 27, "text-anchor": "middle" }, date.toLocaleDateString([], { day: "numeric", month: "short" })));
      }
      g.append(svg("rect", { x, y: 0, width: slot, height, fill: "transparent" }));  // a target bigger than the bar
      g.addEventListener("pointermove", event => showTip(event, date.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" }),
        [[d.value == null ? "No readings" : d.value.toLocaleString(), d.value == null ? "" : what]]));
      g.addEventListener("pointerleave", hideTip);
      root.append(g);
    });
    box.replaceChildren(root);
  };
  new ResizeObserver(draw).observe(box);
  return box;
}
const legend = series => series.length < 2 ? null : el("div", { className: "legend" }, ...series.map(s =>
  el("span", { title: s.title || "" }, el("span", { className: `key ${s.band ? "band" : ""}${s.dashed ? " dashed" : ""}`,
    style: s.dashed ? { color: s.color } : { background: s.color, ...(s.width ? { height: `${Math.min(6, s.width)}px`, borderRadius: "2px" } : {}) } }), s.band ? `${s.label} (shaded)` : s.label)));
function chartTable(series, unit) {
  const details = el("details", {}, el("summary", {}, "View as table"));
  details.addEventListener("toggle", () => {
    const times = [...new Set(series.flatMap(s => s.points.map(p => p[0])))].sort((a, b) => b - a);
    const maps = series.map(s => new Map(s.points));
    details.append(el("div", { className: "scroll" }, el("table", {},
      el("tr", {}, el("th", {}, "Time"), ...series.map(s => el("th", { className: "num" }, s.label))),
      ...times.map(t => el("tr", {}, el("td", {}, clock(t, true)),
        ...maps.map((m, i) => el("td", { className: "num" }, format(m.get(t), series[i].unit ?? unit))))))));
  }, { once: true });
  return details;
}
// ways: what each half of the bar means, as [field, label, color].
const DOWN_UP = [["down", "down", "var(--in)"], ["up", "up", "var(--out)"]];
// A long host name loses its first parts, since the end says whose it is: "…r.cloudfront.net".
function shortName(name, key) {
  const parts = name.split(".");
  while (parts.length > 2 && parts.join(".").length + key.length > 36) parts.shift();
  const short = parts.join(".");
  return short === name ? name : `…${short}`;
}
function vpnBadge() {
  const lock = svg("svg", { viewBox: "0 0 12 12", width: 10, height: 10, "aria-hidden": "true" });
  lock.append(svg("path", { d: "M3 5.5V4a3 3 0 0 1 6 0v1.5", fill: "none", stroke: "currentColor", "stroke-width": 1.5 }),
    svg("rect", { x: 1.5, y: 5.5, width: 9, height: 6, rx: 1.2, fill: "currentColor" }));
  return el("span", { className: "vpn" }, lock, "VPN");
}
function talkerList(rows, onPick, ways = DOWN_UP) {
  const total = r => r[ways[0][0]] + r[ways[1][0]];
  const most = Math.max(...rows.map(total));
  return el("div", {}, ...rows.map(r => {
    const what = r.name || r.owner, extra = [r.name && r.owner, r.vpn && "VPN"].filter(Boolean).join(", ");
    const row = el("button", { className: "talker", "aria-label": `${what || r.key}${r.vpn ? " (VPN)" : ""}: ${ways.map(([field, label]) => `${format(r[field], "B")} ${label}`).join(", ")}. Show log lines`,
      onclick: () => { hideTip(); onPick(r.key); } },
      el("div", { className: "row" }, el("span", { className: "who" }, r.vpn ? vpnBadge() : null, r.name ? shortName(r.name, r.key) : what || r.key,
        what ? el("span", { className: "muted" }, ` ${r.key}`) : null), el("span", { className: "num" }, format(total(r), "B"))),
      el("div", { className: "split" }, ...ways.map(([field, , color]) =>
        el("div", { style: { width: `${r[field] / most * 100}%`, background: color } }))));
    row.addEventListener("pointermove", e => showTip(e, (what && what !== r.key ? `${what} (${r.key})` : r.key) + (extra ? ` · ${extra}` : ""),
      ways.map(([field, label, color]) => [format(r[field], "B"), label, color])));
    row.addEventListener("pointerleave", hideTip);
    return row;
  }));
}
const TALKER_KINDS = [["client", "Clients"], ["destination", "Destinations"], ["application", "Applications"]];

// Everything a device can graph, as { id, label, unit, series: [{ key, label, color }] }. An interface's two
// directions share a graph, as do a battery system's power readings. Cards refer to these by id.
const POWER_COLORS = { "power.solar": "var(--if3)", "power.home": "var(--if0)", "power.battery": "var(--if5)", "power.grid": "var(--if6)" };
// Printer supplies are shown in the colour of the ink they hold; anything else (a maintenance box) in grey.
const INKS = [["magenta", "var(--ink-m)"], ["cyan", "var(--ink-c)"], ["yellow", "var(--ink-y)"], ["black", "var(--ink-k)"]];
const inkColor = label => INKS.find(([word]) => label.toLowerCase().includes(word))?.[1] ?? "var(--muted)";
// "Canon Black Ink Tank" -> "Black". The full name stays in tooltips.
function supplyName(label) {
  const short = label.replace(/\b(canon|epson|hp|brother|kyocera|ricoh|xerox|ink|tank|cartridge|toner|bottle|cart)\b/gi, "").replace(/\s+/g, " ").trim();
  return short ? short[0].toUpperCase() + short.slice(1) : label;
}
// Graphs made of several readings that are also graphable on their own. parts: the readings, which
// the detail view then doesn't graph again separately.
function combinedGraphs(d) {
  const supplies = d.metrics.filter(m => m.group === "supply"), has = new Set(d.metrics.map(m => m.key));
  return [
    ...(supplies.length > 1 ? [{ id: "supplies", label: supplies.some(m => /ink/i.test(m.label)) ? "Ink levels" : "Supply levels", unit: "%",
      parts: supplies.map(m => m.key), series: supplies.map((m, i) => ({ key: m.key, label: supplyName(m.label), title: m.label, color: inkColor(m.label),
        // Each line narrower than the one before, drawn on top: inks at the same level show as stripes.
        width: Math.max(2.5, 10 - i * (7.5 / Math.max(1, supplies.length - 1))),
        dashed: !INKS.some(([word]) => m.label.toLowerCase().includes(word)) })) }] : []),
    ...(has.has("ping.latency") ? [{ id: "ping", label: "Network", unit: "ms", parts: ["ping.latency", "ping.loss"], series: [
      { key: "ping.latency", label: "Latency", color: "var(--in)" },
      ...(has.has("ping.loss") ? [{ key: "ping.loss", label: "Packet loss", unit: "%", band: true, color: "var(--out)" }] : [])] }] : [])];
}
// A DSL line's readings come in pairs, down and up, each pair one graph; its error counts share one too.
const LINE_GRAPHS = [["sync", "Sync speed", "bps"], ["attainable", "Most the line could manage", "bps"], ["margin", "Noise margin", "dB"], ["attenuation", "Attenuation", "dB"]];
function lineGraphs(d) {
  const has = new Set(d.metrics.map(m => m.key));
  const graphs = LINE_GRAPHS.filter(([k]) => has.has(`${k}.down`)).map(([k, label, unit]) => ({ id: k, label, unit, series: [
    { key: `${k}.down`, label: "Down", color: "var(--in)" }, ...(has.has(`${k}.up`) ? [{ key: `${k}.up`, label: "Up", color: "var(--out)" }] : [])] }));
  const errors = d.metrics.filter(m => m.key.startsWith("errors."));
  if (errors.length) graphs.push({ id: "errors", label: "Line errors per check", unit: "", series: errors.map((m, i) => ({
    key: m.key, label: m.label.replace(" since last check", ""), color: ["var(--out)", "var(--if5)", "var(--muted)"][i % 3] })) });
  return graphs;
}
// Readings not worth showing for a type of device: a printer's memory is always 0%.
const unwanted = d => d.type === "printer" ? ["memory"] : [];
function deviceGraphs(d) {
  const has = new Set(d.metrics.map(m => m.key)), power = d.metrics.filter(m => m.group === "power");
  const combined = combinedGraphs(d), supplies = combined.filter(g => g.id === "supplies"), network = combined.filter(g => g.id === "ping");
  return [
    ...d.interfaces.filter(i => i.state === "up" || has.has(`if.${i.name}.in`)).map(i => ({ id: `if.${i.name}`, label: `${i.name}${/^Port \d+$/.test(i.name) && i.description !== i.name ? ` (${i.description})` : ""} traffic`, unit: "bps",
      series: [{ key: `if.${i.name}.in`, label: "In", color: "var(--in)" }, { key: `if.${i.name}.out`, label: "Out", color: "var(--out)" }] })),
    ...(power.length ? [{ id: "power", label: "Power", unit: "W", series: power.map(m => ({ key: m.key, color: POWER_COLORS[m.key],
      label: m.ways ? `${m.label} (+ ${m.ways[0]}, − ${m.ways[1]})` : m.label })) }] : []),
    ...lineGraphs(d),
    ...supplies,
    ...d.metrics.filter(m => !["interface", "power", "line"].includes(m.group) && !unwanted(d).includes(m.key)).map(m => ({ id: m.key, label: m.label, unit: m.unit,
      series: [{ key: m.key, label: m.label, color: m.group === "supply" ? inkColor(m.label) : "var(--in)" }] })),
    ...network];  // least important, so last
}
// The graphs worth drawing in full: each reading once, combined where there's a combined graph.
function detailGraphs(d) {
  const graphs = deviceGraphs(d), inside = new Set(graphs.flatMap(g => g.parts || []));
  return graphs.filter(g => g.parts || !inside.has(g.id));
}
const withPoints = (graph, data) => graph.series.map(s => ({ ...s, points: data.series[s.key] ?? [] }));

// --- shared page wiring ---
function wireDialogs() {
  for (const dialog of document.querySelectorAll("dialog")) {
    dialog.querySelector(".close").addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
    dialog.addEventListener("close", hideTip);
  }
}
// Each loop waits for its own request, so a slow server is never sent overlapping ones.
async function every(ms, work) {
  for (;;) {
    if (!document.hidden) await work();
    await new Promise(resolve => setTimeout(resolve, ms));
  }
}
