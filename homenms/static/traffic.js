"use strict";
const start = new URLSearchParams(location.search);
let hours = 24, sources = [], request = 0;
const current = () => sources.find(s => s.id === view.source?.id);
function pick(source, q = "") {
  openViewer(source, q);
  $("source").value = source.id;
  history.replaceState(null, "", `/traffic?${new URLSearchParams({ source: source.id, q })}`);
}
const PERIODS = [[1, "1 hour"], [24, "24 hours"], [168, "7 days"], [720, "30 days"]];
async function refreshTalkers(changed) {
  const mine = ++request, source = current();
  $("ranges").replaceChildren(...PERIODS.map(([h, label]) => el("button", {
    "aria-pressed": String(h === hours), onclick: () => { hours = h; refreshTalkers(true); } }, label)));
  if (!source) return;
  refreshFlows(source, changed);
  try {
    const all = await api("/api/talkers", { hours });
    if (mine !== request) return;
    const found = all.find(f => f.source === source.id);
    $("talkers").replaceChildren(...(found?.client.length ? TALKER_KINDS.map(([kind, title]) =>
      el("article", { className: "card" }, el("h3", {}, title), talkerList(found[kind], key => pick(source, key))))
      : [el("div", { className: "empty" }, `No traffic logs from ${source.device} in this period. The README has the firewall settings.`)]));
  } catch { /* shown by the loop below */ }
}
async function refreshSources() {
  try {
    sources = (await api("/api/logs/sources")).filter(s => s.traffic);
    $("summary").className = "";
    $("summary").textContent = sources.length ? "" : "No traffic log is set up. Add one to the firewall on the Admin page.";
    $("content").hidden = !sources.length;
    if (!sources.length) return;
    if ($("source").options.length !== sources.length) $("source").replaceChildren(...sources.map(s => el("option", { value: s.id }, s.device)));
    $("source").hidden = sources.length < 2;
    if (!current()) {
      pick(sources.find(s => s.id === start.get("source")) ?? sources[0], start.get("q") ?? "");
      refreshTalkers(true);
    } else await tickViewer(sources);
  } catch (error) {
    $("summary").className = "error";
    $("summary").textContent = `⚠ Not updating: can't reach the server (${error.message})`;
  }
}
$("source").addEventListener("change", event => { pick(sources.find(s => s.id === event.target.value)); refreshTalkers(true); });
wireDialogs();
every(2000, refreshSources);
every(15000, () => refreshTalkers());
