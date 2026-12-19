"use strict";
// The log reader: search, level filter, scroll-back and follow. Expects #viewer markup on the page.
const SEVERITY = ["EMERG", "ALERT", "CRIT", "ERROR", "WARN", "NOTICE", "INFO", "DEBUG"];
const LEVEL_NAMES = ["emergency", "alert", "critical", "error", "warning", "notice", "info", "debug"];
// Levels hidden in each log, remembered by this browser. They apply to its window on the dashboard too.
const LEVELS_KEY = "homenms-log-levels";
let hiddenLevels = {};
try { hiddenLevels = JSON.parse(localStorage.getItem(LEVELS_KEY)) || {}; } catch { /* show everything */ }
const hiddenIn = id => hiddenLevels[id] || [];
// For the API: undefined shows every level.
function shownLevels(id) {
  const hidden = hiddenIn(id);
  return hidden.length ? SEVERITY.map((_, l) => l).filter(l => !hidden.includes(l)).join(",") || "none" : undefined;
}
function toggleLevel(id, level) {
  const hidden = hiddenIn(id);
  hiddenLevels[id] = hidden.includes(level) ? hidden.filter(l => l !== level) : [...hidden, level].sort();
  if (!hiddenLevels[id].length) delete hiddenLevels[id];
  try { localStorage.setItem(LEVELS_KEY, JSON.stringify(hiddenLevels)); } catch { /* kept for this visit only */ }
}
const levelChip = level => el("span", { className: `sev s${level}` }, SEVERITY[level]);
const logFields = message => Object.fromEntries([...message.matchAll(/(\w+)=("(?:[^"\\]|\\.)*"|\S*)/g)]
  .map(([, key, value]) => [key, value.replace(/^"|"$/g, "")]));
// A readable version of a FortiGate line, or null for anything else.
function summarise(message) {
  if (!message.startsWith("date=")) return null;
  const f = logFields(message);
  if (f.type === "traffic") {
    const bytes = Number(f.sentbyte) || Number(f.rcvdbyte) ? `  ↑ ${format(+f.sentbyte || 0, "B")} ↓ ${format(+f.rcvdbyte || 0, "B")}` : "";
    return `${(f.action || "").padEnd(10)} ${f.srcname || f.srcip} → ${f.hostname || f.dstname || f.dstip}${f.dstport ? `:${f.dstport}` : ""}`
      + `  ${f.app || f.service || ""}${bytes}${f.policyname ? `  (${f.policyname})` : ""}`;
  }
  if (!f.logdesc) return null;
  const extra = [f.user, f.remip || f.ip, f.reason].filter(x => x && x !== "N/A");
  return `${f.logdesc}: ${f.msg || f.action || ""}${extra.length ? ` (${extra.join(", ")})` : ""}`;
}
// FortiGate lines open with a header that would fill a whole tile.
const FORTI_HEADER = /^date=\S+ (?:(?:time|devname|devid|eventtime|tz|logid)=(?:"[^"]*"|\S*)\s*)+/;
function logLine(row, words = [], full) {
  const severity = row.severity;
  const summary = summarise(row.message);
  const shown = summary ?? (full ? row.message : row.message.replace(FORTI_HEADER, "") || row.message);
  const message = el("span", { className: "msg" });
  let raw = () => [row.message];
  if (words.length) {
    const pattern = new RegExp(`(${words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "gi");
    const mark = text => text.split(pattern).map((part, i) => i % 2 ? el("mark", {}, part) : part);
    message.append(...mark(shown));
    raw = () => mark(row.message);
  } else message.textContent = shown;
  const when = new Date(row.ts * 1000);
  const line = el("div", { className: "ln" },
    el("time", {}, full ? when.toLocaleString([], { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
      : when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })),
    severity != null ? levelChip(severity) : null, message);
  if (full && summary) {  // click to see the line as it was sent
    line.classList.add("more");
    line.addEventListener("click", () => {
      if (getSelection().toString()) return;
      const open = line.querySelector(".raw");
      if (open) open.remove(); else line.append(el("div", { className: "raw" }, ...raw()));
    });
  }
  return line;
}
const sourceState = s => s.error ? `⚠ ${s.error}` : s.type === "fritzbox" ? "● Read every minute"
  : s.type === "local" && s.connected ? "● Following" : s.connected ? (s.type === "syslog" ? "● Listening" : "● Connected") : "○ Connecting…";
const PAGE = 200, MAX_LINES = 3000;
const view = { source: null, first: null, last: 0, older: false, follow: true, unseen: 0, busy: false, abort: new AbortController() };
const lines = $("lines");
const words = () => $("search").value.trim().split(/\s+/).filter(Boolean);
const filters = () => ({ source: view.source.id, q: $("search").value.trim(), levels: shownLevels(view.source.id) });
function renderLevels() {
  const id = view.source.id, hidden = hiddenIn(id);
  $("levels").replaceChildren(...SEVERITY.map((name, level) => {
    const on = !hidden.includes(level);
    return el("button", { className: `sev s${level}`, "aria-pressed": String(on),
      title: `${on ? "Hide" : "Show"} ${LEVEL_NAMES[level]} lines`, onclick: () => { toggleLevel(id, level); renderLevels(); loadViewer(); } }, name);
  }));
}
function openViewer(source, search = "") {
  view.source = source;
  $("viewer-title").textContent = `${source.device} · ${source.label}`;
  $("viewer-state").textContent = sourceState(source);
  $("search").value = search;
  $("levels").hidden = source.type === "ssh";  // lines tailed over ssh carry no level
  renderLevels();
  if ($("viewer").showModal) $("viewer").showModal();
  lines.focus({ preventScroll: true });
  loadViewer();
}
function setFollow(on) {
  view.follow = on;
  if (on) { view.unseen = 0; lines.scrollTop = lines.scrollHeight; }
  $("latest").hidden = on;
  $("latest").textContent = view.unseen ? `${view.unseen.toLocaleString()} new · Jump to latest ↓` : "Jump to latest ↓";
}
async function loadViewer() {
  view.abort.abort();
  const { signal } = view.abort = new AbortController();
  view.busy = true;
  lines.style.opacity = .5;
  try {
    const rows = await api("/api/logs", { ...filters(), limit: PAGE }, signal);
    lines.replaceChildren(...(rows.length ? rows.map(r => logLine(r, words(), true))
      : [el("div", { className: "empty" }, words().length || hiddenIn(view.source.id).length ? "No matching lines" : "No log lines yet")]));
    Object.assign(view, { first: rows[0]?.id ?? null, last: rows.at(-1)?.id ?? 0, older: rows.length === PAGE });
    setFollow(true);
  } catch (error) {
    if (!signal.aborted) lines.replaceChildren(el("div", { className: "empty" }, `Couldn't load the log (${error.message})`));
  } finally {
    if (!signal.aborted) { view.busy = false; lines.style.opacity = 1; }
  }
}
async function extend(older) {
  if (view.busy || (older && !view.older)) return;
  view.busy = true;
  const { signal } = view.abort;
  try {
    const rows = await api("/api/logs", { ...filters(), limit: older ? PAGE : 1000, [older ? "before" : "after"]: older ? view.first : view.last }, signal);
    if (older) view.older = rows.length === PAGE;
    if (!rows.length) return;
    if (view.first == null) lines.replaceChildren();
    const nodes = rows.map(r => logLine(r, words(), true));
    if (older) {
      const fromBottom = lines.scrollHeight - lines.scrollTop;
      lines.prepend(...nodes);
      lines.scrollTop = lines.scrollHeight - fromBottom;  // keep the reader's place
      view.first = rows[0].id;
    } else {
      lines.append(...nodes);
      view.first ??= rows[0].id;
      view.last = rows.at(-1).id;
      if (!view.follow) view.unseen += rows.length;
      setFollow(view.follow);
      if (view.follow && lines.childElementCount > MAX_LINES) loadViewer();  // start afresh rather than grow forever
    }
  } catch { /* retried on the next tick or scroll */ } finally {
    if (!signal.aborted) view.busy = false;
  }
}
lines.addEventListener("scroll", () => {
  const atBottom = lines.scrollHeight - lines.scrollTop - lines.clientHeight < 30;
  if (atBottom !== view.follow) setFollow(atBottom);
  if (lines.scrollTop < 300) extend(true);
});
$("latest").addEventListener("click", () => setFollow(true));
let typing;
$("search").addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(loadViewer, 250); });

// Called on a timer while the viewer is showing.
async function tickViewer(sources) {
  const source = sources.find(s => s.id === view.source?.id);
  if (!source) return;
  $("viewer-state").textContent = sourceState(source);
  await extend(false);
}
