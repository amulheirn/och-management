"use strict";
// The chord diagram of traffic between a firewall's interfaces, and the drawer behind each band.
const flowView = { source: null, data: null, wanted: 0, detail: 0 };
const slots = new Map();  // interface -> colour number, kept for the life of the page so colours never swap
const ifColor = name => slots.get(name) < 8 ? `var(--if${slots.get(name)})` : "var(--none)";
const pairKey = p => JSON.stringify([p.a, p.b]);
const pairName = p => p.a === p.b ? `Within ${p.a}` : `${p.a} ⇄ ${p.b}`;
const dot = color => el("span", { className: "dot", style: { background: color } });

async function refreshFlows(source, changed) {
  const mine = ++flowView.wanted;
  const period = hours;
  try {
    const found = (await api("/api/flows", { hours: period })).find(f => f.source === source.id);
    // Don't redraw under someone's pointer; the next refresh will catch up.
    if (mine !== flowView.wanted || !found || (!changed && flowView.data && $("flows").matches(":hover, :focus-within"))) return;
    for (const i of found.interfaces) if (!slots.has(i.name)) slots.set(i.name, slots.size);
    Object.assign(flowView, { source, data: found });
    renderFlows();
  } catch { /* the page header already reports a lost server */ }
}

function renderFlows() {
  const { pairs, interfaces } = flowView.data;
  const busy = new Set(pairs.flatMap(p => [p.a, p.b]));
  // Every interface that is up, plus any that carried traffic in this period but has since gone down.
  const shown = interfaces.filter(i => i.state === "up" || busy.has(i.name));
  if (!pairs.length) {
    $("flows").replaceChildren(el("div", { className: "empty" }, "No traffic between interfaces was logged in this period."));
    return;
  }
  const quiet = shown.filter(i => !busy.has(i.name)).map(i => i.name);
  const down = shown.filter(i => i.state && i.state !== "up").map(i => i.name);
  const way = (from, to, bytes) => el("div", { className: "row muted" },
    el("span", {}, dot(ifColor(from)), `${from} → ${to}`), el("span", { className: "num" }, format(bytes, "B")));
  const list = el("div", { className: "pairs" }, ...pairs.map(p => {
    const row = el("button", { className: "pair", onclick: () => openFlow(p.a, p.b) },
      el("div", { className: "row" }, el("span", {}, pairName(p)), el("span", { className: "num" }, format(p.ab + p.ba, "B"))),
      way(p.a, p.b, p.ab), p.a === p.b ? null : way(p.b, p.a, p.ba));
    row.dataset.key = pairKey(p);
    row.addEventListener("pointerenter", () => highlight(pairKey(p)));
    row.addEventListener("pointerleave", () => highlight());
    return row;
  }), quiet.length ? el("p", { className: "muted" }, `Up, with no logged traffic: ${quiet.join(", ")}`) : null,
  down.length ? el("p", { className: "muted" }, `Not up now: ${down.join(", ")}`) : null);
  const chart = el("div", { className: "chord" });
  $("flows").replaceChildren(chart, list);
  let width = 0;
  new ResizeObserver(() => {
    if (chart.clientWidth && chart.clientWidth !== width) drawChord(chart, width = chart.clientWidth, shown.map(i => i.name), pairs);
  }).observe(chart);
}

// key is a pair or an interface name; nothing clears it.
function highlight(key) {
  const chart = document.querySelector(".chord");
  if (!chart) return;
  chart.classList.toggle("hot", key != null);
  const ends = text => text?.startsWith("[") ? JSON.parse(text) : [];
  // A pair lights its band and both interfaces; an interface lights all of its bands.
  for (const node of $("flows").querySelectorAll("[data-key]"))
    node.classList.toggle("on", key != null && (node.dataset.key === key || ends(node.dataset.key).includes(key) || ends(key).includes(node.dataset.key)));
}

function drawChord(box, size, names, pairs) {
  const outer = size / 2 - 78, inner = outer - Math.max(10, outer * .07), full = 2 * Math.PI;
  const gap = names.length > 1 ? Math.min(.05, full / names.length / 4) : 0, smallest = Math.min(.06, full / names.length / 3);
  const at = (angle, r) => `${(r * Math.sin(angle)).toFixed(2)},${(-r * Math.cos(angle)).toFixed(2)}`;
  const arc = (from, to, r, sweep = 1) => `A${r},${r} 0 ${to - from > Math.PI ? 1 : 0} ${sweep} ${at(sweep ? to : from, r)}`;

  // Each interface's arc is what it sent; each slice of the arc is where that went.
  const sent = (from, to) => pairs.reduce((sum, p) => sum + (p.a === from && p.b === to ? p.ab : p.b === from && p.a === to ? p.ba : 0), 0);
  const totals = names.map(n => names.reduce((sum, m) => sum + sent(n, m), 0));
  const everything = totals.reduce((a, b) => a + b, 0) || 1;
  const room = full - names.length * (gap + smallest);
  let angle = gap / 2;
  const arcs = names.map((name, i) => {
    const a = { name, total: totals[i], start: angle, end: angle + smallest + totals[i] / everything * room, slices: {} };
    angle = a.end + gap;
    return a;
  });
  arcs.forEach((a, i) => {
    let from = a.start;
    // Starting with the nearest neighbour anticlockwise keeps bands from crossing more than they must.
    for (let step = 1; step <= names.length; step++) {
      const peer = names[(i - step + names.length) % names.length];
      const to = from + (a.total ? sent(a.name, peer) / a.total * (a.end - a.start) : 0);
      a.slices[peer] = [from, to];
      from = to;
    }
    if (!a.total) for (const peer of names) a.slices[peer] = [(a.start + a.end) / 2, (a.start + a.end) / 2];
  });
  const byName = Object.fromEntries(arcs.map(a => [a.name, a]));

  const root = svg("svg", { height: size, viewBox: `${-size / 2} ${-size / 2} ${size} ${size}`, role: "img",
    "aria-label": `Traffic between interfaces: ${pairs.map(p => `${pairName(p)} ${format(p.ab + p.ba, "B")}`).join(", ")}` });
  const interactive = (node, key, tip, open) => {
    node.dataset.key = key;
    node.addEventListener("pointermove", event => { highlight(key); showTip(event, ...tip); });
    node.addEventListener("pointerleave", () => { highlight(); hideTip(); });
    node.addEventListener("click", open);
    root.append(node);
  };

  // Pairs arrive biggest first, so thin bands end up on top where they can be reached.
  for (const p of pairs) {
    const [s0, s1] = byName[p.a].slices[p.b], [t0, t1] = byName[p.b].slices[p.a];
    const r = inner - 3, color = ifColor(p.ab >= p.ba ? p.a : p.b);
    const path = p.a === p.b ? `M${at(s0, r)}${arc(s0, s1, r)}Q0,0 ${at(s0, r)}Z`
      : `M${at(s0, r)}${arc(s0, s1, r)}Q0,0 ${at(t0, r)}${arc(t0, t1, r)}Q0,0 ${at(s0, r)}Z`;
    const group = svg("g");
    group.append(svg("path", { class: "band", d: path, style: `fill:${color};stroke:${color}` }));
    if (Math.max(s1 - s0, t1 - t0) * r < 14) group.append(svg("path", { class: "hit", d: path }));
    interactive(group, pairKey(p), [pairName(p), [[format(p.ab, "B"), `${p.a} → ${p.b}`, ifColor(p.a)],
      ...(p.a === p.b ? [] : [[format(p.ba, "B"), `${p.b} → ${p.a}`, ifColor(p.b)]])]], () => { hideTip(); openFlow(p.a, p.b); });
  }

  const major = niceMax(everything / 14), minor = major / 5;
  for (const a of arcs) {
    const group = svg("g", { class: a.total ? "" : "idle" });
    group.append(svg("path", { style: `fill:${ifColor(a.name)}`,
      d: `M${at(a.start, outer)}${arc(a.start, a.end, outer)}L${at(a.end, inner)}${arc(a.start, a.end, inner, 0)}Z` }));
    const length = (a.end - a.start) * outer, ticked = a.total > major;
    for (let i = 0; ticked && i * minor <= a.total; i++) {
      const t = a.start + i * minor / a.total * (a.end - a.start), labelled = i && i % 5 === 0;
      const [x1, y1] = at(t, outer + 1).split(","), [x2, y2] = at(t, outer + (labelled || !i ? 7 : 4)).split(",");
      group.append(svg("line", { class: "tick", x1, y1, x2, y2 }));
      if (labelled) group.append(radial(t, outer + 10, format(i * minor, "B")));
    }
    const middle = (a.start + a.end) / 2, label = a.name.length > 12 ? `${a.name.slice(0, 11)}…` : a.name;
    if (length > label.length * 8 + 8) {  // along the arc, outside the scale
      const low = middle > Math.PI / 2 && middle < Math.PI * 1.5;
      group.append(svg("text", { class: "ifname", "text-anchor": "middle", "dominant-baseline": "central",
        transform: `translate(${at(middle, outer + (ticked ? 60 : 18))}) rotate(${middle * 180 / Math.PI + (low ? 180 : 0)})` }, label));
    } else {
      const text = radial(middle, outer + (ticked ? 48 : 10), label);
      text.setAttribute("class", "ifname");
      group.append(text);
    }
    const received = names.reduce((sum, m) => sum + (m === a.name ? 0 : sent(m, a.name)), 0);
    interactive(group, a.name, [a.name, [[format(a.total, "B"), "sent from this side", ifColor(a.name)], [format(received, "B"), "sent to it"]]],
      () => { hideTip(); openFlow(a.name); });
  }
  box.replaceChildren(root);

  function radial(t, r, text) {
    const left = t > Math.PI;
    return svg("text", { "text-anchor": left ? "end" : "start", "dominant-baseline": "central",
      transform: `translate(${at(t, r)}) rotate(${t * 180 / Math.PI + (left ? 90 : -90)})` }, text);
  }
}

// b is left out for everything to and from one interface.
async function openFlow(a, b) {
  const mine = ++flowView.detail, { source } = flowView, body = $("flow-body");
  const inside = a === b, far = b ?? "other interfaces";
  $("flow-title").textContent = b == null ? a : pairName({ a, b });
  $("flow-range").textContent = `Last ${PERIODS.find(([h]) => h === hours)[1].replace(/^1 /, "")}`;
  body.replaceChildren(el("div", { className: "empty" }, "Loading…"));
  if (!$("flow").open) $("flow").showModal();
  try {
    const d = await api("/api/flows/detail", { source: source.id, a, b, hours });
    if (mine !== flowView.detail) return;
    const ways = [["sent", `${a} → ${far}`, ifColor(a)], ["received", `${far} → ${a}`, b == null ? "var(--muted)" : ifColor(b)]];
    const used = inside ? ways.slice(0, 1) : ways;
    const series = used.map(([field, label, color]) => ({ label, color, points: d[field] }));
    const logs = (key = "") => {
      $("flow").close();
      pick(source, [a, b].filter(x => x != null).map(name => `"${name}"`).join(" ") + (key && ` ${key}`));
      $("viewer").scrollIntoView({ block: "start" });
    };
    const part = (title, rows) => rows.length ? el("div", {}, el("h3", {}, title), talkerList(rows, logs, ways)) : null;
    body.replaceChildren(...[
      el("div", { className: "stats" }, ...used.map(([field, label, color]) =>
        el("div", {}, el("b", {}, format(d.total[field], "B")), el("span", {}, dot(color), label)))),
      el("div", {}, el("h3", {}, "Traffic over time"),
        lineChart(series, { ...d, unit: "bps", height: 150, label: "Traffic over time" }), chartTable(series, "bps")),
      part(inside ? "Sources" : `Hosts on ${a}`, d.near),
      part(inside ? "Destinations" : b == null ? "Hosts on other interfaces" : `Hosts on ${b}`, d.far),
      part("Applications", d.application),
      el("div", {}, el("button", { className: "action", onclick: () => logs() }, "Show log lines"))].filter(Boolean));
  } catch (error) {
    if (mine === flowView.detail) body.replaceChildren(el("div", { className: "empty" }, `Couldn't load this (${error.message})`));
  }
}
