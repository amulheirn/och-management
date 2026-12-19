"use strict";
let config = { devices: [], credentials: [] }, editing = null;
const states = new Map();  // device name -> what it last reported, for choosing graphs
const say = (id, text, kind = "") => { $(id).textContent = text; $(id).className = `message ${kind}`; };
async function call(method, path, body) {
  try { return await send(method, path, body); } catch (error) {
    if (error.status === 401) location.href = "/login";
    throw error;
  }
}
const option = (value, label = value) => el("option", { value }, label);

// --- lists ---
function render(data) {
  config = data;
  $("site").textContent = $("site-form").elements.name.value = data.site.name;
  document.title = `Admin – ${data.site.name}`;
  $("remove-logo").hidden = !data.site.logo;
  for (const field of ["latitude", "longitude"]) $("location-form").elements[field].value = data.site[field] ?? "";
  $("location-form").elements.weather.checked = data.site.weather;
  showSlideshow(data.slideshow);
  showSystem(data.system);
  showCloudflare(data.cloudflare);
  const checks = d => [d.ping && "ping", d.snmp && `SNMP (${d.snmp.credential})`, d.airport != null && "AirPort", d.sigenergy && "Sigenergy", d.netgear && "Netgear", d.fritzbox && "FRITZ!Box", d.webos && "LG TV", d.cloud && "Cloud link", d.wifi && "Wi-Fi presence",
    d.logs.length && `${d.logs.length} log${d.logs.length > 1 ? "s" : ""}`].filter(Boolean).join(", ");
  // Shown in name order (the config file keeps its own order, which the dashboard starts from).
  const order = (a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
  const byName = list => [...list].sort((a, b) => order(a.name, b.name));
  const page = d => d.link ? el("a", { href: d.link, target: "_blank", rel: "noopener noreferrer", title: d.link }, d.link.replace(/^https?:\/\//, "").replace(/\/$/, ""))
    : el("span", { className: "muted" }, "None");
  const table = (heads, rows) => el("table", {}, el("tr", {}, ...heads.map(h => el("th", {}, h))), ...rows.map(cells => el("tr", {}, ...cells.map(c => el("td", {}, c)))));
  const buttons = (name, edit, path) => el("div", { className: "buttons" },
    el("button", { className: "action", "aria-label": `Edit ${name}`, onclick: edit }, "Edit"),
    el("button", { className: "action danger", "aria-label": `Delete ${name}`, onclick: async () => {
      if (!confirm(`Delete ${name}?`)) return;
      try { render(await call("DELETE", `${path}?${new URLSearchParams({ name })}`)); say("message", `Deleted ${name}.`, "ok"); } catch (error) { say("message", error.message); }
    } }, "Delete"));
  $("devices").replaceChildren(config.devices.length ? table(["Name", "Type", "Address", "Web page", "Checks", ""], byName(config.devices).map(d =>
    [d.name, TYPES[d.type], d.host, page(d), checks(d), buttons(d.name, () => editDevice(d), "/api/admin/devices")])) : el("p", { className: "muted" }, "None yet."));
  $("websites").replaceChildren(data.websites.length ? table(["Name", "Address", "Checks", ""], byName(data.websites).map(w =>
    [w.name, w.url, [w.expect && `must answer ${w.expect}`, `every ${w.poll_interval || 60}s`].filter(Boolean).join(", "),
      buttons(w.name, () => editWebsite(w), "/api/admin/websites")])) : el("p", { className: "muted" }, "None yet."));
  const since = t => t ? `, read at ${new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : "";
  $("calendars").replaceChildren(data.calendars.length ? table(["Name", "From", "State", ""], byName(data.calendars).map(c =>
    [c.name, c.kind || "–", c.error ? `✕ ${c.error}` : c.events != null ? `✓ ${c.events.toLocaleString()} event${c.events === 1 ? "" : "s"}${since(c.fetched)}` : "Not read yet",
      buttons(c.name, () => editCalendar(c), "/api/admin/calendars")])) : el("p", { className: "muted" }, "None yet."));
  $("credentials").replaceChildren(config.credentials.length ? table(["Name", "Type", "User", "Used by", ""], byName(config.credentials).map(c =>
    [c.name, c.version === "web" ? "Web password" : `SNMP v${c.version}`, c.username || "–", [...c.used_by].sort(order).join(", ") || "–", buttons(c.name, () => editCredential(c), "/api/admin/credentials")])) : el("p", { className: "muted" }, "None yet."));
}

// --- credentials ---
const cred = $("credential-form");
function credentialFields() {
  const v3 = cred.version.value === "3";
  $("v3").hidden = !v3;
  $("web").hidden = cred.version.value !== "web";
  $("v2").hidden = v3 || !$("web").hidden;
  cred.auth_key.closest("label").hidden = cred.auth_protocol.value === "none";
  cred.priv_key.closest("label").hidden = cred.priv_protocol.value === "none";
}
function editCredential(c) {
  editing = c ?? null;
  cred.reset();
  say("credential-message", "");
  $("credential-title").textContent = c ? `Edit ${c.name}` : "Add credential";
  cred.elements.name.value = c?.name ?? "";
  cred.elements.name.disabled = !!c;
  if (c) for (const field of ["version", "username", "auth_protocol", "priv_protocol"]) cred[field].value = c[field];
  cred.web_username.value = c?.version === "web" ? c.username : "";
  for (const field of ["community", "auth_key", "priv_key", "password"]) cred[field].placeholder = c ? "Unchanged" : "";
  credentialFields();
  $("credential-dialog").showModal();
}
cred.addEventListener("change", credentialFields);
cred.addEventListener("submit", event => {
  event.preventDefault();
  const data = Object.fromEntries(["version", "username", "auth_protocol", "auth_key", "priv_protocol", "priv_key", "community", "password"].map(f => [f, cred[f].value]));
  if (data.version === "web") data.username = cred.web_username.value.trim();
  save(cred, "credential", "/api/admin/credentials", { ...data, name: cred.elements.name.value });
});

// --- devices ---
const dev = $("device-form");
function logRow(log = { type: "syslog" }) {
  if (log.command) return Object.assign(el("div", { className: "logrow" }, el("span", {}, `${log.label || "ssh"}: custom command, edit it in config.yaml`)), { read: () => ({ index: log.index, type: "ssh" }) });
  const input = (value, props = {}) => el("input", { value: value ?? "", ...props });
  const field = (label, node) => el("label", {}, label, node);
  const type = el("select", {}, option("syslog", "Syslog (sent here)"), option("ssh", "SSH (tail a server)"));
  type.value = log.type;
  const label = input(log.label), port = input(log.port, { type: "number", min: 1, max: 65535, placeholder: config.syslog_port });
  const page = el("select", {}, option("", "Front page"), option("traffic", "Traffic page"));
  page.value = log.page ?? "";
  const what = input(log.file ?? (typeof log.journal === "string" ? log.journal : ""), { placeholder: "blank = whole journal" });
  const user = input(log.user, { placeholder: "from ssh config" });
  const syslog = [field("UDP port", port), field("Show on", page)], ssh = [field("File path or journal unit", what), field("SSH user", user)];
  const row = el("div", { className: "logrow" }, field("Type", type), field("Label", label), ...syslog, ...ssh,
    el("button", { type: "button", className: "action danger", "aria-label": "Remove log", onclick: () => row.remove() }, "Remove"));
  const show = () => { for (const n of syslog) n.hidden = type.value !== "syslog"; for (const n of ssh) n.hidden = type.value !== "ssh"; };
  type.addEventListener("change", show);
  show();
  row.read = () => type.value === "syslog"
    ? { index: log.index, type: "syslog", label: label.value, port: port.value ? Number(port.value) : null, page: page.value }
    : { index: log.index, type: "ssh", label: label.value, user: user.value,
        file: what.value.startsWith("/") ? what.value : null, journal: what.value.startsWith("/") ? null : what.value || true };
  return row;
}
// Checks that only make sense for one type of device. One that is already on stays visible, so it can be turned off.
const ONLY_FOR = { airport: "accesspoint", netgear: "switch", sigenergy: "battery", wifi: "car", fritzbox: "router" };
let shownState = null;  // the reported state the graph choices come from
const choices = () => shownState ? deviceGraphs(shownState) : [];
function cardRow([style, id] = []) {
  const what = el("select", {}), as = el("select", {});
  const all = choices();
  if (id && !all.some(g => g.id === id)) all.push({ id, label: `${id} (not reported now)`, unit: "%" });
  what.append(...all.map(g => option(g.id, g.label)));
  if (id) what.value = id;
  const styles = preferred => {
    const percent = all.find(g => g.id === what.value)?.unit === "%", usual = /^(storage|supply|battery)\./.test(what.value) ? "bar" : "graph";
    as.replaceChildren(option("graph", "Graph"), ...(percent ? [option("bar", "Bar")] : []), option("number", "Number"));
    as.value = preferred ?? (percent ? usual : "graph");
  };
  styles(style);
  what.addEventListener("change", () => styles());
  const row = el("div", { className: "logrow" }, el("label", {}, "Show", what), el("label", {}, "As", as),
    el("button", { type: "button", className: "action", title: "Move up", "aria-label": "Move up", onclick: () => row.previousElementSibling?.before(row) }, "↑"),
    el("button", { type: "button", className: "action danger", "aria-label": "Remove from card", onclick: () => { row.remove(); cardHint(); } }, "Remove"));
  row.read = () => ({ [as.value]: what.value });
  return row;
}
function cardHint() {
  const some = choices().length > 0;
  $("add-card").disabled = !some;
  $("card-hint").textContent = !some ? "To choose graphs, press Test now so the device can report what it has."
    : $("card-rows").childElementCount ? "The card shows these, in this order." : "Nothing chosen, so the card shows the usual things for this type of device.";
}
$("add-card").addEventListener("click", () => {
  const used = new Set([...$("card-rows").children].map(row => Object.values(row.read())[0]));
  $("card-rows").append(cardRow([undefined, choices().find(g => !used.has(g.id))?.id]));
  cardHint();
});
function deviceFields() {
  for (const [check, type] of Object.entries(ONLY_FOR)) $(`${check}-check`).hidden = dev.type.value !== type && !dev[check].checked;
  $("snmp-fields").hidden = !dev.snmp.checked;
  $("netgear-fields").hidden = !dev.netgear.checked;
  $("fritzbox-fields").hidden = !dev.fritzbox.checked;
  $("airport-fields").hidden = !dev.airport.checked;
  $("wifi-fields").hidden = !dev.wifi.checked;
  dev.wifi_mac.required = dev.wifi.checked;
}
function editDevice(d) {
  editing = d ?? null;
  dev.reset();
  say("device-message", "");
  $("device-title").textContent = d ? `Edit ${d.name}` : "Add device";
  shownState = d ? states.get(d.name) : null;
  dev.credential.replaceChildren(...config.credentials.filter(c => c.version !== "web").map(c => option(c.name)));
  const aps = config.devices.filter(x => x.type === "accesspoint").map(x => x.name);
  dev.wifi_ap.replaceChildren(option("", "None (no special place)"), ...aps.map(name => option(name)));
  if (d?.wifi) { dev.wifi_mac.value = d.wifi.mac; dev.wifi_ap.value = d.wifi.ap; dev.wifi_there.value = d.wifi.there; dev.wifi_elsewhere.value = d.wifi.elsewhere; }
  dev.netgear_credential.replaceChildren(option("", "None"), ...config.credentials.filter(c => c.version === "web").map(c => option(c.name)));
  dev.fritzbox_credential.replaceChildren(option("", "None (no password: line speed and traffic only)"),
    ...config.credentials.filter(c => c.version === "web").map(c => option(c.name, c.username ? `${c.name} (${c.username})` : c.name)));
  if (d) {
    for (const field of ["name", "type", "host", "poll_interval", "vendor", "link"]) dev.elements[field].value = d[field] ?? "";
    dev.ping.checked = d.ping;
    dev.snmp.checked = !!d.snmp;
    dev.airport.checked = d.airport != null;
    dev.sigenergy.checked = d.sigenergy;
    dev.netgear.checked = d.netgear;
    dev.netgear_credential.value = d.netgear_credential ?? "";
    dev.fritzbox.checked = !!d.fritzbox;
    dev.fritzbox_credential.value = d.fritzbox_credential ?? "";
    dev.airport_name.value = d.airport ?? "";
    dev.wifi.checked = !!d.wifi;
    if (d.snmp) {
      dev.credential.value = d.snmp.credential;
      dev.port.value = d.snmp.port ?? "";
      dev.interfaces.value = d.snmp.interfaces.join(", ");
      dev.traffic_interface.value = d.snmp.traffic_interface ?? "";
    }
  }
  $("log-rows").replaceChildren(...(d?.logs ?? []).map(logRow));
  $("card-rows").replaceChildren(...(d?.card ?? []).map(item => cardRow(Object.entries(item)[0])));
  cardHint();
  deviceFields();
  $("device-dialog").showModal();
}
const readDevice = () => ({
  original: editing?.name, vendor: dev.vendor.value, link: dev.link.value.trim(), sigenergy: dev.sigenergy.checked, netgear: dev.netgear.checked, netgear_credential: dev.netgear_credential.value,
  fritzbox: dev.fritzbox.checked, fritzbox_credential: dev.fritzbox_credential.value,
  card: [...$("card-rows").children].map(row => row.read()),
  name: dev.elements.name.value, type: dev.type.value, host: dev.host.value,
  poll_interval: dev.poll_interval.value ? Number(dev.poll_interval.value) : null, ping: dev.ping.checked,
  airport: dev.airport.checked ? dev.airport_name.value || dev.elements.name.value : null,
  snmp: dev.snmp.checked ? { credential: dev.credential.value, port: dev.port.value ? Number(dev.port.value) : null,
    interfaces: dev.interfaces.value.split(",").map(s => s.trim()).filter(Boolean), traffic_interface: dev.traffic_interface.value } : null,
  logs: [...$("log-rows").children].map(row => row.read()),
  wifi: dev.wifi.checked ? { mac: dev.wifi_mac.value.trim(), ap: dev.wifi_ap.value, there: dev.wifi_there.value.trim(), elsewhere: dev.wifi_elsewhere.value.trim() } : null,
});
dev.addEventListener("change", deviceFields);
$("add-log").addEventListener("click", () => $("log-rows").append(logRow()));
dev.addEventListener("submit", event => { event.preventDefault(); save(dev, "device", "/api/admin/devices", readDevice()); });
$("test").addEventListener("click", async () => {
  $("test").disabled = true;
  say("device-message", "Testing…", "warn");
  try {
    const state = await call("POST", `/api/admin/devices/test?create=${!editing}`, readDevice());
    if (state.metrics.length) { shownState = state; cardHint(); }
    const kind = { up: "ok", warning: "warn", down: "" }[state.status];
    say("device-message", [...state.checks.map(c => `${c.ok ? "✓" : "✕"} ${c.name}${c.ok ? "" : `: ${c.error}`}`),
      ...state.alerts.filter(a => !a.includes("check failed")), state.facts.Description, state.interfaces.length && `Interfaces: ${state.interfaces.map(i => i.name).join(", ")}`].filter(Boolean).join("\n"), kind);
  } catch (error) { say("device-message", error.message); } finally { $("test").disabled = false; }
});

// --- calendars ---
const cal = $("calendar-form");
function editCalendar(c) {
  editing = c ?? null;
  cal.reset();
  say("calendar-message", "");
  $("calendar-title").textContent = c ? `Edit ${c.name}` : "Add calendar";
  cal.elements.name.value = c?.name ?? "";
  cal.elements.url.required = !c;
  cal.elements.url.placeholder = c ? "Unchanged" : "webcal://… or https://…";
  $("calendar-dialog").showModal();
}
const readCalendar = () => ({ original: editing?.name, name: cal.elements.name.value.trim(), url: cal.elements.url.value.trim() });
// What the link answered, line by line.
function calendarReport(r) {
  const who = /icloud\.com$/.test(r.host || "") ? "Apple" : /google\.com$/.test(r.host || "") ? "Google" : r.host || "The server";
  const a = r.answer, lines = [];
  const at = e => e.all_day ? "all day" : new Date(e.start * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (a) {
    const size = a.bytes == null ? "" : a.bytes < 2048 ? `, ${a.bytes} bytes` : `, ${Math.round(a.bytes / 1024).toLocaleString()} KB`;
    lines.push(`${a.status < 400 ? "✓" : "✕"} ${who} answered HTTP ${a.status} ${a.reason || ""}${a.type ? `, ${a.type}` : ""}${size}`
      + `${a.ms != null ? ` in ${a.ms} ms` : ""}${a.moved_to ? ` (passed on to ${a.moved_to})` : ""}`);
  }
  if (r.error) lines.push(`✕ ${r.error[0].toUpperCase()}${r.error.slice(1)}${/[?.!)]$/.test(r.error) ? "" : "."}`);
  if (r.starts) lines.push(`It starts: ${r.starts}`);
  if (r.ok) {
    lines.push(`✓ It's a calendar with ${r.events.toLocaleString()} event${r.events === 1 ? "" : "s"}${r.repeating ? `, ${r.repeating} of them repeating` : ""}.`);
    lines.push(r.today.length ? `Today: ${r.today.map(e => `${at(e)} ${e.title}`).join(" · ")}` : "Nothing on it today.");
    if (r.next) lines.push(`Next after today: ${new Date(`${r.next.date}T12:00`).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" })}, ${at(r.next)} ${r.next.title}`);
    else if (!r.today.length) lines.push("Nothing on it in the next 60 days either: is it the right calendar?");
  }
  return lines.join("\n");
}
$("test-calendar").addEventListener("click", async () => {
  $("test-calendar").disabled = true;
  say("calendar-message", "Reading the calendar…", "warn");
  try {
    const report = await call("POST", "/api/admin/calendars/test", readCalendar());
    say("calendar-message", calendarReport(report), report.ok ? "ok" : "");
  } catch (error) { say("calendar-message", error.message); } finally { $("test-calendar").disabled = false; }
});
cal.addEventListener("submit", async event => {
  event.preventDefault();
  const data = readCalendar();
  const button = cal.querySelector("[type=submit]");
  button.disabled = true;
  say("calendar-message", "Reading the calendar…", "warn");
  try {
    render(await call(editing ? "PUT" : "POST", "/api/admin/calendars", data));
    $("calendar-dialog").close();
    const saved = config.calendars.find(c => c.name === data.name);
    say("message", saved?.error ? `Saved ${data.name}, but it can't be read: ${saved.error}.` : `Saved ${data.name}: its events are on the Home page.`, saved?.error ? "" : "ok");
  } catch (error) { say("calendar-message", error.message); } finally { button.disabled = false; }
});

// --- websites ---
const web = $("website-form");
function editWebsite(w) {
  editing = w ?? null;
  web.reset();
  say("website-message", "");
  $("website-title").textContent = w ? `Edit ${w.name}` : "Add website";
  for (const field of ["name", "url", "expect", "poll_interval"]) web.elements[field].value = w?.[field] ?? "";
  $("website-dialog").showModal();
}
const readWebsite = () => ({ original: editing?.name, name: web.elements.name.value, url: web.url.value.trim(),
  expect: web.expect.value ? Number(web.expect.value) : null, poll_interval: web.poll_interval.value ? Number(web.poll_interval.value) : null });
web.addEventListener("submit", event => { event.preventDefault(); save(web, "website", "/api/admin/websites", readWebsite()); });
$("test-website").addEventListener("click", async () => {
  $("test-website").disabled = true;
  say("website-message", "Testing…", "warn");
  try {
    const state = await call("POST", `/api/admin/websites/test?create=${!editing}`, readWebsite());
    const time = state.metrics.find(m => m.key === "http.latency");
    say("website-message", [...state.checks.map(c => c.ok ? `✓ Up${time ? `, answered in ${format(time.value, "ms")}` : ""}` : `✕ Down: ${c.error}`),
      ...["Answer", "Sends you to", "Certificate"].filter(k => state.facts[k]).map(k => `${k}: ${state.facts[k]}`),
      ...state.alerts.filter(a => !a.includes("check failed"))].join("\n"), state.status === "up" ? "ok" : state.status === "warning" ? "warn" : "");
  } catch (error) { say("website-message", error.message); } finally { $("test-website").disabled = false; }
});

async function save(form, what, path, data) {
  const button = form.querySelector("[type=submit]");
  button.disabled = true;
  try {
    render(await call(editing ? "PUT" : "POST", path, data));
    if (what === "device" && editing && editing.name !== data.name.trim()) renameTiles(editing.name, data.name.trim());
    loadStates();
    $(`${what}-dialog`).close();
    say("message", `Saved ${data.name}. The change is already live.`, "ok");
  } catch (error) { say(`${what}-message`, error.message); } finally { button.disabled = false; }
}
// This browser's dashboard layout refers to tiles by device name.
function renameTiles(old, name) {
  try {
    const layout = JSON.parse(localStorage.getItem("homenms-layout"));
    const fix = id => id.replace(/^(device|talkers|log)\/(.*)$/, (all, kind, rest) =>
      rest === old || rest.startsWith(`${old}/`) ? `${kind}/${name}${rest.slice(old.length)}` : all);
    layout.order = layout.order.map(fix);
    for (const part of ["min", "wide", "hidden"]) layout[part] = Object.fromEntries(Object.entries(layout[part]).map(([id, on]) => [fix(id), on]));
    localStorage.setItem("homenms-layout", JSON.stringify(layout));
  } catch { /* no layout saved here */ }
}
async function loadStates() {
  const found = (await api("/api/devices")).devices;
  states.clear();
  for (const d of found) if (d.metrics.length) states.set(d.name, d);
}

// --- site ---
const site = $("site-form");
site.addEventListener("submit", async event => {
  event.preventDefault();
  try { render(await call("PUT", "/api/admin/site", { name: site.elements.name.value })); say("message", "Saved the site name.", "ok"); } catch (error) { say("message", error.message); }
});
const place = $("location-form");
place.addEventListener("submit", async event => {
  event.preventDefault();
  const [latitude, longitude] = ["latitude", "longitude"].map(f => place.elements[f].value.trim() || null);
  try {
    render(await call("PUT", "/api/admin/site/location", { latitude, longitude, weather: place.elements.weather.checked }));
    say("message", latitude ? "Saved the place. Pages set to Auto turn dark at sunset there." : "Saved, with no place: Auto follows each device's own setting, and the Home page has no weather.", "ok");
    window.dispatchEvent(new Event("homenms-sun"));
  } catch (error) { say("message", error.message); }
});
// --- Cloudflare ---
const cloudflare = $("cloudflare-form");
$("cloudflare-mark").replaceChildren(vendorIcon("cloudflare"));
function showCloudflare(c) {
  if (document.activeElement?.form !== cloudflare) {  // don't overwrite what's being typed
    cloudflare.elements.domains.value = c.domains.join("\n");
    cloudflare.elements.email.value = c.email;
    cloudflare.elements.token.value = "";
  }
  cloudflare.elements.token.placeholder = c.token ? "saved: paste a new one to change it" : "paste the token";
  $("cloudflare-read").hidden = $("cloudflare-off").hidden = !c.enabled;
  $("cloudflare-status").replaceChildren(...c.status.map(s => el("li", { className: s.error ? "bad" : s.updated ? "good" : "muted" },
    s.error ? `⚠ ${s.domain}: ${s.error}` : s.updated
      ? `✓ ${s.domain}: ${Math.round(s.requests).toLocaleString()} requests and ${Math.round(s.visits).toLocaleString()} visits in the last 24 hours`
      : `${s.domain}: not read yet`)));
}
async function cloudflareSend(method, path, body, busy, done) {
  const buttons = [...cloudflare.querySelectorAll("button")];
  buttons.forEach(b => { b.disabled = true; });
  say("message", busy, "ok");
  try {
    const data = await call(method, path, body);
    render(data);
    const failed = data.cloudflare.status.filter(s => s.error).length;
    say("message", failed ? `${done} Cloudflare said no for ${failed === data.cloudflare.status.length ? "every domain" : "some domains"}: see below.` : done, failed ? undefined : "ok");
  } catch (error) { say("message", error.message); }
  finally { buttons.forEach(b => { b.disabled = false; }); }
}
cloudflare.addEventListener("submit", event => {
  event.preventDefault();
  cloudflareSend("PUT", "/api/admin/cloudflare", { domains: cloudflare.elements.domains.value, token: cloudflare.elements.token.value.trim(),
    email: cloudflare.elements.email.value.trim() }, "Saved. Reading from Cloudflare…", "Saved.");
});
$("cloudflare-read").addEventListener("click", () => cloudflareSend("POST", "/api/admin/cloudflare/read", undefined, "Reading from Cloudflare…", "Read."));
$("cloudflare-off").addEventListener("click", () => {
  if (confirm("Stop reading figures from Cloudflare? The token is removed from .env; the figures read so far are kept."))
    cloudflareSend("PUT", "/api/admin/cloudflare", { enabled: false }, "Turning off…", "Cloudflare is off.");
});

// --- this server ---
const system = $("system-form");
const LIMITS = ["cpu", "memory", "disk", "temperature", "traffic"];
function showSystem(s) {
  system.elements.enabled.checked = s.enabled;
  system.elements.name.value = s.name;
  system.elements.name.placeholder = s.called || "its own name";
  system.elements.journal.value = ["all", "off"].includes(s.journal) ? s.journal : "homenms";
  for (const key of LIMITS) system.elements[key].value = s.limits[key] ?? "";
  system.elements.alarm.checked = s.alarm;
  systemFields();
}
function systemFields() {
  for (const node of system.querySelectorAll(".fields, h3, .check:not(:first-child)")) node.hidden = !system.elements.enabled.checked;
}
system.addEventListener("change", systemFields);
system.addEventListener("submit", async event => {
  event.preventDefault();
  const data = { enabled: system.elements.enabled.checked, name: system.elements.name.value.trim(), journal: system.elements.journal.value,
    alarm: system.elements.alarm.checked, limits: Object.fromEntries(LIMITS.map(key => [key, system.elements[key].value === "" ? null : Number(system.elements[key].value)])) };
  try {
    render(await call("PUT", "/api/admin/system", data));
    say("message", data.enabled ? "Saved. The Server page uses the new limits from its next reading." : "Saved: this computer isn't watched now.", "ok");
  } catch (error) { say("message", error.message); }
});
// --- home page photos ---
const photos = $("slideshow-form");
function showSlideshow(show) {
  photos.elements.folder.value = show.folder;
  const every = photos.elements.every;
  if (![...every.options].some(o => o.value === String(show.every)))
    every.append(el("option", { value: show.every }, `Every ${show.every} seconds`));
  every.value = String(show.every);
  const looked = show.looked ? ` Last looked at ${new Date(show.looked * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.` : "";
  $("slideshow-state").textContent = !show.folder ? "No folder chosen: the Home page says where to set one."
    : show.error ? `Can't show photos: ${show.error}.${looked}` : `${show.found.toLocaleString()} photos found in ${show.path}.${looked}`;
  $("slideshow-state").className = show.folder && show.error ? "message" : "muted";
}
photos.addEventListener("submit", async event => {
  event.preventDefault();
  const folder = photos.elements.folder.value.trim();
  say("message", folder ? "Looking through the folder…" : "", "warn");
  try {
    render(await call("PUT", "/api/admin/slideshow", { folder, every: Number(photos.elements.every.value) }));
    say("message", folder ? "Saved the photo folder." : "The Home page now shows no photos.", "ok");
  } catch (error) { say("message", error.message); }
});

place.elements.weather.addEventListener("change", () => place.requestSubmit());

async function setLogo(method, file) {
  try {
    const response = await fetch("/api/admin/logo", { method, headers: { "X-HomeNMS": "1" }, body: file });
    const data = await response.json().catch(() => ({}));
    if (response.status === 401) location.href = "/login";
    if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
    render(data);
    document.querySelector("h1 .logo")?.remove();
    if (data.site.logo) document.querySelector("h1").prepend(el("img", { className: "logo", src: `/logo?${Date.now()}`, alt: "" }));
    say("message", file ? "Saved the logo." : "Removed the logo.", "ok");
  } catch (error) { say("message", error.message); }
  site.logo.value = "";
}
site.logo.addEventListener("change", () => { if (site.logo.files[0]) setLogo("PUT", site.logo.files[0]); });
$("remove-logo").addEventListener("click", () => { if (confirm("Remove the logo?")) setLogo("DELETE"); });
$("add-device").addEventListener("click", () => editDevice());
$("add-credential").addEventListener("click", () => editCredential());
$("add-website").addEventListener("click", () => editWebsite());
$("add-calendar").addEventListener("click", () => editCalendar());
$("logout").addEventListener("click", async () => { await send("DELETE", "/api/session"); location.href = "/login"; });
wireDialogs();
call("GET", "/api/admin/config").then(async data => {
  render(data);
  $("content").hidden = false;
  await loadStates().catch(() => {});  // only needed for choosing graphs
  const wanted = config.devices.find(d => d.name === new URLSearchParams(location.search).get("edit"));
  history.replaceState(null, "", "/admin");
  if (wanted) editDevice(wanted);
}, error => say("message", error.message));
