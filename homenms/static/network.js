"use strict";
// The network map, in three dimensions: springs between linked things, everything pushing everything else away, and
// depth from the internet pulling gently downwards. Drag a piece (mouse or finger) and the rest follows; let go and it
// springs back. Drag the background to turn the whole thing round and look at it from another side.

const map = $("map"), panel = $("map-panel"), panelBody = $("panel-body");
const still = matchMedia("(prefers-reduced-motion: reduce)");
const LAYER = 130;            // the height of each step away from the internet
const DISTANCE = 1500;        // from the eye to the middle of the map: smaller is more perspective
const FRONT = { yaw: 0.5, pitch: 0.32 };  // the view to start with: a little from one side, a little from above
const RING = { up: "var(--good)", warning: "var(--warning)", down: "var(--critical)", off: "var(--none)", pending: "var(--none)" };
const HOW = {
  traffic: "Traffic matched at both ends", description: "Named in the switch port's description", wifi: "Wi-Fi",
  config: "Set in the config", wan: "The firewall's internet port", network: "One of the firewall's networks",
  port: "A switch port with something on it", somewhere: "On this network, port not known",
};

const badge = status => el("span", { className: `status ${status}` }, el("i", { "aria-hidden": "true" }, STATUS[status][0]), STATUS[status][1]);
let nodes = new Map(), links = [], view = { x: 0, y: 0, k: 1 }, alpha = 0, frame = 0, selected = null, fitted = false, moved = false;
const camera = { ...FRONT, pivot: { x: 0, y: 0, z: 0 } };
let spinning = false, spinFrame = 0, order = "";
const owner = new WeakMap();  // what each drawn piece stands for
const show = { rates: true, clients: true };
const layer = { rings: svg("g", { class: "rings" }), links: svg("g"), labels: svg("g", { class: "rates" }), nodes: svg("g") };
const viewport = svg("g");
viewport.append(layer.rings, layer.links, layer.labels, layer.nodes);
map.append(viewport);

// --- what things look like ---
const radius = n => n.kind === "internet" ? 26 : n.kind === "client" ? 6 : n.kind === "port" ? 8 : n.kind === "somewhere" ? 10
  : n.kind === "network" ? 14 : ({ firewall: 24, switch: 21, accesspoint: 19, nas: 18 }[n.type] || 15);
const short = bps => bps == null ? "–" : bps < 1e3 ? `${Math.round(bps)}` : bps < 1e6 ? `${(bps / 1e3).toFixed(bps < 1e4 ? 1 : 0)}k`
  : bps < 1e9 ? `${(bps / 1e6).toFixed(bps < 1e7 ? 1 : 0)}M` : `${(bps / 1e9).toFixed(1)}G`;
// Counters read a moment apart can add up to a little more than the link can carry: never show more than it can.
const cap = (l, v) => v != null && l.speed ? Math.min(v, l.speed) : v;
const rate = (l, v) => `${format(cap(l, v), "bps")}${v != null && l.speed && v >= 0.95 * l.speed ? " (full speed)" : ""}`;
const trim = (text, most = 18) => text.length > most ? `${text.slice(0, most - 1)}…` : text;
const width = l => l.meter ? Math.min(9, 1.5 + 2.2 * Math.log10(1 + ((l.down || 0) + (l.up || 0)) / 1e5)) : l.how === "wifi" ? 1.3 : 1;
const busy = l => l.speed && Math.max(l.down || 0, l.up || 0) / l.speed > 0.7;
const visible = n => show.clients || n.kind !== "client";
const glyph = n => {
  if (n.kind === "internet") return svg("path", { class: "glyph", d: "M-13 6a7 7 0 0 1 1-13 9 9 0 0 1 17-2 7 7 0 0 1 8 8 6 6 0 0 1-2 7z" });
  const icon = n.vendor && vendorIcon(n.vendor);
  if (icon) {
    const r = radius(n), w = Math.min(r * 1.35, Number(icon.getAttribute("width")) * (r * 1.1) / 24), h = w * Number(icon.getAttribute("height")) / Number(icon.getAttribute("width"));
    for (const [k, v] of Object.entries({ x: -w / 2, y: -h / 2, width: w, height: h })) icon.setAttribute(k, v);
    return icon;
  }
  const letters = { firewall: "FW", router: "RT", switch: "SW", accesspoint: "AP", nas: "NAS", printer: "PR", camera: "CAM", server: "SRV", tv: "TV", alarm: "AL", battery: "BAT", car: "CAR" };
  const text = n.kind === "somewhere" ? "?" : n.kind === "device" ? (letters[n.type] || "•") : "";
  return text ? svg("text", { class: "glyph-text", "text-anchor": "middle", dy: "0.35em" }, text) : null;
};

function drawNode(n) {
  const r = radius(n);
  n.r = r;
  n.g = svg("g", { class: `node ${n.kind}${n.unplaced ? " unplaced" : ""}`, tabindex: n.kind === "client" ? -1 : 0, role: "button",
    "aria-label": `${n.label}${n.status ? `, ${STATUS[n.status]?.[1] || n.status}` : ""}` });
  n.ring = svg("circle", { r, class: "disc" });
  n.g.append(n.ring);
  const mark = glyph(n);
  if (mark) n.g.append(mark);
  if (n.kind === "device" && n.status && STATUS[n.status]) {  // the state as a symbol too, not only a colour
    n.badge = svg("g", { class: `badge ${n.status}`, transform: `translate(${r * 0.72},${-r * 0.72})` });
    n.badge.append(svg("circle", { r: 6.5 }), svg("text", { "text-anchor": "middle", dy: "0.35em" }, STATUS[n.status][0]));
    n.g.append(n.badge);
  }
  if (n.kind !== "client" || n.label) {
    n.g.append(svg("text", { class: `label${n.kind === "client" ? " small" : ""}`, "text-anchor": "middle", y: r + 13 }, trim(n.label, n.kind === "client" ? 14 : 20)));
  }
  owner.set(n.g, { node: n });
  n.g.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose({ node: n }); } });
  n.g.addEventListener("pointermove", e => { if (e.pointerType === "mouse" && !drag) tipFor(e, { node: n }); });
  n.g.addEventListener("pointerleave", hideTip);
  style(n);
  layer.nodes.append(n.g);
}
function style(n) {
  n.ring.style.stroke = n.kind === "device" ? RING[n.status] || "var(--none)" : "";
  if (n.badge) {
    n.badge.setAttribute("class", `badge ${n.status}`);
    n.badge.querySelector("text").textContent = STATUS[n.status]?.[0] || "";
  }
}
function drawLink(l) {
  l.line = svg("line", { class: `link ${l.how}${l.away ? " away" : ""}` });
  l.hit = svg("line", { class: "hit" });
  l.text = svg("text", { class: "rate", "text-anchor": "middle", dy: "-0.4em" });
  owner.set(l.hit, { link: l });
  l.hit.addEventListener("pointermove", ev => { if (ev.pointerType === "mouse" && !drag) tipFor(ev, { link: l }); });
  l.hit.addEventListener("pointerleave", hideTip);
  layer.links.append(l.line, l.hit);
  layer.labels.append(l.text);
  restyle(l);
}
function restyle(l) {
  l.line.classList.toggle("busy", !!busy(l));
  l.text.textContent = l.meter ? `↓${short(cap(l, l.down))} ↑${short(cap(l, l.up))}` : "";
}

// --- the springs ---
function tick() {
  const list = [...nodes.values()].filter(visible);
  const active = links.filter(l => visible(l.source) && visible(l.target));
  const count = new Map();
  for (const l of active) for (const n of [l.source, l.target]) count.set(n, (count.get(n) || 0) + 1);
  for (const l of active) {  // springs
    const s = l.source, t = l.target, length = l.target.kind === "client" ? 34 + s.r : l.how === "port" || l.how === "somewhere" ? 50 + s.r
      : l.target.kind === "network" ? 80 : 70 + s.r + t.r;
    let dx = t.x + t.vx - s.x - s.vx || 1e-6, dy = t.y + t.vy - s.y - s.vy || 1e-6, dz = t.z + t.vz - s.z - s.vz || 1e-6;
    const d = Math.hypot(dx, dy, dz), pull = (d - length) / d * alpha / Math.min(count.get(s), count.get(t));
    dx *= pull; dy *= pull; dz *= pull;
    const bias = count.get(s) / (count.get(s) + count.get(t));
    t.vx -= dx * bias; t.vy -= dy * bias; t.vz -= dz * bias; s.vx += dx * (1 - bias); s.vy += dy * (1 - bias); s.vz += dz * (1 - bias);
  }
  for (let i = 0; i < list.length; i++) {  // everything pushes everything else away; nothing overlaps
    const a = list[i];
    for (let j = i + 1; j < list.length; j++) {
      const b = list[j];
      let dx = b.x - a.x || (Math.random() - 0.5), dy = b.y - a.y || (Math.random() - 0.5), dz = b.z - a.z || (Math.random() - 0.5);
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 > 360000) continue;
      const strength = (a.kind === "client" || b.kind === "client" ? 120 : 520) * alpha / Math.max(d2, 64);
      a.vx -= dx * strength; a.vy -= dy * strength; a.vz -= dz * strength; b.vx += dx * strength; b.vy += dy * strength; b.vz += dz * strength;
      const gap = a.r + b.r + 8, d = Math.sqrt(d2);
      if (d < gap) {
        const push = (gap - d) / d * 0.25;
        a.vx -= dx * push; a.vy -= dy * push; a.vz -= dz * push; b.vx += dx * push; b.vy += dy * push; b.vz += dz * push;
      }
    }
  }
  const narrow = map.clientWidth < 600;  // a phone held upright: squeeze sideways, stretch downwards
  for (const n of list) {  // depth pulls down, the middle pulls in; what isn't joined to anything is kept close
    const centre = (n.unplaced ? 0.03 : narrow ? 0.012 : 0.002) * alpha;
    n.vy += ((n.depth || 0) * (narrow ? LAYER * 1.4 : LAYER) - n.y) * 0.03 * alpha;
    n.vx -= n.x * centre; n.vz -= n.z * centre;
    if (n.fx != null) { n.x = n.fx; n.y = n.fy; n.z = n.fz; n.vx = n.vy = n.vz = 0; continue; }
    n.vx *= 0.6; n.vy *= 0.6; n.vz *= 0.6;
    n.x += n.vx; n.y += n.vy; n.z += n.vz;
  }
  alpha += ((drag ? 0.3 : 0) - alpha) * 0.0228;
}
// --- the camera: turn round the middle of the map, then perspective ---
function project(x, y, z) {
  const p = camera.pivot, cy = Math.cos(camera.yaw), sy = Math.sin(camera.yaw), cp = Math.cos(camera.pitch), sp = Math.sin(camera.pitch);
  const dx = x - p.x, dy = y - p.y, dz = z - p.z;
  const x1 = dx * cy + dz * sy, z1 = -dx * sy + dz * cy;
  const y2 = dy * cp - z1 * sp, z2 = dy * sp + z1 * cp;
  const s = DISTANCE / Math.max(DISTANCE * 0.25, DISTANCE + z2);
  return { X: x1 * s, Y: y2 * s + p.y, s, Z: z2 };
}
// Where in the world a point on the screen is, at a given distance from the eye: for dragging a piece.
function unproject(X, Y, Z) {
  const p = camera.pivot, cy = Math.cos(camera.yaw), sy = Math.sin(camera.yaw), cp = Math.cos(camera.pitch), sp = Math.sin(camera.pitch);
  const s = DISTANCE / Math.max(DISTANCE * 0.25, DISTANCE + Z), x1 = X / s, y2 = (Y - p.y) / s;
  const dy = y2 * cp + Z * sp, z1 = -y2 * sp + Z * cp;
  return { x: p.x + x1 * cy - z1 * sy, y: p.y + dy, z: p.z + x1 * sy + z1 * cy };
}
const fog = z => Math.max(0.3, Math.min(1, 1 - z / 900));  // farther away, fainter
function rings(list) {
  // A faint ring round each step away from the internet, like the floors of a building, to show the depth.
  const floors = new Map();
  for (const n of list) if (n.kind !== "client" && !n.unplaced) floors.set(n.depth, [...(floors.get(n.depth) || []), n]);
  const paths = [];
  for (const [, here] of floors) {
    if (here.length < 2) continue;
    const cx = here.reduce((a, n) => a + n.x, 0) / here.length, cz = here.reduce((a, n) => a + n.z, 0) / here.length;
    const cy = here.reduce((a, n) => a + n.y, 0) / here.length;
    const r = Math.max(...here.map(n => Math.hypot(n.x - cx, n.z - cz))) + 40;
    let d = "";
    for (let i = 0; i <= 48; i++) {
      const a = i / 48 * Math.PI * 2, q = project(cx + r * Math.cos(a), cy, cz + r * Math.sin(a));
      d += `${i ? "L" : "M"}${q.X.toFixed(1)},${q.Y.toFixed(1)}`;
    }
    paths.push(svg("path", { d: d + "Z", class: "ring" }));
  }
  layer.rings.replaceChildren(...paths);
}
function render() {
  const list = [...nodes.values()].filter(visible);
  if (list.length) {  // turn round the middle of what's shown
    camera.pivot = { x: 0, y: (Math.min(...list.map(n => n.y)) + Math.max(...list.map(n => n.y))) / 2, z: 0 };
  }
  for (const n of nodes.values()) {
    Object.assign(n, project(n.x, n.y, n.z));
    n.g.style.display = visible(n) ? "" : "none";
    const size = Math.max(0.55, Math.min(1.5, n.s));
    n.g.setAttribute("transform", `translate(${n.X.toFixed(1)},${n.Y.toFixed(1)}) scale(${size.toFixed(3)})`);
    n.g.style.opacity = fog(n.Z).toFixed(2);
  }
  // Nearer pieces are drawn over farther ones.
  const sorted = list.slice().sort((a, b) => b.Z - a.Z), now = sorted.map(n => n.id).join("|");
  if (now !== order) { order = now; layer.nodes.append(...sorted.map(n => n.g)); }
  for (const l of links) {
    const on = visible(l.source) && visible(l.target), a = l.source, b = l.target;
    for (const e of [l.line, l.hit]) {
      e.style.display = on ? "" : "none";
      e.setAttribute("x1", a.X); e.setAttribute("y1", a.Y); e.setAttribute("x2", b.X); e.setAttribute("y2", b.Y);
    }
    l.line.style.strokeWidth = (width(l) * Math.max(0.5, Math.min(1.6, (a.s + b.s) / 2))).toFixed(2);
    l.line.style.strokeOpacity = fog((a.Z + b.Z) / 2).toFixed(2);
    l.text.style.display = on && show.rates && l.meter ? "" : "none";
    if (on && l.meter) {
      const angle = Math.atan2(b.Y - a.Y, b.X - a.X) * 180 / Math.PI;
      const upright = angle > 90 || angle < -90 ? angle + 180 : angle;  // never upside down
      l.text.setAttribute("transform", `translate(${(a.X + b.X) / 2},${(a.Y + b.Y) / 2}) rotate(${upright})`);
      l.text.style.opacity = fog((a.Z + b.Z) / 2).toFixed(2);
    }
  }
  rings(list);
  viewport.setAttribute("transform", `translate(${view.x},${view.y}) scale(${view.k})`);
}
function turn(yaw, pitch) {
  camera.yaw = (camera.yaw + yaw) % (Math.PI * 2);
  camera.pitch = Math.max(-1.45, Math.min(1.45, camera.pitch + pitch));  // not quite straight down or up
  render();
}
function spin() {
  if (spinFrame) return;
  const step = () => {
    spinFrame = spinning && !still.matches ? requestAnimationFrame(step) : 0;
    if (spinFrame && !drag) turn(0.004, 0);
  };
  step();
}
function run() {
  if (frame) return;
  const step = () => {
    tick();
    render();
    frame = alpha > 0.005 || drag ? requestAnimationFrame(step) : 0;
    if (!frame && !moved) fit();  // settled: frame it, unless someone has already moved the view
  };
  if (still.matches && !drag) {  // no motion wanted: work it out, then show the result
    while (alpha > 0.005) tick();
    render();
    return;
  }
  frame = requestAnimationFrame(step);
}
const heat = (to = 0.6) => { alpha = Math.max(alpha, to); run(); };

// --- dragging, panning and zooming, by mouse or fingers ---
let drag = null;
const pointers = new Map();
const toWorld = (x, y) => {
  const box = map.getBoundingClientRect();
  return { x: (x - box.left - view.x) / view.k, y: (y - box.top - view.y) / view.k };
};
function grab(event, n) {
  hideTip();
  const at = toWorld(event.clientX, event.clientY);
  drag = { node: n, id: event.pointerId, start: [event.clientX, event.clientY], time: Date.now(), moved: false, dx: n.X - at.x, dy: n.Y - at.y, depth: n.Z };
  n.fx = n.x; n.fy = n.y; n.fz = n.z;
  heat(0.3);
}
map.addEventListener("pointerdown", event => {
  pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  map.setPointerCapture(event.pointerId);
  if (pointers.size >= 2) {  // a pinch takes over from whatever one finger was doing
    if (drag?.node) drag.node.fx = drag.node.fy = drag.node.fz = null;
    const [a, b] = [...pointers.values()];
    drag = { pinch: true, distance: Math.hypot(a.x - b.x, a.y - b.y), middle: [(a.x + b.x) / 2, (a.y + b.y) / 2], view: { ...view }, moved: true };
    moved = true;
    return;
  }
  const what = owner.get(event.target.closest?.(".node, .hit"));
  if (what?.node) grab(event, what.node);
  else if (what?.link) drag = { link: what.link, id: event.pointerId, start: [event.clientX, event.clientY], time: Date.now(), moved: false };
  else {  // the background: turn the map round, or with Shift (or the right or middle button) move it about
    const pan = event.shiftKey || event.button === 1 || event.button === 2;
    drag = { pan, turn: !pan, id: event.pointerId, start: [event.clientX, event.clientY], last: [event.clientX, event.clientY],
      time: Date.now(), moved: false, view: { ...view } };
  }
});
map.addEventListener("pointermove", event => {
  if (pointers.has(event.pointerId)) pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  if (!drag) return;
  if (drag.start && Math.hypot(event.clientX - drag.start[0], event.clientY - drag.start[1]) > 5) drag.moved = true;
  if (drag.node && event.pointerId === drag.id) {
    const at = toWorld(event.clientX, event.clientY), to = unproject(at.x + drag.dx, at.y + drag.dy, drag.depth);
    drag.node.fx = to.x; drag.node.fy = to.y; drag.node.fz = to.z;
    heat(0.3);
  } else if (drag.turn && event.pointerId === drag.id) {
    turn((event.clientX - drag.last[0]) * 0.008, -(event.clientY - drag.last[1]) * 0.008);
    drag.last = [event.clientX, event.clientY];
  } else if (drag.pan && event.pointerId === drag.id) {
    if (drag.moved) moved = true;
    view.x = drag.view.x + event.clientX - drag.start[0];
    view.y = drag.view.y + event.clientY - drag.start[1];
    render();
  } else if (drag.pinch && pointers.size >= 2) {
    const [a, b] = [...pointers.values()], box = map.getBoundingClientRect();
    const k = Math.max(0.2, Math.min(4, drag.view.k * Math.hypot(a.x - b.x, a.y - b.y) / drag.distance));
    const mx = (a.x + b.x) / 2 - box.left, my = (a.y + b.y) / 2 - box.top, ox = drag.middle[0] - box.left, oy = drag.middle[1] - box.top;
    view.k = k;
    view.x = mx - (ox - drag.view.x) * k / drag.view.k;
    view.y = my - (oy - drag.view.y) * k / drag.view.k;
    render();
  }
});
function letGo(event) {
  pointers.delete(event.pointerId);
  if (!drag) return;
  if (drag.pinch) { if (!pointers.size) drag = null; return; }
  if (event.pointerId !== drag.id) return;
  const tap = !drag.moved && Date.now() - drag.time < 500;
  if (drag.node) {
    drag.node.fx = drag.node.fy = drag.node.fz = null;  // springs back into place
    if (tap) choose({ node: drag.node });
  } else if (drag.link && tap) choose({ link: drag.link });
  else if ((drag.pan || drag.turn) && tap) choose(null);
  drag = null;
  heat(0.25);
}
map.addEventListener("pointerup", letGo);
map.addEventListener("pointercancel", letGo);
// The focus ring shows when the map was reached by keyboard (for the arrow keys), not after every drag.
let byKeys = false;
document.addEventListener("keydown", () => { byKeys = true; }, true);
document.addEventListener("pointerdown", () => { byKeys = false; }, true);
map.addEventListener("focus", () => map.classList.toggle("keys", byKeys));
map.addEventListener("contextmenu", event => event.preventDefault());  // the right button moves the map
map.addEventListener("keydown", event => {  // the arrow keys turn it, when the map itself has the focus
  if (event.target !== map) return;
  const by = { ArrowLeft: [-0.15, 0], ArrowRight: [0.15, 0], ArrowUp: [0, 0.12], ArrowDown: [0, -0.12] }[event.key];
  if (by) { event.preventDefault(); map.classList.add("keys"); turn(...by); }
});
map.addEventListener("wheel", event => {
  event.preventDefault();
  moved = true;
  const box = map.getBoundingClientRect(), x = event.clientX - box.left, y = event.clientY - box.top;
  if (!event.ctrlKey && Math.abs(event.deltaX) > Math.abs(event.deltaY)) { view.x -= event.deltaX; render(); return; }
  const k = Math.max(0.2, Math.min(4, view.k * Math.exp(-event.deltaY * (event.ctrlKey ? 0.01 : 0.0015))));
  view.x = x - (x - view.x) * k / view.k;
  view.y = y - (y - view.y) * k / view.k;
  view.k = k;
  render();
}, { passive: false });

function fit() {
  const list = [...nodes.values()].filter(visible);
  if (!list.length) return;
  const box = map.getBoundingClientRect();
  render();
  const xs = list.map(n => n.X), ys = list.map(n => n.Y);
  const left = Math.min(...xs) - 40, right = Math.max(...xs) + 40, top = Math.min(...ys) - 40, bottom = Math.max(...ys) + 50;
  view.k = Math.max(0.2, Math.min(1.6, box.width / (right - left), box.height / (bottom - top)));
  view.x = (box.width - (right - left) * view.k) / 2 - left * view.k;
  view.y = (box.height - (bottom - top) * view.k) / 2 - top * view.k;
  render();
}

// --- details ---
function rows(pairs) {
  return el("dl", { className: "facts" }, ...pairs.filter(([, v]) => v != null && v !== "").flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
}
const ends = l => l.ends.map((e, i) => e ? `${e[0]} ${e[1]}` : (i ? l.target : l.source).label);
function linkFacts(l) {
  const away = l.source.kind === "internet" ? "From the internet" : "Away from the internet", back = l.source.kind === "internet" ? "To the internet" : "Towards the internet";
  return [
    ["Between", ends(l).join(" ↔ ")],
    ["Found by", l.how === "traffic" ? `${HOW.traffic} (${Math.round(l.match * 100)}% alike over the last day)` : l.away ? "Wi-Fi, where it last joined" : HOW[l.how]],
    ["Speed", l.speed ? format(l.speed, "bps") : null],
    [`${away} now`, l.meter ? rate(l, l.down) : null], [`${back} now`, l.meter ? rate(l, l.up) : null],
    ["Average, last day", l.meter && l.avg_down != null ? `↓ ${rate(l, l.avg_down)} · ↑ ${rate(l, l.avg_up)}` : null],
    ["Busiest 10 minutes", l.meter && l.peak_down != null ? `↓ ${rate(l, l.peak_down)} · ↑ ${rate(l, l.peak_up)}` : null],
    ["Errors", l.errors ? `${l.errors.toLocaleString()} since the switch started` : null],
    ["Signal", l.signal != null ? `${l.signal} dBm${l.band ? ` · ${l.band}` : ""}${l.rate ? ` · ${l.rate} Mbps` : ""}` : null],
    ["Measured at", l.meter ? `${l.meter.device} ${l.meter.port}` : null],
  ];
}
function choose(what) {
  selected = what;
  for (const n of nodes.values()) n.g.classList.toggle("chosen", what?.node === n);
  for (const l of links) l.line.classList.toggle("chosen", what?.link === l);
  if (!what) { panel.hidden = true; return; }
  panel.hidden = false;
  if (what.node) {
    const n = what.node;
    const mine = links.filter(l => l.source === n || l.target === n);
    const page = n.link && /^https?:\/\//i.test(n.link) ? el("a", { className: "action", href: n.link, target: "_blank", rel: "noopener noreferrer" }, "Open web page") : null;
    panelBody.replaceChildren(...[
      el("h2", {}, n.label), n.status ? badge(n.status) : null,
      rows([["Type", n.kind === "device" ? TYPES[n.type] : { internet: "The internet", network: "A network of the firewall's", port: `${n.device} ${n.port}`,
        client: "Wi-Fi client", somewhere: "Devices whose switch port isn't known" }[n.kind]],
        ["Address", n.host || n.ip], ["MAC address", n.mac], ["Made by", n.maker],
        ["Not placed", n.unplaced ? "Nothing yet shows where this connects. Add it under links: in the config." : null]]),
      page,
      mine.length ? el("h3", {}, "Links") : null,
      ...mine.map(l => el("button", { className: "linkrow", onclick: () => choose({ link: l }) },
        el("span", {}, (l.source === n ? l.target : l.source).label), el("span", { className: "muted" }, l.meter ? `↓${short(cap(l, l.down))} ↑${short(cap(l, l.up))}` : HOW[l.how])))].filter(Boolean));
    return;
  }
  const l = what.link;
  const chart = el("div", {}, l.meter ? el("div", { className: "muted" }, "Loading…") : null);
  panelBody.replaceChildren(el("h2", {}, `${l.source.label} → ${l.target.label}`), rows(linkFacts(l)), chart);
  if (!l.meter) return;
  api("/api/history", { device: l.meter.device, metric: [l.meter.down, l.meter.up], hours: 24 }).then(data => {
    if (selected?.link !== l) return;
    const series = [{ key: l.meter.down, label: "↓ Away from the internet", color: "var(--in)", points: data.series[l.meter.down] ?? [] },
      { key: l.meter.up, label: "↑ Towards it", color: "var(--out)", points: data.series[l.meter.up] ?? [] }];
    chart.replaceChildren(el("h3", {}, "Last 24 hours"), legend(series), lineChart(series, { ...data, unit: "bps", height: 140, label: `Traffic between ${l.source.label} and ${l.target.label}` }), chartTable(series, "bps"));
  }).catch(error => chart.replaceChildren(el("div", { className: "message" }, error.message)));
}
$("panel-close").addEventListener("click", () => choose(null));
function tipFor(event, { node, link }) {
  if (node) {
    showTip(event, node.kind === "device" ? TYPES[node.type] : node.kind, [[node.label, node.status ? STATUS[node.status]?.[1] || "" : ""]]);
  } else if (link.meter) {
    showTip(event, ends(link).join(" ↔ "), [[rate(link, link.down), "↓ away from the internet", "var(--in)"], [rate(link, link.up), "↑ towards it", "var(--out)"]]);
  } else {
    showTip(event, ends(link).join(" ↔ "), [[link.away ? "Wi-Fi, last joined" : HOW[link.how], ""]]);
  }
}

// --- the data ---
function table() {
  const list = links.filter(l => l.how !== "wifi" || l.target.kind !== "client");
  $("map-table").replaceChildren(el("table", {}, el("tr", {}, ...["From", "To", "Found by", "↓ now", "↑ now", "↓ day average", "↑ day average", "Speed"].map(h => el("th", {}, h))),
    ...list.map(l => el("tr", {}, ...[ends(l)[0], ends(l)[1], l.how === "traffic" ? `Traffic (${Math.round(l.match * 100)}%)` : HOW[l.how],
      l.meter ? rate(l, l.down) : "", l.meter ? rate(l, l.up) : "", l.meter ? rate(l, l.avg_down) : "",
      l.meter ? rate(l, l.avg_up) : "", l.speed ? format(l.speed, "bps") : ""].map(v => el("td", {}, v))))));
}
function place(fresh) {
  // A new piece starts beside what it's linked to (or in its row), so the first layout is close to a tree already.
  const children = new Map();
  for (const l of fresh.links) children.set(l.nodes[0], [...(children.get(l.nodes[0]) || []), l.nodes[1]]);
  let column = 0;
  const seen = new Set(), at = new Map();
  const walk = id => {
    if (seen.has(id)) return at.get(id)?.x ?? 0;
    seen.add(id);
    const kids = (children.get(id) || []).filter(k => !seen.has(k));
    const x = kids.length ? kids.map(walk).reduce((a, b) => a + b, 0) / kids.length : (column++) * 46;
    at.set(id, { x });
    return x;
  };
  for (const n of fresh.nodes.slice().sort((a, b) => a.depth - b.depth)) walk(n.id);
  const middle = (column * 46) / 2;
  return id => (at.get(id)?.x ?? 0) - middle;
}
async function refresh() {
  let fresh;
  try {
    fresh = await api("/api/topology");
  } catch (error) {
    $("summary").textContent = `Couldn't load the map (${error.message})`;
    return;
  }
  const startX = place(fresh), before = new Set(nodes.keys());
  let changed = false;
  for (const data of fresh.nodes) {
    let n = nodes.get(data.id);
    if (!n) {
      n = { ...data, x: startX(data.id) + Math.random() * 4, y: data.depth * LAYER + Math.random() * 4, z: (Math.random() - 0.5) * 240,
        vx: 0, vy: 0, vz: 0 };
      nodes.set(data.id, n);
      drawNode(n);
      changed = true;
    } else {
      Object.assign(n, data);
      style(n);
    }
    before.delete(data.id);
  }
  for (const id of before) { nodes.get(id).g.remove(); nodes.delete(id); changed = true; }
  const old = new Map(links.map(l => [`${l.nodes[0]}|${l.nodes[1]}|${l.how}`, l]));
  const next = [];
  for (const data of fresh.links) {
    const key = `${data.nodes[0]}|${data.nodes[1]}|${data.how}`;
    let l = old.get(key);
    if (l) { Object.assign(l, data); old.delete(key); restyle(l); } else { l = { ...data }; drawLink(l); changed = true; }
    l.source = nodes.get(l.nodes[0]); l.target = nodes.get(l.nodes[1]);
    next.push(l);
  }
  for (const l of old.values()) { l.line.remove(); l.hit.remove(); l.text.remove(); changed = true; }
  links = next;
  const devices = fresh.nodes.filter(n => n.kind === "device"), loose = devices.filter(n => n.unplaced).length;
  $("summary").textContent = [`${devices.length} devices`, `${links.filter(l => l.how === "traffic").length} cables found from traffic`,
    loose && `${loose} not placed`].filter(Boolean).join(" · ");
  table();
  if (selected) choose(selected.node ? (nodes.get(selected.node.id) ? { node: nodes.get(selected.node.id) } : null) : links.includes(selected.link) ? selected : null);
  if (changed) heat(fitted ? 0.4 : 1);
  render();
  if (!fitted) {  // a first view while it settles; it's framed again once it has
    fitted = true;
    if (still.matches) fit(); else setTimeout(() => { if (!moved) fit(); }, 600);
  }
}
$("show-rates").addEventListener("change", e => { show.rates = e.target.checked; render(); });
$("show-clients").addEventListener("change", e => { show.clients = e.target.checked; heat(0.5); });
$("shake").addEventListener("click", () => {
  for (const n of nodes.values()) { n.vx += (Math.random() - 0.5) * 40; n.vy += (Math.random() - 0.5) * 40; n.vz += (Math.random() - 0.5) * 40; }
  moved = false;  // framed again once it settles
  heat(1);
});
$("fit").addEventListener("click", () => { moved = false; fit(); });
$("front").addEventListener("click", () => {  // back to the first view, turning smoothly
  const from = { yaw: camera.yaw, pitch: camera.pitch }, started = performance.now();
  const target = { yaw: from.yaw + Math.atan2(Math.sin(FRONT.yaw - from.yaw), Math.cos(FRONT.yaw - from.yaw)), pitch: FRONT.pitch };
  spinning = $("spin").checked = false;
  const step = now => {
    const t = still.matches ? 1 : Math.min(1, (now - started) / 600), e = 1 - (1 - t) ** 3;
    camera.yaw = from.yaw + (target.yaw - from.yaw) * e; camera.pitch = from.pitch + (target.pitch - from.pitch) * e;
    render();
    if (t < 1) requestAnimationFrame(step); else { moved = false; fit(); }
  };
  requestAnimationFrame(step);
});
$("spin").addEventListener("change", e => { spinning = e.target.checked; spin(); });
if (still.matches) $("spin").closest("label").hidden = true;
$("map-legend").append(
  el("span", {}, el("span", { className: "key line" }), "Cable"), el("span", {}, el("span", { className: "key dashed" }), "Wi-Fi"),
  el("span", {}, el("span", { className: "key dotted" }), "Port not known"), el("span", {}, "↓ away from the internet · ↑ towards it"));
refresh();
setInterval(refresh, 60000);
