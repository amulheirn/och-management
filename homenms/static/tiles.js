"use strict";
// Arrangeable tiles (the Nerd Zone's, the Server page's graphs). The layout is remembered per browser and page, in localStorage.
const LAYOUT_KEY = document.body.dataset.layout || "homenms-layout";
let layout = { order: [], min: {}, wide: {}, hidden: {} };
try { layout = { ...layout, ...JSON.parse(localStorage.getItem(LAYOUT_KEY)) }; } catch { /* start fresh */ }
const tiles = new Map();  // id -> { id, rank, node, title, body, ... }
const ROW_GAP = 16, COLUMN = 310;
const saveLayout = () => localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
const tileName = tile => tile.title.querySelector(".name")?.textContent || tile.id;
// Logs have a section of their own, under a rule below the rest: each section is arranged on its own.
const LOGS = "log/";
const gridFor = id => (id.startsWith(LOGS) && $("log-tiles")) || $("tiles");
function showSections() {
  const section = $("log-section");
  if (section) section.hidden = ![...tiles.values()].some(t => t.id.startsWith(LOGS) && !layout.hidden[t.id]);
}
const heights = new ResizeObserver(entries => {
  for (const { target } of entries) if (target.offsetHeight) target.style.gridRowEnd = `span ${Math.ceil(target.offsetHeight) + ROW_GAP}`;
});

// most is how many columns wide the tile may be made; like lists older tile ids whose place it takes over.
// rank decides where a tile the user hasn't placed yet goes: devices, then talkers, then logs.
function getTile(id, rank, { width = 1, most = 2, like = [], open } = {}) {
  let tile = tiles.get(id);
  if (tile) return tile;
  tile = { id, rank, width, most, like, title: el("div", { className: "top" }), body: el("div", { className: "content" }), poll: undefined };
  const button = (className, act) => el("button", { className, onclick: event => { event.stopPropagation(); act(); } });
  tile.buttons = {
    handle: el("button", { className: "handle", title: "Drag to move, or use the arrow keys", "aria-label": "Move tile", onclick: e => e.stopPropagation() }, "⠿"),
    narrower: button("", () => resizeTile(tile, -1)),
    wider: button("", () => resizeTile(tile, 1)),
    min: button("", () => { layout.min[id] = !layout.min[id]; applyTile(tile); }),
    hide: button("", () => { layout.hidden[id] = true; applyTile(tile); }),
  };
  Object.assign(tile.buttons.hide, { textContent: "✕", title: "Hide" });
  tile.buttons.hide.setAttribute("aria-label", "Hide tile");
  tile.node = el("article", { className: `card tile ${open ? "opens" : ""}` },
    el("div", { className: "tools" }, ...Object.values(tile.buttons)), tile.title, tile.body);
  tile.node.dataset.tile = id;
  if (open) tile.node.addEventListener("click", open);
  wireDrag(tile);
  tiles.set(id, tile);
  heights.observe(tile.node);
  applyTile(tile, false);
  arrange();
  return tile;
}
const columns = () => Math.max(1, Math.floor(($("tiles").clientWidth + ROW_GAP) / (COLUMN + ROW_GAP)));
const widest = tile => Math.min(tile.most, columns());
function tileWidth(tile) {
  const saved = layout.wide[tile.id] ?? tile.width;  // true and false are from before there were more than two widths
  return Math.min(widest(tile), saved === true ? 2 : saved || 1);
}
function resizeTile(tile, step) {
  layout.wide[tile.id] = tileWidth(tile) + step;
  applyTile(tile);
}
let lastColumns = 0;
new ResizeObserver(() => {  // a narrower window has room for fewer columns
  if (columns() === lastColumns) return;
  lastColumns = columns();
  for (const tile of tiles.values()) applyTile(tile, false);
}).observe($("tiles"));
function applyTile(tile, save = true) {
  const { id, node, buttons } = tile, small = !!layout.min[id], width = tileWidth(tile);
  node.classList.toggle("min", small);
  node.style.gridColumnEnd = `span ${width}`;
  node.hidden = !!layout.hidden[id];
  const label = (button, icon, text) => { button.textContent = icon; button.title = text; button.setAttribute("aria-label", text); };
  label(buttons.min, small ? "▢" : "–", small ? "Restore" : "Minimise");
  label(buttons.narrower, "⇥⇤", "Narrower");
  label(buttons.wider, "⇤⇥", "Wider");
  buttons.narrower.hidden = width <= 1;
  buttons.wider.hidden = width >= widest(tile);
  if (save) saveLayout();
  updateMenu();
  showSections();
}
function removeTiles(prefix, keep) {
  for (const [id, tile] of tiles) if (id.startsWith(prefix) && !keep.includes(id)) {
    heights.unobserve(tile.node);
    tile.node.remove();
    tiles.delete(id);
    updateMenu();
  }
  showSections();
}
function arrange() {
  const place = tile => {
    const i = [tile.id, ...tile.like].map(id => layout.order.indexOf(id)).find(found => found >= 0);
    return i ?? 1e6 + tile.rank;
  };
  const wanted = [...tiles.values()].sort((a, b) => place(a) - place(b));
  // Only touch nodes that are out of place, so focus and scroll positions survive.
  for (const grid of new Set(wanted.map(t => gridFor(t.id)))) {
    wanted.filter(t => gridFor(t.id) === grid).forEach(({ node }, i) => {
      if (grid.children[i] !== node) grid.insertBefore(node, grid.children[i] ?? null);
    });
  }
  showSections();
}
function moveTile(tile, target, after) {
  const order = [...$("tiles").children, ...($("log-tiles")?.children ?? [])].map(n => n.dataset.tile).filter(id => id !== tile.id);
  order.splice(order.indexOf(target) + (after ? 1 : 0), 0, tile.id);
  layout.order = order;
  saveLayout();
  arrange();
}
function wireDrag(tile) {
  const handle = tile.buttons.handle;
  handle.addEventListener("keydown", event => {
    const step = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const shown = [...tile.node.parentNode.children].filter(n => !n.hidden), next = shown[shown.indexOf(tile.node) + step];
    if (next) { moveTile(tile, next.dataset.tile, step > 0); handle.focus(); tile.node.scrollIntoView({ block: "nearest" }); }
  });
  handle.addEventListener("pointerdown", event => {
    if (event.button) return;
    event.preventDefault();
    handle.focus();
    let target = null, after = false;
    const clear = () => target?.classList.remove("before", "after");
    const move = e => {
      tile.node.classList.add("dragging");
      if (e.clientY < 60) scrollBy(0, -15); else if (e.clientY > innerHeight - 60) scrollBy(0, 15);
      clear();
      target = document.elementFromPoint(e.clientX, e.clientY)?.closest(".tile") ?? null;
      if (target === tile.node || target?.parentNode !== tile.node.parentNode) target = null;  // within its own section
      if (!target) return;
      const box = target.getBoundingClientRect();
      after = e.clientX > box.left + box.width / 2;
      target.classList.add(after ? "after" : "before");
    };
    const finish = e => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", finish);
      handle.removeEventListener("pointercancel", finish);
      tile.node.classList.remove("dragging");
      clear();
      if (target && e.type === "pointerup") moveTile(tile, target.dataset.tile, after);
    };
    handle.setPointerCapture(event.pointerId);
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", finish);
    handle.addEventListener("pointercancel", finish);
  });
}
function updateMenu() {
  const hidden = [...tiles.values()].filter(t => layout.hidden[t.id]);
  $("hidden").hidden = !hidden.length;
  $("hidden").replaceChildren(el("option", { value: "" }, `Hidden (${hidden.length})`),
    ...hidden.map(t => el("option", { value: t.id }, `Show ${tileName(t)}`)));
}
$("hidden").addEventListener("focus", updateMenu);  // names may have arrived since
$("hidden").addEventListener("change", event => {
  const tile = tiles.get(event.target.value);
  if (tile) { delete layout.hidden[tile.id]; applyTile(tile); tile.node.scrollIntoView({ block: "nearest" }); }
});
$("reset").addEventListener("click", () => {
  if (!confirm("Reset the layout? Every tile goes back to its original place and size, and hidden tiles come back. This can't be undone.")) return;
  layout = { order: [], min: {}, wide: {}, hidden: {} };
  saveLayout();
  for (const tile of tiles.values()) applyTile(tile, false);
  arrange();
});
