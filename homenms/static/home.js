"use strict";
// The family page: the time, today's calendar, the weather, and a photo from the NAS that changes on the hour.

// --- clock ---
const timeFormat = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" });
const dateFormat = new Intl.DateTimeFormat("en-GB", { weekday: "long", day: "numeric", month: "long" });
function greeting(hour) {
  if (hour < 5) return "Good night";
  if (hour < 12) return "Good morning";
  if (hour < 18) return "Good afternoon";
  return hour < 22 ? "Good evening" : "Good night";
}
function tick() {
  const now = new Date();
  $("time").textContent = timeFormat.format(now);
  $("date").textContent = dateFormat.format(now);
  $("greeting").textContent = greeting(now.getHours());
  setTimeout(tick, 1000 - now.getMilliseconds() + 5);
}
tick();

// --- weather ---
const dayName = new Intl.DateTimeFormat("en-GB", { weekday: "short" });
const degrees = t => t == null ? "–" : `${t}°`;

// A line of advice for the day, if there's anything worth saying.
function advice(w) {
  const today = w.today || {}, code = today.code ?? w.now.code;
  if ([71, 73, 75, 77, 85, 86].includes(code)) return "Snow today! Hats and gloves ⛄";
  if (code >= 95) return "Thunder about: stay cosy indoors ⚡";
  if ((today.rain ?? 0) >= 60) return "Take an umbrella today ☂️";
  if ((today.low ?? 99) <= 1) return "Frosty: wrap up warm 🧣";
  if ((w.now.wind ?? 0) >= 30) return "Very windy: hold on to your hat 💨";
  if ((today.high ?? 0) >= 24) return "Warm one: sun cream and water 🧴";
  if ((today.rain ?? 100) < 20 && code <= 2) return "A dry day: good for getting out 🌳";
  return null;
}

function showWeather(w) {
  const box = $("weather");
  if (!w.enabled) return box.replaceChildren(el("p", { className: "muted" }, "The weather is switched off in Admin."));
  if (!w.located) return box.replaceChildren(el("p", { className: "muted" }, "To see the weather here, set your place on the ",
    el("a", { href: "/admin" }, "Admin page"), "."));
  if (w.error) return box.replaceChildren(el("p", { className: "muted" }, w.error));
  const today = w.today || {}, tip = advice(w);
  const now = el("div", { className: "now" },
    el("span", { className: "big-icon", role: "img", "aria-label": w.now.text }, w.now.icon),
    el("div", {},
      el("p", { className: "temp" }, degrees(w.now.temp)),
      el("p", { className: "what" }, w.now.text, w.now.feels != null && w.now.feels !== w.now.temp ? ` · feels like ${degrees(w.now.feels)}` : "")));
  const facts = [
    today.high != null && `High ${degrees(today.high)} · Low ${degrees(today.low)}`,
    today.rain != null && `Rain ${today.rain}%`,
    w.now.wind != null && `Wind ${w.now.wind} mph`,
  ].filter(Boolean).join(" · ");
  const hours = el("ol", { className: "hours", "aria-label": "Next few hours" }, ...w.hours.slice(0, 6).map(h =>
    el("li", {}, el("span", { className: "when" }, h.time),
      el("span", { className: "icon", role: "img", "aria-label": h.text }, h.icon),
      el("span", { className: "t" }, degrees(h.temp)),
      el("span", { className: "rain" }, h.rain >= 20 ? `💧${h.rain}%` : ""))));
  const days = el("ol", { className: "days", "aria-label": "Next few days" }, ...w.days.map(d =>
    el("li", {}, el("span", { className: "when" }, dayName.format(new Date(`${d.date}T12:00`))),
      el("span", { className: "icon", role: "img", "aria-label": d.text }, d.icon),
      el("span", { className: "t" }, `${degrees(d.high)} `, el("span", { className: "muted" }, degrees(d.low))),
      el("span", { className: "rain" }, d.rain >= 20 ? `💧${d.rain}%` : ""))));
  const sun = today.sunrise ? el("p", { className: "sun muted" }, `Sunrise ${today.sunrise} · Sunset ${today.sunset}`) : null;
  const updated = timeFormat.format(new Date(w.updated * 1000));
  box.replaceChildren(now, el("p", { className: "facts" }, facts), tip ? el("p", { className: "tip" }, tip) : null, hours, days, sun,
    el("p", { className: "source muted" }, w.stale ? `Last forecast at ${updated}: can't get a newer one just now` : `Forecast by Open-Meteo, ${updated}`));
}

async function loadWeather() {
  try { showWeather(await api("/api/weather")); }
  catch { /* keep what's shown; try again later */ }
}
loadWeather();
setInterval(loadWeather, 10 * 60 * 1000);

// --- the alarm: anything down, blinking at the top. Each name goes to its card. ---
const ALARM_NAMES = 3;
let alarmKey = "";
async function loadAlarm() {
  let down;
  try { down = (await api("/api/down")).down; } catch { return; }  // keep what's shown
  const key = JSON.stringify(down.map(d => d.name));
  if (key === alarmKey) return;  // unchanged: don't make a screen reader say it again
  alarmKey = key;
  $("alarm").hidden = !down.length;
  if (!down.length) return;
  const card = d => el("a", { href: d.website ? `/websites#site=${encodeURIComponent(d.name)}` : `/nerd#device=${encodeURIComponent(d.name)}`,
    title: `Show ${d.name}` }, d.name);
  const names = down.slice(0, ALARM_NAMES).map(card);
  const list = names.flatMap((a, i) => i === 0 ? [a] : [i === names.length - 1 && down.length <= ALARM_NAMES ? " and " : ", ", a]);
  const more = down.length - ALARM_NAMES;
  $("alarm").replaceChildren(el("span", { className: "bell", "aria-hidden": "true" }, "🚨"), ...list,
    ...(more > 0 ? [el("a", { href: "/nerd" }, ` +${more} more`)] : []), down.length === 1 ? " is down" : " are down");
  $("alarm").title = `${down.map(d => d.name).join(", ")} ${down.length === 1 ? "is" : "are"} down`;  // in full, if it's cut short
}
loadAlarm();
setInterval(loadAlarm, 15 * 1000);

// --- today's calendar ---
const SHOWN = 5;  // events listed at once: the rest are counted
let agenda = null;
const localDate = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const clockTime = seconds => timeFormat.format(new Date(seconds * 1000));

function showAgenda() {
  const panel = $("calendar");
  panel.hidden = !agenda?.enabled;
  if (panel.hidden) return;
  if (agenda.date !== localDate()) { loadAgenda(); return; }  // past midnight: it's a new day
  const now = Date.now() / 1000, midnight = new Date().setHours(0, 0, 0, 0) / 1000;
  const left = agenda.events.filter(e => e.end > now);
  const several = agenda.calendars.length > 1;
  $("events").replaceChildren(...left.slice(0, SHOWN).map(e => {
    const on = !e.all_day && e.start <= now;
    const when = e.all_day ? "All day" : on ? "Now" : clockTime(e.start);
    const more = [!e.all_day && (e.start < midnight || on) && `until ${clockTime(e.end)}`, e.location, several && e.calendar].filter(Boolean);
    return el("li", { className: on ? "on" : e.all_day ? "allday" : "" },
      el("span", { className: "when" }, when),
      el("span", { className: "what" },
        el("span", { className: "title" }, several ? el("span", { className: "dot", style: { background: `var(--if${e.colour})` }, "aria-hidden": "true" }) : null, e.title),
        more.length ? el("span", { className: "more" }, ` · ${more.join(" · ")}`) : null));
  }));
  const later = left.length - SHOWN;
  const notes = [
    !agenda.events.length ? "Nothing on the calendar today." : !left.length ? "That's everything for today 🎉" : later > 0 ? `and ${later} more later` : "",
    ...agenda.problems.map(p => `Can't read ${p.calendar}${agenda.stale ? " (showing what it last said)" : ""}: ${p.error}.`)];
  $("calendar-note").textContent = notes.filter(Boolean).join(" ");
}
async function loadAgenda() {
  try { agenda = await api("/api/calendar"); } catch { /* keep what's shown; try again later */ }
  showAgenda();
}
loadAgenda();
setInterval(loadAgenda, 5 * 60 * 1000);
setInterval(showAgenda, 30 * 1000);  // events drop off as they finish

// --- photos ---
const monthYear = new Intl.DateTimeFormat("en-GB", { month: "long", year: "numeric" });
let offset = 0, nextChange = Infinity, clockSkew = 0, shown = null, asking = 0;

function when(day) {
  if (!day) return null;
  const taken = new Date(`${day}T12:00`), today = new Date();
  let years = today.getFullYear() - taken.getFullYear();
  if (today.getMonth() < taken.getMonth() || (today.getMonth() === taken.getMonth() && today.getDate() < taken.getDate())) years--;
  if (years >= 1 && today.getMonth() === taken.getMonth() && today.getDate() === taken.getDate())
    return `On this day in ${taken.getFullYear()} 🎉`;
  const ago = years >= 1 ? ` · ${years === 1 ? "a year" : `${years} years`} ago` : "";
  return monthYear.format(taken) + ago;
}

function noPhoto(text) {
  $("nophoto").hidden = false;
  $("nophoto").replaceChildren(el("span", { className: "big-icon", "aria-hidden": "true" }, "🖼️"), el("p", {}, text));
  for (const id of ["photo", "backdrop", "prev", "next", "caption"]) $(id).hidden = true;
}

async function loadPhoto() {
  const ask = ++asking;
  let data;
  try { data = await api("/api/slideshow", { offset }); }
  catch { nextChange = Date.now() / 1000 + 60; return; }  // try again in a minute
  if (ask !== asking) return;  // a newer request was made meanwhile
  clockSkew = data.now - Date.now() / 1000;
  nextChange = data.next;
  if (!data.photo) {
    return noPhoto(!data.configured ? "Choose a folder of photos on the Admin page, and they'll appear here."
      : `No photos to show: ${data.error || "the folder is empty"}.`);
  }
  if (shown === data.photo.id) return;
  const image = new Image();
  image.src = `/api/slideshow/photo/${encodeURIComponent(data.photo.id)}`;
  try { await image.decode(); } catch { nextChange = Date.now() / 1000 + 60; return; }
  if (ask !== asking) return;
  shown = data.photo.id;
  $("nophoto").hidden = true;
  for (const id of ["photo", "backdrop", "prev", "next"]) $(id).hidden = false;
  const photo = $("photo");
  photo.classList.add("fading");
  setTimeout(() => {
    photo.src = $("backdrop").src = image.src;
    // A folder named "2019-06-12 Cornwall" says Cornwall: the date is said anyway, more kindly.
    const album = data.photo.taken ? data.photo.album.replace(/^\d{4}[-_. ]\d{2}(?:[-_. ]\d{2})?[\s_–-]*/, "") : data.photo.album;
    const words = [album, when(data.photo.taken)].filter(Boolean);
    $("caption").hidden = !words.length;
    $("caption").textContent = words.join(" · ");
    photo.alt = words.length ? `Photo: ${words.join(", ")}` : "A family photo";
    photo.classList.remove("fading");
  }, matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 400);
}

function step(by) { offset += by; loadPhoto(); }
$("prev").addEventListener("click", () => step(-1));
$("next").addEventListener("click", () => step(1));
document.addEventListener("keydown", event => {
  if (event.target.closest("input, select, textarea")) return;
  if (event.key === "ArrowLeft") step(-1);
  if (event.key === "ArrowRight") step(1);
});
// Swipe to see another.
let swipe = null;
$("frame").addEventListener("pointerdown", event => { swipe = { x: event.clientX, y: event.clientY }; });
$("frame").addEventListener("pointerup", event => {
  if (!swipe) return;
  const dx = event.clientX - swipe.x, dy = event.clientY - swipe.y;
  swipe = null;
  if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5 && !event.target.closest("button")) step(dx < 0 ? 1 : -1);
});

loadPhoto();
// On the hour (or whenever it's set to change), everyone goes back to the same photo.
setInterval(() => {
  if (Date.now() / 1000 + clockSkew >= nextChange) { offset = 0; loadPhoto(); }
}, 15 * 1000);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  loadWeather();
  if (Date.now() / 1000 + clockSkew >= nextChange) { offset = 0; loadPhoto(); }
});

// --- full screen, for a tablet on the wall ---
if (document.fullscreenEnabled) {
  const button = $("fullscreen");
  button.hidden = false;
  button.addEventListener("click", () => document.documentElement.requestFullscreen().catch(() => {}));
  // Leaving full screen is the browser's own Escape key or gesture; a tap on the clock works too.
  $("time").addEventListener("click", () => { if (document.fullscreenElement) document.exitFullscreen(); });
}

// --- power: a gauge the children can read, and today's energy ---
// Thirds of the dial: lower than usual, usual, more than usual. "Usual" is learned from this house's own readings.
const DIAL = { cx: 120, cy: 118, r: 96 };
const ZONES = [
  { color: "var(--good)", words: "Less than usual. Well done!", face: "😊" },
  { color: "var(--warning)", words: "About usual. Is anything on that nobody's using? 💡", face: "🙂" },
  { color: "var(--critical)", words: "Lots on! Switch off what you're not using 🔌", face: "😮" },
];
const kw = watts => `${(watts / 1000).toFixed(watts < 10000 ? 1 : 0)} kW`;
const point = (t, r) => [DIAL.cx + r * Math.cos(Math.PI - t * Math.PI), DIAL.cy - r * Math.sin(Math.PI - t * Math.PI)];
function where(watts, scale) {  // 0 (left) to 1 (right), each zone a third of the dial
  if (watts <= scale.low) return Math.max(0, watts / scale.low) / 3;
  if (watts <= scale.high) return 1 / 3 + (watts - scale.low) / (scale.high - scale.low) / 3;
  return 2 / 3 + Math.min(1, (watts - scale.high) / (scale.top - scale.high)) / 3;
}
let dialScale = null;
function drawDial(scale) {
  const gauge = $("gauge"), { cx, cy, r } = DIAL;
  const arc = (t0, t1) => { const [x0, y0] = point(t0, r), [x1, y1] = point(t1, r); return `M${x0},${y0}A${r},${r} 0 0 1 ${x1},${y1}`; };
  const label = (t, text, anchor) => { const [x, y] = point(t, r + 16); return svg("text", { x, y: y + 4, "text-anchor": anchor, class: "tick" }, text); };
  const needle = svg("g", { id: "needle" });  // svg() takes text, not children
  needle.append(svg("path", { d: `M${cx - 5},${cy} L${cx},${cy - r + 14} L${cx + 5},${cy} Z`, class: "hand" }),
    svg("circle", { cx, cy, r: 9, class: "hand" }));
  needle.style.transformOrigin = `${cx}px ${cy}px`;
  needle.style.transform = "rotate(-90deg)";
  gauge.replaceChildren(
    ...ZONES.map((z, i) => svg("path", { d: arc(i / 3 + .006, (i + 1) / 3 - .006), stroke: z.color, class: "zone" })),
    label(1 / 3, kw(scale.low), "end"), label(2 / 3, kw(scale.high), "start"),
    svg("text", { x: cx - r, y: cy + 18, "text-anchor": "middle", class: "tick" }, "0"),
    svg("text", { x: cx + r, y: cy + 18, "text-anchor": "middle", class: "tick" }, kw(scale.top)),
    needle);
  dialScale = JSON.stringify(scale);
}

// Where the house's power is coming from right now, in words a child can follow.
function sources(p) {
  const supply = { "☀️ Sun": Math.max(p.solar ?? 0, 0), "🔋 Battery": Math.max(-(p.battery ?? 0), 0), "🔌 Grid": Math.max(p.grid ?? 0, 0) };
  const total = Object.values(supply).reduce((a, b) => a + b, 0);
  const charge = p.charge != null ? ` · the battery is ${Math.round(p.charge)}% full` : "";
  if ((p.solar ?? 0) > (p.home ?? 0) && (p.home ?? 0) > 0) return `☀️ The sun is making more than we're using!${charge}`;
  if (!(total > 0)) return charge.replace(" · t", "T");
  const parts = Object.entries(supply).filter(([, w]) => w / total >= .05).map(([name, w]) => `${name} ${Math.round(w / total * 100)}%`);
  return `Coming from: ${parts.join(" · ")}${charge}`;
}

function showPower(p) {
  $("power").hidden = !p.available;
  if (!p.available) return;
  if (dialScale !== JSON.stringify(p.scale)) drawDial(p.scale);
  const needle = $("needle");
  if (!p.up || p.home == null) {
    needle.classList.add("idle");
    $("power-words").replaceChildren(el("span", { className: "mood" }, `No reading from the ${p.device} just now`));
    $("power-from").textContent = "";
    return;
  }
  const t = where(p.home, p.scale), zone = ZONES[Math.min(2, Math.floor(t * 3))];
  needle.classList.remove("idle");
  needle.style.transform = `rotate(${-90 + t * 180}deg)`;
  $("power-words").replaceChildren(el("span", { className: "kw" }, kw(p.home)), " ",
    el("span", { className: "mood" }, `${zone.face} ${zone.words}`));
  $("power-from").textContent = sources(p);
  $("power").dataset.device = p.device;
}

let flowData = null;
function drawFlow() {
  const box = $("flow");
  if (!flowData || !box.clientWidth) return;
  box.replaceChildren(flowData.flows.length ? energyChart(flowData, box.clientWidth)
    : el("p", { className: "muted" }, "Nothing measured yet today."));
}
async function loadPower() {
  try { showPower(await api("/api/power")); } catch { /* try again shortly */ }
}
async function loadFlow() {
  const device = $("power").dataset.device;
  if (!device) return;
  try { flowData = await api("/api/energy", { device }); drawFlow(); } catch { /* keep the last one */ }
}
loadPower().then(loadFlow);
setInterval(loadPower, 30 * 1000);
setInterval(loadFlow, 5 * 60 * 1000);
new ResizeObserver(() => drawFlow()).observe($("flow"));
