"use strict";
const trafficLink = (source, q = "") => `/traffic?${new URLSearchParams({ source, q })}`;

// --- device cards ---
let devices = [], logSources = [], energyStarted = false;
const badge = status => el("span", { className: `status ${status}` },
  el("i", { "aria-hidden": "true" }, STATUS[status][0]), STATUS[status][1]);
const alertList = (d, limit = Infinity) => d.alerts.length ? el("ul", { className: `alerts ${d.status}` },
  ...d.alerts.slice(0, limit).map(a => el("li", {}, a)),
  d.alerts.length > limit ? el("li", { className: "muted" }, `+ ${d.alerts.length - limit} more`) : null) : null;
function meter(m) {
  return el("div", { className: "meter" },
    el("div", { className: "row" }, el("span", { title: m.label }, m.label), el("span", {}, m.warn ? "⚠ " : "", format(m.value, "%"))),
    el("div", { className: "track" }, el("div", { style: { width: `${Math.max(0, Math.min(100, m.value))}%` } })));
}
function timeline(d, now, bucket) {
  const seen = new Map(d.timeline), cells = [], last = Math.floor(now / bucket) * bucket;
  const names = ["Down", "Warning", "Up", "Off"];
  for (let ts = last - 47 * bucket; ts <= last; ts += bucket) {
    const value = seen.get(ts), cell = el("div", { className: value == null ? "" : `s${value}` });
    cell.addEventListener("pointermove", e =>
      showTip(e, `${clock(ts, true)} – ${clock(ts + bucket)}`, [[value == null ? "No data" : names[value], value == null || value >= 2 ? "" : "at worst"]]));
    cell.addEventListener("pointerleave", hideTip);
    cells.push(cell);
  }
  return el("div", { className: "timeline" }, el("div", { className: "cells", role: "img", "aria-label": `Status over the last 24 hours, currently ${d.status}` }, ...cells),
    el("div", { className: "ends" }, el("span", {}, "24 h ago"), el("span", {}, "now")));
}
async function renderCard(d, now, bucket) {
  const card = getTile(`device/${d.name}`, 0, { open: () => openDetail(d.name) });
  if (card.poll === d.last_poll) return;
  card.poll = d.last_poll;
  card.title.replaceChildren(
    el("div", { className: "who" }, vendorIcon(d.vendor), el("div", {}, el("button", { className: "name" }, d.name), deviceLink(d),
      el("div", { className: "muted" }, TYPES[d.type]))),
    badge(d.status));
  const { body, fill } = cardBody(d);
  card.body.replaceChildren(...body, timeline(d, now, bucket));
  card.node.classList.toggle("peeks", body.some(n => n.classList.contains("peek")));
  await fill();
}
// What a card shows below its title, and a function that loads its graphs. Parts marked "peek" stay when it's minimised.
function cardBody(d, { said = [] } = {}) {  // said: facts already shown (in a group's row)
  const chosen = d.card.length > 0, graphs = new Map(deviceGraphs(d).map(g => [g.id, g]));
  const items = chosen ? d.card.map(i => Object.entries(i)[0]) : usualCard(d);
  const body = [alertList(d, 3), d.status === "down" && d.last_seen ? el("div", { className: "muted" }, `Last seen ${clock(d.last_seen, true)}`) : null];
  if (d.facts.Parked) {  // a car: where it is, kept when minimised
    const seen = d.facts["Last seen"];
    body.push(el("div", { className: "parked peek" },
      d.vendor === "fiat" ? fiat500(d.status === "up") : null,
      el("div", {}, el("div", { className: "stats" }, stat(d.facts.Parked, seen === "Now" ? "On the Wi-Fi now" : seen ? `Last seen ${seen}` : "Not seen yet")),
        d.facts["Wi-Fi"] ? el("div", { className: "muted" }, d.facts["Wi-Fi"]) : null)));
  }
  const charts = [];
  let fortnight = null;
  const trips = d.facts.Parked ? el("div", { className: "visits" }) : null;  // a car: its signal on recent visits, filled in once loaded
  if (trips) body.push(trips);  // a printer's pages over the last 14 days, filled in once loaded
  let group = null, kind = null;
  for (const [style, id] of items) {
    const graph = graphs.get(id);
    if (!graph) {  // the device is down, or has stopped reporting it
      if (chosen && d.status !== "down") body.push(el("div", { className: "muted" }, `${id.replace(/^if\./, "")}: no reading`));
      continue;
    }
    const metrics = graph.series.map(s => d.metrics.find(m => m.key === s.key));
    if (style === "bar" && graph.unit === "%" && graph.series.length > 1) {  // ink levels side by side: gone when minimised
      body.push(Object.assign(levelBars(graph, metrics), { className: "inks" }));
      kind = null;
      continue;
    }
    const shown = style === "bar" && graph.unit !== "%" ? "number" : style;
    if (shown === "graph") {
      const now = metrics.length > 2 || metrics.includes(undefined) ? "" : ` · ${metrics.map((m, i) => format(m.value, m.unit) + (metrics.length > 1 ? ` ${graph.series[i].label.toLowerCase()}` : "")).join(", ")}`;
      const box = el("div", {}, el("div", { className: "muted" }, graph.label + now));
      charts.push([graph, box]);
      body.push(box);
      kind = null;
      continue;
    }
    if (kind !== shown) body.push(group = el("div", { className: shown === "bar" ? "meters" : "stats" }));  // neighbours share a row
    kind = shown;
    if (d.type === "printer" && id === "pages" && shown === "number") {  // pages lately, not the running total
      group.append(fortnight = stat("…", "Pages, last 14 days"));
      continue;
    }
    group.append(...metrics.filter(Boolean).map(shown === "bar" ? meter : m => stat(...reading(m))));
  }
  if (!chosen && !["down", "off"].includes(d.status)) {
    const facts = ["Showing", "Paper", "Uptime", "2.4 GHz channel", "5 GHz channel"].filter(k => d.facts[k] && !said.includes(k)).map(k => stat(d.facts[k], k));
    const row = body.find(n => n?.className === "stats");
    if (facts.length) row ? row.append(...facts) : body.push(el("div", { className: "stats" }, ...facts));
  }
  const fill = async () => {
    if (trips) api("/api/visits", { device: d.name }).then(v => {
      const open = document.querySelector(`[data-visits="${CSS.escape(d.name)}"]`)?.open;  // keep the list open across refreshes
      trips.replaceChildren(...visitList(v.visits));
      const list = trips.querySelector("details");
      if (list) Object.assign(list, { open: !!open }).dataset.visits = d.name;
    }).catch(() => {});
    const [data, pages] = await Promise.all([
      charts.length ? api("/api/history", { device: d.name, metric: charts.flatMap(([g]) => g.series.map(s => s.key)), hours: 3 }) : null,
      fortnight ? api("/api/daily", { device: d.name, metric: "pages", days: 14 }) : null]);
    if (pages) fortnight.firstChild.textContent = pages.days.reduce((n, x) => n + (x.value || 0), 0).toLocaleString();
    for (const [graph, box] of data ? charts : []) {
      const series = withPoints(graph, data);
      box.append(...[legend(series)].filter(Boolean),
        lineChart(series, { ...data, unit: graph.unit, height: 100, label: `${graph.label}, last 3 hours` }));
    }
  };
  return { body: body.filter(Boolean), fill };
}
// A car's recent visits to the Wi-Fi: the latest one's signal as a graph, and a line for each before it.
// Driving away, the signal should fade before it goes; going to sleep on the drive, it should hold steady.
const dbm = v => `${Math.round(v)} dBm`.replace("-", "−");
const minutes = (a, b) => { const m = Math.round((b - a) / 60); return m < 1 ? "under a minute" : `${m} min`; };
const visitWhen = v => `${clock(v.start, Date.now() / 1000 - v.start > 20 * 3600)}–${clock(v.end)}`;
function visitShape(v) {
  const change = v.last - v.first;
  return v.points.length < 3 ? "" : change <= -10 ? " · faded" : change >= 10 ? " · grew stronger" : Math.abs(change) <= 5 ? " · steady" : "";
}
function visitList(list) {
  if (!list.length) return [el("div", { className: "muted" }, "Signal: none recorded yet. Each visit to the Wi-Fi will appear here.")];
  const [latest, ...earlier] = list;
  const graph = latest.points.length >= 2
    ? lineChart([{ label: "Signal", color: "var(--if0)", points: latest.points }],
      { unit: "dBm", height: 90, since: latest.start, now: latest.end, bucket: 10, range: [-90, -40], label: `Wi-Fi signal, ${visitWhen(latest)}` })
    : null;
  return [
    el("div", { className: "muted" }, `Last visit ${visitWhen(latest)} (${minutes(latest.start, latest.end)}): signal ${dbm(latest.first)} → ${dbm(latest.last)}${visitShape(latest)}`),
    graph,
    earlier.length ? el("details", {}, el("summary", {}, `Earlier visits (${earlier.length})`),
      el("ul", { className: "visit-list" }, ...earlier.map(v => el("li", {},
        `${visitWhen(v)} · ${minutes(v.start, v.end)} · ${dbm(v.first)} → ${dbm(v.last)}${visitShape(v)}`)))) : null,
  ].filter(Boolean);
}
// A Fiat 500e in Ocean Green (Stellantis press photo, background removed). Greyed out when it isn't on the Wi-Fi.
const fiat500 = present => el("img", { className: `car-pic${present ? "" : " away"}`, src: "/static/cars/fiat-500e.png",
  width: 480, height: 210, alt: `Fiat 500e, ${present ? "here" : "not here"}` });
const stat = (value, label) => el("div", {}, el("b", {}, value), el("span", {}, label));
// Several levels at a glance, as upright bars in their own colours (a printer's inks).
// Drawn like the ink windows on a tank printer's front panel.
const levelBars = (graph, metrics) => el("div", { className: "inks" }, ...graph.series.map((s, i) => {
  const m = metrics[i];
  if (!m) return null;
  const text = `${s.title || s.label}: ${format(m.value, "%")}${m.warn ? " (low)" : ""}`;
  return el("div", { className: `ink${m.warn ? " low" : ""}`, title: text, role: "img", "aria-label": text },
    el("div", { className: "well" }, el("div", { className: s.dashed ? "striped" : "", style: { height: `${Math.max(0, Math.min(100, m.value))}%`, color: s.color, background: s.dashed ? "" : s.color } })),
    el("span", { className: "value" }, `${m.warn ? "⚠ " : ""}${format(m.value, "%")}`),
    el("span", { className: "name" }, s.label.length > 9 ? `${s.label.slice(0, 5)}.` : s.label));  // "Maintenance" -> "Maint."
}));
// A value that can go either way reads "Battery discharging", not a minus sign.
const reading = m => m.ways ? [format(Math.abs(m.value), m.unit), `${m.label} ${m.ways[m.value < 0 ? 1 : 0]}`]
  : [format(m.value, m.unit), m.label];
// What a card shows until someone chooses, as [style, graph id].
function usualCard(d) {
  if (d.type === "router" && d.metrics.some(m => m.group === "line"))  // a DSL line: its speeds and margins, and the traffic
    return [["number", "sync"], ...(d.metrics.some(m => m.key === "margin.down") ? [["number", "margin"]] : []),
      ...(d.interfaces.some(i => i.name === "DSL") ? [["graph", "if.DSL"]] : [])];
  if (d.type === "battery" && d.metrics.some(m => m.group === "power"))
    return [["number", "power"], ["bar", "battery.charge"], ["graph", "power"]];
  const supplies = d.metrics.filter(m => m.group === "supply");
  const glance = supplies.length > 1 ? [["bar", "supplies"]] : [];
  const bars = d.metrics.filter(m => m.unit === "%" && !m.key.startsWith("ping.") && !["storage", "health"].includes(m.group)
    && !(glance.length && m.group === "supply") && !unwanted(d).includes(m.key)).slice(0, 6);
  // Latency is in the graph at the bottom, so it isn't repeated as a number.
  const numbers = d.metrics.filter(m => m.unit !== "%" && m.group === "general" && !m.key.startsWith("ping.")).slice(0, 4);
  const port = d.interfaces.some(i => i.name === d.traffic_interface);
  return [...glance, ...bars.map(m => ["bar", m.key]), ...numbers.map(m => ["number", m.key]), ["graph", port ? `if.${d.traffic_interface}` : "ping"]];
}
const plural = (n, what) => `${n} ${what}${n === 1 ? "" : "s"}`;
const clientName = c => c.name || c.ip || c.mac;
const signalWord = dbm => dbm >= -60 ? "Strong" : dbm >= -70 ? "Good" : dbm >= -80 ? "Fair" : "Weak";
const lasted = s => s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m` : `${Math.floor(s / 86400)}d ${Math.floor(s % 86400 / 3600)}h`;
function clientTable(clients) {
  if (!clients) return null;
  return el("div", {}, el("h3", {}, `Connected now (${clients.length})`), clients.length ? el("div", { className: "tablewrap" }, el("table", { className: "clients" },
    el("tr", {}, ...["Client", "Band", "Signal", "Speed", "Connected for"].map((h, i) => el("th", { className: i > 2 ? "num" : "" }, h))),
    ...clients.map(c => el("tr", {},
      el("td", {}, clientName(c), el("div", { className: "muted" }, [...new Set([c.kind, c.ip, c.mac])].filter(x => x && x !== clientName(c)).join(" · "))),
      el("td", {}, c.band),
      el("td", {}, c.signal == null ? "–" : `${signalWord(c.signal)} (${c.signal} dBm)`),
      el("td", { className: "num" }, c.speed > 0 ? `${c.speed} Mbps` : "–"),
      el("td", { className: "num" }, c.connected == null ? "–" : lasted(c.connected)))))) : el("div", { className: "muted" }, "No clients"));
}
// Some kinds of device share one tile that says which are working, with a line about each. Click one for the rest.
const lanAbout = d => d.clients ? d.clients.map(clientName).join(", ") || "No clients" : d.type !== "switch" ? null
  : d.interfaces.length ? `${d.interfaces.filter(i => i.state === "up").length} of ${d.interfaces.length} ports in use` : d.facts.Model;
const pingAbout = d => { const m = d.metrics.find(m => m.key === "ping.latency"); return m ? `Ping ${format(m.value, m.unit)}` : null; };
const GROUPS = [
  { id: "group/lan", title: "LAN Infrastructure", types: ["accesspoint", "switch"], rank: 0.5, like: ["group/accesspoints"], about: lanAbout,
    extra: members => { const wifi = members.filter(d => d.clients);
      return wifi.length ? plural(wifi.reduce((n, d) => n + d.clients.length, 0), "Wi-Fi client") : null; } },
  { id: "group/cameras", title: "Cameras", types: ["camera"], rank: 0.6, about: pingAbout },
  { id: "group/alarms", title: "Fire & security", types: ["alarm"], rank: 0.55, about: d => d.facts.Cloud || pingAbout(d) },
  // Printers keep their whole card in the group; minimised, just the name and ink levels.
  { id: "group/printers", title: "Printers", types: ["printer"], rank: 0.65, full: true, said: ["Paper"],
    about: d => [d.facts.State, d.facts.Paper].filter(Boolean).join(" · ") || null },
];
function renderGroup(group, members) {
  const tile = getTile(group.id, group.rank, { like: [...(group.like || []), ...members.map(d => `device/${d.name}`)] });
  const about = d => d.status === "down" ? null : group.about(d);
  const key = JSON.stringify(members.map(d => [d.name, d.status, d.vendor, d.link, about(d), group.full && d.last_poll]));
  if (tile.poll === key) return;
  tile.poll = key;
  const up = members.filter(d => d.status === "up").length, off = members.filter(d => d.status === "off").length;
  tile.title.replaceChildren(el("div", {}, el("div", { className: "name", style: { cursor: "default" } }, group.title),
    el("div", { className: "muted" }, [`${up} of ${members.length - off} up`, off && `${off} off`, group.extra && group.extra(members)].filter(Boolean).join(" · "))));
  const wordmarks = members.some(d => isWordmark(d.vendor)) ? " wordmarks" : "";
  const links = members.some(d => d.link);  // then rows without one keep the space, so the badges line up
  const row = d => el("div", { className: "row", "data-device": d.name }, el("button", { onclick: () => openDetail(d.name) }, el("span", { className: "mark" }, vendorIcon(d.vendor)),
    el("div", { className: "about" }, el("div", {}, d.name), about(d) ? el("div", { className: "muted" }, about(d)) : null), badge(d.status)),
    deviceLink(d) || (links ? el("span", { className: "devlink" }) : null));
  if (!group.full) {
    tile.body.replaceChildren(el("div", { className: `members${wordmarks}` }, ...members.map(row)));
    return;
  }
  const cards = members.map(d => ({ d, ...cardBody(d, { said: group.said }) }));
  tile.body.replaceChildren(el("div", { className: `members cards peek${wordmarks}` }, ...cards.map(({ d, body }) =>
    el("div", { className: "member" }, Object.assign(row(d), { className: "row peek" }), ...body))));
  tile.node.classList.add("peeks");
  cards.forEach(c => c.fill());
}
async function refreshDevices() {
  const summary = $("summary");
  try {
    const data = await api("/api/devices");
    devices = data.devices.filter(d => d.type !== "website");  // those have their own page
    const count = s => devices.filter(d => d.status === s).length;
    summary.className = "";
    summary.textContent = [`${count("up")} up`, count("warning") && `${count("warning")} warning`,
      count("down") && `${count("down")} down`, count("off") && `${count("off")} off`, count("pending") && `${count("pending")} checking`].filter(Boolean).join(" · ");
    if (!devices.length) summary.textContent = "No devices yet. Add one on the Admin page.";
    const groups = GROUPS.map(g => [g, g.types.flatMap(type => devices.filter(d => d.type === type))]).filter(([, m]) => m.length > 1);
    const grouped = groups.flatMap(([, members]) => members), single = devices.filter(d => !grouped.includes(d));
    removeTiles("device/", single.map(d => `device/${d.name}`));
    removeTiles("group/", groups.map(([g]) => g.id));
    for (const [group, members] of groups) renderGroup(group, members);
    await Promise.all(single.map(d => renderCard(d, data.now, data.timeline_bucket)));
    if ($("detail").open) renderDetail();
    if (cardWanted) requestAnimationFrame(goToCard);
    if (!energyStarted) { energyStarted = true; every(60000, refreshEnergy); }  // needs the device list
  } catch (error) {
    summary.className = "error";
    summary.textContent = `⚠ Not updating: can't reach the server (${error.message})`;
  }
}

// --- arriving from the Home page's alarm, at /nerd#device=Name: show its card ---
let cardWanted = wantedCard("device");
addEventListener("hashchange", () => { cardWanted = wantedCard("device"); if (cardWanted) goToCard(); });
function goToCard() {
  const name = cardWanted;
  if (!devices.some(d => d.name === name)) return;  // not loaded yet: try after the next refresh
  cardWanted = null;
  const tile = [...$("tiles").children].find(n => n.dataset.tile === `device/${name}`)
    || [...$("tiles").querySelectorAll(".row")].find(r => r.dataset.device === name)?.closest(".tile");
  if (tile && !tile.hidden) flashCard(tile);
  else openDetail(name);  // its tile is hidden: show the device anyway
}

// --- device detail ---
const RANGES = [[1, "1 hour"], [6, "6 hours"], [24, "24 hours"], [168, "7 days"], [720, "30 days"]];
const detail = { name: null, hours: 6, port: null, poll: null, generation: 0 };
function openDetail(name) {
  Object.assign(detail, { name, port: null, poll: null });
  $("detail-charts").replaceChildren();
  $("detail").showModal();
  renderDetail(true);
}
async function renderDetail(force) {
  const d = devices.find(x => x.name === detail.name);
  if (!d || (!force && detail.poll === d.last_poll)) return;
  detail.poll = d.last_poll;
  const generation = ++detail.generation;
  $("detail-title").textContent = d.name;
  $("detail-edit").href = `/admin?${new URLSearchParams({ edit: d.name })}`;
  const page = deviceLink(d);
  $("detail-open").hidden = !page;
  if (page) $("detail-open").href = page.href;
  $("detail-status").replaceChildren(badge(d.status));
  $("detail-alerts").replaceChildren(...[alertList(d)].filter(Boolean));
  $("detail-clients").replaceChildren(...[clientTable(d.status === "down" ? null : d.clients)].filter(Boolean));
  $("ranges").replaceChildren(...RANGES.map(([hours, label]) => el("button", {
    "aria-pressed": String(hours === detail.hours), onclick: () => { detail.hours = hours; renderDetail(true); } }, label)));
  const port = detail.port || d.traffic_interface;
  const errors = d.interfaces.some(i => i.errors != null);
  const storage = d.metrics.filter(m => m.group === "storage");
  const facts = { Address: d.host, ...d.facts, "Last checked": d.last_poll ? ago(Date.now() / 1000 - d.last_poll) : "never",
    "Checked every": `${d.poll_interval}s` };
  const logs = logSources.filter(s => s.device === d.name);
  $("detail-info").replaceChildren(...[
    logs.length ? el("div", {}, el("h3", {}, "Logs"), ...logs.map(s =>
      el("button", { className: "link", onclick: () => {
        if (s.traffic) location.href = trafficLink(s.id);
        else { $("detail").close(); openViewer(s); }
      } }, s.label))) : null,
    storage.length ? el("div", {}, el("h3", {}, "Storage"), el("div", { className: "meters" }, ...storage.map(meter))) : null,
    d.interfaces.length ? el("div", {}, el("h3", {}, "Interfaces"), el("div", { className: "scroll" }, el("table", {},
      el("tr", {}, ...["Name", "State", "Speed", "In", "Out", ...(errors ? ["Errors"] : [])].map((h, i) => el("th", { className: i > 1 ? "num" : "" }, h))),
      ...d.interfaces.map(i => el("tr", {},
        el("td", {}, el("button", { className: "link", title: `Graph ${i.name}`, "aria-pressed": String(i.name === port),
          onclick: () => { detail.port = i.name; renderDetail(true); } }, i.name),
          i.description !== i.name ? el("div", { className: "muted" }, i.description) : null),
        el("td", {}, i.enabled ? i.state : "disabled"),
        el("td", { className: "num" }, i.speed ? format(i.speed, "bps") : "–"),
        el("td", { className: "num" }, format(i.in, "bps")), el("td", { className: "num" }, format(i.out, "bps")),
        errors ? el("td", { className: "num" }, i.errors == null ? "–" : i.errors.toLocaleString()) : null))))) : null,
    el("div", {}, el("h3", {}, "Details"), el("table", {}, ...Object.entries(facts).map(([k, v]) =>
      el("tr", {}, el("th", {}, k), el("td", {}, v)))))].filter(Boolean));

  const daily = d.type === "printer" && d.metrics.some(m => m.key === "pages");  // pages per day, not the running total
  const graphs = detailGraphs(d).filter(g => (!g.id.startsWith("if.") || g.id === `if.${port}`) && !(daily && g.id === "pages"));
  const keys = graphs.flatMap(g => g.series.map(x => x.key)).slice(0, 50);
  const box = $("detail-charts");
  if (!keys.length) return box.replaceChildren();
  box.style.opacity = .5;
  try {
    const [data, pages] = await Promise.all([api("/api/history", { device: d.name, metric: keys, hours: detail.hours }),
      daily ? api("/api/daily", { device: d.name, metric: "pages", days: 14 }) : null]);
    if (generation !== detail.generation) return;
    const charts = graphs.filter(g => data.series[g.series[0].key]).map(g => {
      const series = withPoints(g, data);
      return el("div", {}, el("h3", {}, g.label), ...[legend(series)].filter(Boolean),
        lineChart(series, { ...data, unit: g.unit, height: 150, label: g.label }), chartTable(series, g.unit));
    });
    if (pages) {
      const total = pages.days.reduce((n, x) => n + (x.value || 0), 0);
      charts.splice(Math.min(1, charts.length), 0, el("div", {}, el("h3", {}, "Pages printed per day"),
        el("div", { className: "muted" }, `Last 14 days · ${total.toLocaleString()} pages`),
        dailyBars(pages.days, { label: "Pages printed per day, last 14 days" })));
    }
    box.replaceChildren(...charts);
  } catch (error) {
    box.replaceChildren(el("div", { className: "empty" }, `Couldn't load history (${error.message})`));
  } finally {
    if (generation === detail.generation) box.style.opacity = 1;
  }
}

// --- top talkers (last 24 hours) ---
async function refreshTalkers() {
  try {
    const firewalls = await api("/api/talkers", { hours: 24 });
    const wanted = [];
    for (const f of firewalls) for (const [kind, title] of TALKER_KINDS) {
      if (!f[kind].length) continue;
      const id = `talkers/${f.device}/${kind}`;
      wanted.push(id);
      const tile = getTile(id, 1);
      tile.title.replaceChildren(el("div", {}, el("a", { className: "name", href: trafficLink(f.source) }, `Top ${title.toLowerCase()}`),
        el("div", { className: "muted" }, `${firewalls.length > 1 ? `${f.device} · ` : ""}Last 24 hours`)),
        el("span", { className: "legend" }, el("span", {}, el("span", { className: "key down" }), "Down"), el("span", {}, el("span", { className: "key up" }), "Up")));
      tile.body.replaceChildren(talkerList(f[kind], key => { location.href = trafficLink(f.source, key); }));
    }
    removeTiles("talkers/", wanted);
  } catch { /* the header already reports a lost server */ }
}

// --- log windows ---
async function refreshLogs() {
  try {
    logSources = await api("/api/logs/sources");
    const sources = logSources.filter(s => !s.traffic && s.page !== "server");  // those have their own pages
    removeTiles("log/", sources.map(s => `log/${s.id}`));
    await Promise.all(sources.map(async source => {
      const tile = getTile(`log/${source.id}`, 2, { width: 2, most: 4, open: () => openViewer(tile.source) });
      if (!tile.log) {
        tile.log = el("div", { className: "log" });
        tile.state = el("span", { className: "muted" });
        tile.about = el("div", { className: "muted" });
        tile.last = null;
        tile.levels = null;  // never what shownLevels gives, so the subtitle is filled in below
        tile.node.classList.add("logtile");
        tile.title.replaceChildren(el("div", {}, el("button", { className: "name" }, source.label), tile.about), tile.state);
        tile.body.replaceChildren(tile.log);
      }
      tile.source = source;
      tile.state.textContent = sourceState(source);
      const levels = shownLevels(source.id), hidden = hiddenIn(source.id);
      if (levels !== tile.levels) {  // changed in the viewer: start the window again
        tile.levels = levels;
        tile.last = null;
        tile.about.textContent = [source.device, hidden.length && `${hidden.length === SEVERITY.length ? "all levels" : hidden.map(l => SEVERITY[l]).join(", ")} hidden`].filter(Boolean).join(" · ");
      }
      const rows = await api("/api/logs", tile.last == null ? { source: source.id, limit: 30, levels } : { source: source.id, after: tile.last, limit: 500, levels });
      if (rows.length) {
        if (tile.last == null) tile.log.replaceChildren();
        tile.last = rows.at(-1).id;
        tile.log.append(...rows.slice(-30).map(r => logLine(r)));
        while (tile.log.childElementCount > 30) tile.log.firstChild.remove();
      } else if (tile.last == null) tile.log.replaceChildren(el("div", { className: "muted" }, hidden.length ? "No lines at the levels shown" : "No log lines yet"));
    }));
  } catch { /* the header already reports a lost server */ }
}

// --- energy (home batteries) ---
async function drawEnergy(tile) {
  const data = tile.energy, box = tile.chart;
  if (!data || !box.clientWidth) return;
  tile.drawnWidth = box.clientWidth;
  const today = data.day === data.today;
  tile.dayLabel.textContent = today ? "Today" : new Date(`${data.day}T12:00`).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
  tile.prev.disabled = data.day <= data.oldest;
  tile.next.disabled = today;
  const missing = Math.round((1 - data.covered) * (data.end - data.start) / 3600);
  tile.note.textContent = !data.flows.length ? "" : missing >= 1
    ? `Totals from the battery. No readings for ${plural(missing, "hour")}, so the split for those hours is estimated.`
    : "Totals from the battery; the split is from readings every poll.";
  box.replaceChildren(data.flows.length ? energyChart(data, box.clientWidth) : el("div", { className: "empty" }, "No readings for this day"));
  tile.table.replaceChildren(...(data.flows.length ? [energyTable(data)] : []));
}
async function loadEnergy(tile, day) {
  try {
    tile.energy = await api("/api/energy", { device: tile.device, day });
    drawEnergy(tile);
  } catch (error) {
    tile.chart.replaceChildren(el("div", { className: "empty" }, `Couldn't load energy (${error.message})`));
  }
}
const shiftDay = (day, by) => { const d = new Date(`${day}T12:00`); d.setDate(d.getDate() + by); return d.toLocaleDateString("en-CA"); };
async function refreshEnergy() {
  const batteries = devices.filter(d => d.metrics.some(m => m.key === "power.solar"));
  removeTiles("energy/", batteries.map(d => `energy/${d.name}`));
  for (const d of batteries) {
    const tile = getTile(`energy/${d.name}`, 0.7, { width: 2, most: 3 });
    if (!tile.chart) {
      Object.assign(tile, { device: d.name, chart: el("div", { className: "energy-chart" }), table: el("div"), note: el("div", { className: "muted note" }),
        dayLabel: el("span", { className: "day" }),
        prev: el("button", { className: "link", title: "Day before", "aria-label": "Day before", onclick: () => loadEnergy(tile, shiftDay(tile.energy.day, -1)) }, "‹"),
        next: el("button", { className: "link", title: "Day after", "aria-label": "Day after", onclick: () => loadEnergy(tile, shiftDay(tile.energy.day, 1)) }, "›") });
      tile.title.replaceChildren(el("div", {}, el("div", { className: "name", style: { cursor: "default" } }, "Energy"), el("div", { className: "muted" }, d.name)),
        el("div", { className: "daynav" }, tile.prev, tile.dayLabel, tile.next));
      tile.body.replaceChildren(tile.chart, tile.note, tile.table);
      new ResizeObserver(() => { if (tile.chart.clientWidth && tile.chart.clientWidth !== tile.drawnWidth) drawEnergy(tile); }).observe(tile.chart);
      await loadEnergy(tile);
    } else if (tile.energy?.day === tile.energy?.today) await loadEnergy(tile);  // keep today up to date; past days don't change
  }
}

wireDialogs();
every(5000, refreshDevices);
every(15000, refreshTalkers);
every(2000, async () => {
  await refreshLogs();
  if ($("viewer").open) await tickViewer(logSources);
});
