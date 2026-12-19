"use strict";
// A day's energy for a home battery, drawn as flows from where it came from (left) to where it went (right).
// Colours follow the battery card's power graph.
const ENERGY = {
  solar: { name: "Solar", color: "var(--if3)" }, battery: { name: "Battery", color: "var(--if5)" },
  grid: { name: "Grid", color: "var(--if6)" }, home: { name: "Home", color: "var(--if0)" },
};
const ENERGY_SOURCES = ["solar", "battery", "grid"], ENERGY_USES = ["home", "battery", "grid"];
const kwh = value => `${value < 10 ? value.toFixed(2) : value.toFixed(1)} kWh`;
const percent = (part, whole) => !(whole > 0) ? "" : part > 0 && part / whole < .005 ? "<1%" : `${Math.round(part / whole * 100)}%`;

// Spreads label centres at least gap apart, keeping them within [top, bottom].
function spread(centres, gap, top, bottom) {
  const out = centres.map(c => Math.max(top, Math.min(bottom, c)));
  for (let i = 1; i < out.length; i++) out[i] = Math.max(out[i], out[i - 1] + gap);
  if (out.length && out.at(-1) > bottom) {
    out[out.length - 1] = bottom;
    for (let i = out.length - 2; i >= 0; i--) out[i] = Math.min(out[i], out[i + 1] - gap);
  }
  return out;
}

// minShare: leave out sources, uses and flows smaller than this share of the whole, so the labels stay readable.
function energyChart(data, width, { minShare = 0 } = {}) {
  const whole = Math.max(...[data.sources, data.uses].map(side => Object.values(side).reduce((n, v) => n + v, 0)));
  const big = value => value > 0 && value >= whole * minShare;
  const left = ENERGY_SOURCES.filter(k => big(data.sources[k])), right = ENERGY_USES.filter(k => big(data.uses[k]));
  const total = Math.max(left.reduce((n, k) => n + data.sources[k], 0), right.reduce((n, k) => n + data.uses[k], 0));
  const narrow = width < 480;  // no room for shares beside the amounts; they're in the tooltips
  const LABEL = narrow ? 64 : 100, BAR = 10, GAP = 12, LINE = 40;
  const height = Math.max(220, Math.max(left.length, right.length) * (LINE + 8));
  const x0 = LABEL, x1 = width - LABEL - BAR, mid = (x0 + BAR + x1) / 2;
  const scale = (height - GAP * (Math.max(left.length, right.length) - 1)) / total;
  const place = (keys, values) => {
    let y = 0;
    return Object.fromEntries(keys.map(k => { const h = Math.max(2, values[k] * scale), node = { y, h, used: 0 }; y += h + GAP; return [k, node]; }));
  };
  const from = place(left, data.sources), to = place(right, data.uses);
  const root = svg("svg", { class: "energy", width, height, viewBox: `0 0 ${width} ${height}`, role: "img",
    "aria-label": `Energy on ${data.day}: ${left.map(k => `${ENERGY[k].name} ${kwh(data.sources[k])}`).join(", ")}` });
  const bands = svg("g", { class: "bands" });
  for (const f of [...data.flows].sort((a, b) => ENERGY_USES.indexOf(a.to) - ENERGY_USES.indexOf(b.to))) {
    const a = from[f.from], b = to[f.to];
    if (!a || !b || !big(f.kwh)) continue;
    const h = f.kwh * scale, ya = a.y + a.used, yb = b.y + b.used;
    a.used += h; b.used += h;
    const path = svg("path", { fill: ENERGY[f.from].color, d: `M${x0 + BAR},${ya}C${mid},${ya} ${mid},${yb} ${x1},${yb}`
      + `L${x1},${yb + h}C${mid},${yb + h} ${mid},${ya + h} ${x0 + BAR},${ya + h}Z` });
    const tip = [`${ENERGY[f.from].name} → ${ENERGY[f.to].name}`, [[kwh(f.kwh), `· ${percent(f.kwh, data.uses[f.to])} of ${ENERGY[f.to].name.toLowerCase()},`
      + ` ${percent(f.kwh, data.sources[f.from])} of ${ENERGY[f.from].name.toLowerCase()}`, ENERGY[f.from].color]]];
    path.addEventListener("pointermove", event => showTip(event, ...tip));
    path.addEventListener("pointerleave", hideTip);
    bands.append(path);
  }
  root.append(bands);
  const side = (nodes, values, x, anchor, labelX) => {
    const keys = Object.keys(nodes), sum = keys.reduce((n, k) => n + values[k], 0);
    const centres = spread(keys.map(k => nodes[k].y + nodes[k].h / 2), LINE, LINE / 2, height - LINE / 2);
    keys.forEach((k, i) => {
      root.append(svg("rect", { x, y: nodes[k].y, width: BAR, height: nodes[k].h, rx: 2, fill: ENERGY[k].color }));
      const label = svg("text", { x: labelX, y: centres[i] - 3, "text-anchor": anchor, class: "name" }, ENERGY[k].name);
      const value = svg("text", { x: labelX, y: centres[i] + 13, "text-anchor": anchor, class: "value" });
      value.append(svg("tspan", { class: "kwh" }, kwh(values[k])));
      if (!narrow) value.append(svg("tspan", { class: "share", dx: 5 }, percent(values[k], sum)));
      root.append(label, value);
    });
  };
  side(from, data.sources, x0, "end", x0 - 8);
  side(to, data.uses, x1, "start", x1 + BAR + 8);
  return root;
}

function energyTable(data) {
  return el("details", {}, el("summary", {}, "Show as table"), el("table", {},
    el("tr", {}, el("th", {}, "From"), el("th", {}, "To"), el("th", { className: "num" }, "Energy")),
    ...data.flows.map(f => el("tr", {}, el("td", {}, ENERGY[f.from].name), el("td", {}, ENERGY[f.to].name), el("td", { className: "num" }, kwh(f.kwh))))));
}
