"use strict";
// The family page: the time, today's calendar, the weather, and a photo from the NAS that changes on the hour.

// --- clock ---
const timeFormat = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" });
function greeting(hour) {
  if (hour < 5) return "Good night";
  if (hour < 12) return "Good morning";
  if (hour < 18) return "Good afternoon";
  return hour < 22 ? "Good evening" : "Good night";
}
function tick() {
  const now = new Date();
  $("time").textContent = timeFormat.format(now);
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
  const updated = timeFormat.format(new Date(w.updated * 1000));
  box.replaceChildren(...[now, el("p", { className: "facts" }, facts), tip && el("p", { className: "tip" }, tip), hours, days,
    w.stale && el("p", { className: "source muted" }, `Last forecast at ${updated}: can't get a newer one just now`)].filter(Boolean));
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
  let down, warnings;
  try { ({ down, warnings = [] } = await api("/api/down")); } catch { return; }  // keep what's shown
  const key = JSON.stringify([down.map(d => d.name), warnings]);
  if (key === alarmKey) return;  // unchanged: don't make a screen reader say it again
  alarmKey = key;
  $("alarm").hidden = false;
  $("alarm").classList.toggle("calm", !down.length && !warnings.length);
  // This computer over a limit: its first reading, briefly, linking to the Server page.
  const brief = text => text.replace(/ \(limit [^)]*\)$/, "");
  const server = warnings.map(w => el("a", { href: "/server", title: w.alerts.join("\n") },
    `${w.name}: ${brief(w.alerts[0] || "over a limit")}${w.alerts.length > 1 ? ` (+${w.alerts.length - 1})` : ""}`));
  if (!down.length && warnings.length) {
    $("alarm").replaceChildren(el("span", { className: "bell", "aria-hidden": "true" }, "⚠️"), ...server);
    $("alarm").title = warnings.flatMap(w => w.alerts.map(a => `${w.name}: ${a}`)).join("\n");
    return;
  }
  if (!down.length) {  // all well: say so, quietly
    $("alarm").replaceChildren(el("span", { className: "bell", "aria-hidden": "true" }, "✓"), "No alarms active");
    $("alarm").title = "Every device and website is answering";
    return;
  }
  const card = d => el("a", { href: d.website ? `/websites#site=${encodeURIComponent(d.name)}` : `/nerd#device=${encodeURIComponent(d.name)}`,
    title: `Show ${d.name}` }, d.name);
  const names = down.slice(0, ALARM_NAMES).map(card);
  const list = names.flatMap((a, i) => i === 0 ? [a] : [i === names.length - 1 && down.length <= ALARM_NAMES ? " and " : ", ", a]);
  const more = down.length - ALARM_NAMES;
  $("alarm").replaceChildren(el("span", { className: "bell", "aria-hidden": "true" }, "🚨"), ...list,
    ...(more > 0 ? [el("a", { href: "/nerd" }, ` +${more} more`)] : []), down.length === 1 ? " is down" : " are down",
    ...server.flatMap(a => [" · ", a]));
  $("alarm").title = `${down.map(d => d.name).join(", ")} ${down.length === 1 ? "is" : "are"} down`;  // in full, if it's cut short
}
loadAlarm();
setInterval(loadAlarm, 15 * 1000);

// --- the calendar: today and tomorrow side by side, like Apple's day view ---
let agenda = null;
const localDate = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const clockTime = seconds => timeFormat.format(new Date(seconds * 1000));
const weekday = new Intl.DateTimeFormat("en-GB", { weekday: "short" });
function lasts(seconds) {  // 45 min, 1 h, 1 h 30 min
  const minutes = Math.round(seconds / 60), h = Math.floor(minutes / 60), m = minutes % 60;
  return h ? `${h} h${m ? ` ${m} min` : ""}` : `${m} min`;
}
function clockIcon() {
  const icon = svg("svg", { viewBox: "0 0 12 12", class: "ico", "aria-hidden": "true" });
  icon.append(svg("circle", { cx: 6, cy: 6, r: 5 }), svg("path", { d: "M6 3.2V6l2 1.3" }));
  return icon;
}

function dayColumn(day, today, now, several) {
  const date = new Date(`${day.date}T12:00`), start = new Date(`${day.date}T00:00`) / 1000, end = start + 86400;
  const events = today ? day.events.filter(e => e.end > now) : day.events;  // today: only what's still to come
  const tint = (node, e, mins) => {  // custom properties need setProperty
    node.style.setProperty("--c", `var(--if${e.colour})`);
    if (mins != null) node.style.setProperty("--mins", mins);
    return node;
  };
  const chips = events.filter(e => e.all_day).map(e =>
    tint(el("li", { className: "chip", title: several ? e.calendar : "" }, e.title), e));
  let until = null;
  const blocks = events.filter(e => !e.all_day).map(e => {
    const on = today && e.start <= now, apart = until != null && e.start > until;
    until = Math.max(until ?? 0, e.end);
    const times = e.start < start ? `until ${clockTime(e.end)}` : e.end > end ? `from ${clockTime(e.start)}` : `${clockTime(e.start)}–${clockTime(e.end)}`;
    const extra = [lasts(Math.min(e.end, end) - Math.max(e.start, start)), e.location, several && e.calendar].filter(Boolean).join(" · ");
    const block = tint(el("li", { className: `block${on ? " on" : ""}${apart ? " apart" : ""}` },
      el("span", { className: "title" }, e.title),
      el("span", { className: "times" }, clockIcon(), times, el("span", { className: "extra" }, ` · ${extra}`))),
    e, Math.max(0, Math.min(e.end, end) - Math.max(e.start, start)) / 60);
    if (on) block.append(el("i", { className: "now-line", "aria-hidden": "true", style: { top: `${100 * (now - e.start) / (e.end - e.start)}%` } }));
    return block;
  });
  const empty = !events.length && el("li", { className: "empty" }, today && day.events.length ? "That's everything today 🎉" : "Nothing on");
  return el("section", { className: `cal-day${today ? " today" : ""}`, "aria-label": today ? "Today" : "Tomorrow" },
    el("h3", {}, weekday.format(date), " ", el("span", { className: "num" }, String(date.getDate()))),
    chips.length ? el("ul", { className: "chips" }, ...chips) : null,
    el("ol", { className: "blocks" }, ...blocks, ...(empty ? [empty] : []), el("li", { className: "more-count", hidden: true })));
}
// Only as many events as fit: the rest are counted ("+2 more").
function fitDays() {
  for (const list of document.querySelectorAll("#days .blocks")) {
    const blocks = [...list.querySelectorAll(".block")], more = list.querySelector(".more-count");
    blocks.forEach(b => { b.hidden = false; });
    more.hidden = true;
    for (let hidden = 1; list.scrollHeight > list.clientHeight + 1 && hidden <= blocks.length; hidden++) {
      blocks[blocks.length - hidden].hidden = true;
      more.hidden = false;
      more.textContent = `+${hidden} more`;
    }
  }
}
new ResizeObserver(fitDays).observe($("days"));

function showAgenda() {
  const panel = $("calendar");
  panel.hidden = !agenda?.enabled;
  if (panel.hidden) return;
  if (agenda.date !== localDate()) { loadAgenda(); return; }  // past midnight: it's a new day
  const now = Date.now() / 1000, several = agenda.calendars.length > 1;
  $("days").replaceChildren(...(agenda.days || [{ date: agenda.date, events: agenda.events }]).map((day, i) => dayColumn(day, i === 0, now, several)));
  fitDays();
  $("calendar-note").textContent = agenda.problems.map(p => `Can't read ${p.calendar}${agenda.stale ? " (showing what it last said)" : ""}: ${p.error}.`).join(" ");
}
async function loadAgenda() {
  try { agenda = await api("/api/calendar"); } catch {
    if (agenda?.enabled) agenda = { ...agenda, problems: [{ calendar: "the calendar", error: "the app isn't answering just now" }] };
  }
  showAgenda();
}
loadAgenda();
setInterval(loadAgenda, 2 * 60 * 1000);  // the app reads each calendar at most every 15 minutes, so this costs nothing
setInterval(showAgenda, 30 * 1000);  // events drop off as they finish, and the now line moves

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

// --- power: an old ammeter the children can read, and today's energy ---
// Thirds of the scale: lower than usual, usual, more than usual. "Usual" is learned from this house's own readings,
// so the kilowatts aren't evenly spaced, as on many an old meter: each third covers its own stretch of them.
const ZONES = [  // words for screen readers: on screen, the needle and the paint say it
  { paint: "#4f8a3c", words: "less than usual" },
  { paint: "#d19a1e", words: "about usual" },
  { paint: "#b23a2a", words: "more than usual" },
];
// The face's centre; the needle's pivot, near the top; the scale's radius around the pivot; how far the needle swings each way.
const METER = { cx: 120, cy: 120, px: 120, py: 80, r: 88, sweep: 50 };
const kw = watts => `${(watts / 1000).toFixed(watts < 10000 ? 1 : 0)} kW`;
function where(watts, scale) {  // 0 (left) to 1 (right), each zone a third of the scale
  if (watts <= scale.low) return Math.max(0, watts / scale.low) / 3;
  if (watts <= scale.high) return 1 / 3 + (watts - scale.low) / (scale.high - scale.low) / 3;
  return 2 / 3 + Math.min(1, (watts - scale.high) / (scale.top - scale.high)) / 3;
}
const swing = t => (t - 0.5) * 2 * METER.sweep;  // degrees from straight down: left of it is negative
function onScale(degrees, r) {
  const a = degrees * Math.PI / 180;
  return [METER.px + r * Math.sin(a), METER.py + r * Math.cos(a)];
}
// svg() takes text, not children: this one takes children.
const part = (tag, attrs, ...children) => { const n = svg(tag, attrs); n.append(...children); return n; };
const shade = (id, kind, attrs, stops) => part(kind, { id, ...attrs },
  ...stops.map(([offset, color, opacity = 1]) => svg("stop", { offset, "stop-color": color, "stop-opacity": opacity })));
let dialScale = null;
function drawDial(scale) {
  const gauge = $("gauge"), { cx, cy, px, py, r } = METER;
  gauge.setAttribute("viewBox", "0 0 240 240");
  const defs = part("defs", {},
    shade("am-bakelite", "linearGradient", { x1: 0, y1: 0, x2: 0, y2: 1 }, [[0, "#3a3633"], [0.5, "#161412"], [1, "#050505"]]),
    shade("am-brass", "linearGradient", { x1: 0, y1: 0, x2: 1, y2: 1 },
      [[0, "#f1d48a"], [0.22, "#b8913f"], [0.45, "#e8c776"], [0.7, "#8c6a26"], [1, "#d6b264"]]),
    shade("am-face", "radialGradient", { cx: 0.46, cy: 0.42, r: 0.62 }, [[0, "#fbf5e3"], [0.7, "#efe5c8"], [1, "#d8c9a0"]]),
    shade("am-boss", "radialGradient", { cx: 0.38, cy: 0.32, r: 0.7 }, [[0, "#4a4744"], [0.55, "#151311"], [1, "#000"]]),
    shade("am-glass", "linearGradient", { x1: 0, y1: 0, x2: 0.75, y2: 0.75 }, [[0, "#fff", 0.32], [0.42, "#fff", 0.08], [0.43, "#fff", 0]]));
  const arc = (r, d0, d1) => { const [x0, y0] = onScale(d0, r), [x1, y1] = onScale(d1, r); return `M${x0},${y0}A${r},${r} 0 0 0 ${x1},${y1}`; };
  const tick = (degrees, from, to, width) => { const [x0, y0] = onScale(degrees, from), [x1, y1] = onScale(degrees, to);
    return svg("line", { x1: x0, y1: y0, x2: x1, y2: y1, "stroke-width": width, class: "am-ink" }); };
  // Kilowatts marked along the scale: a round step that gives at most six numbers, finer ticks between.
  const top = scale.top / 1000, at = v => swing(where(v * 1000, scale));
  const step = [0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50].find(n => top / n <= 6) ?? 100;
  const minor = step / ([0.2, 2, 20].includes(step) ? 4 : 5);
  const majors = [];
  for (let v = 0; v <= top + 1e-9; v += step) majors.push(+v.toFixed(3));
  if (majors[majors.length - 1] < top - 1e-9) majors.push(top);
  const ticks = [];
  let last = -Infinity;
  for (let v = 0; v <= top + 1e-9; v += minor) {  // where the scale is squeezed, fewer of them
    const d = at(+v.toFixed(3));
    if (majors.some(m => Math.abs(m - v) < 1e-6) || d - last < 1.6) continue;
    ticks.push(tick(d, r, r + 7, 0.7));
    last = d;
  }
  const numbers = [];  // spaced so they don't touch: the top one always shown
  for (const v of majors) {
    if (numbers.length && at(v) - at(numbers[numbers.length - 1]) < 9) { if (v !== top) continue; numbers.pop(); }
    numbers.push(v);
  }
  const needle = part("g", { id: "needle" },
    svg("path", { d: `M${px - 1.8},${py} L${px - 0.45},${py + r + 5} L${px + 0.45},${py + r + 5} L${px + 1.8},${py} Z`, class: "am-needle" }),
    svg("path", { d: `M${px - 3},${py} L${px},${py - 11} L${px + 3},${py} Z`, class: "am-needle" }));
  needle.style.transformOrigin = `${px}px ${py}px`;
  needle.style.transform = `rotate(${METER.sweep}deg)`;  // resting on nought, until there's a reading
  const screw = (x, y, turn) => part("g", { transform: `translate(${x} ${y}) rotate(${turn})` },
    svg("circle", { r: 4.6, fill: "url(#am-brass)", stroke: "#6b5220", "stroke-width": 0.6 }),
    svg("line", { x1: -3.4, y1: 0, x2: 3.4, y2: 0, stroke: "#4a3812", "stroke-width": 1 }));
  const site = $("site")?.textContent.trim();
  gauge.replaceChildren(defs,
    svg("circle", { cx, cy, r: 119, fill: "url(#am-bakelite)" }),
    svg("circle", { cx, cy, r: 110, fill: "url(#am-brass)" }),
    svg("circle", { cx, cy, r: 101.5, fill: "#5a4418" }),
    svg("circle", { cx, cy, r: 100, fill: "url(#am-face)" }),
    svg("circle", { cx, cy, r: 99, fill: "none", stroke: "#000", "stroke-opacity": 0.18, "stroke-width": 3 }),
    // The three stretches, painted under the scale.
    ...ZONES.map((z, i) => svg("path", { d: arc(r - 5, swing(i / 3) + 0.6, swing((i + 1) / 3) - 0.6), stroke: z.paint, class: "am-paint" })),
    svg("path", { d: arc(r, -METER.sweep, METER.sweep), class: "am-ink am-line" }),
    svg("path", { d: arc(r + 7, -METER.sweep, METER.sweep), class: "am-ink am-line" }),
    ...ticks, ...majors.map(v => tick(at(v), r, r + 12, 1.2)),
    ...numbers.map(v => { const [x, y] = onScale(at(v), r + 21); return svg("text", { x, y: y + 4, "text-anchor": "middle", class: "am-number" }, String(v)); }),
    svg("text", { x: cx, y: 52, "text-anchor": "middle", class: "am-label" }, "KILOWATT"),  // above the pivot, clear of the needle
    ...(site ? [svg("text", { x: cx, y: 207, "text-anchor": "middle", class: "am-maker" }, site.toUpperCase())] : []),
    screw(82, 68, 35), screw(158, 68, -20),
    needle,
    svg("circle", { cx: px, cy: py, r: 13, fill: "url(#am-boss)" }),
    svg("circle", { cx: px, cy: py, r: 3, fill: "url(#am-brass)" }),
    svg("circle", { cx, cy, r: 99, fill: "url(#am-glass)", class: "am-glass" }));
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
  needle.style.transform = `rotate(${-swing(t)}deg)`;  // turned left of straight down is clockwise
  // The dial shows how much; the number is still there for screen readers and on hover.
  $("power-words").replaceChildren(el("span", { className: "sr-only" }, `${kw(p.home)}, ${zone.words}`));
  $("gauge").querySelector("title")?.remove();
  $("gauge").prepend(svg("title", {}, `Using ${kw(p.home)} now`));
  $("power-from").textContent = sources(p);
  $("power").dataset.device = p.device;
}

// Where the electricity came from and went: yesterday (a whole day, the same all day) or today so far.
let flowData = null, flowDay = "yesterday", flowChosen = false;
const dayBefore = () => { const d = new Date(); d.setDate(d.getDate() - 1); return localDate(d); };
const share = (part, whole) => whole > 0 ? Math.round(100 * part / whole) : 0;
// A sentence or two a child could follow, worked out from the numbers.
function flowStory(d) {
  const flow = (from, to) => d.flows.find(f => f.from === from && f.to === to)?.kwh ?? 0;
  const home = d.uses.home, ours = flow("solar", "home") + flow("battery", "home"), lines = [];
  if (home > 0) {
    const covered = share(ours, home);
    lines.push(covered >= 95 ? `The house used ${kwh(home)}, and the sun and the battery covered almost all of it 🎉`
      : covered >= 5 ? `The house used ${kwh(home)}. The sun and the battery covered ${covered}% of it; the rest came from the grid.`
      : `The house used ${kwh(home)}, nearly all of it from the grid.`);
  }
  const bought = d.sources.grid, stored = flow("grid", "battery");
  if (stored >= 1 && stored >= bought * 0.3)
    lines.push(`${stored >= bought * 0.5 ? "Most" : "Some"} of the electricity from the grid went into the battery, to use later.`);
  if (d.sources.solar >= 0.5) lines.push(`The sun made ${kwh(d.sources.solar)} ☀️`);
  if (d.uses.grid >= 0.5) lines.push(`We sold ${kwh(d.uses.grid)} back to the grid.`);
  return lines;
}
function drawFlow() {
  const box = $("flow");
  if (!flowData || !box.clientWidth) return;
  box.replaceChildren(flowData.flows.length ? energyChart(flowData, box.clientWidth, { minShare: 0.01 })
    : el("p", { className: "muted" }, flowDay === "today" ? "Nothing measured yet today." : "No readings for yesterday."));
}
// Just the day under the heading; the story of it, and how to read the chart, in a box from the ⓘ.
function showFlow() {
  const today = flowDay === "today", now = timeFormat.format(new Date());
  const estimated = !today && flowData.flows.length && flowData.covered < 0.5;
  const date = new Date(`${flowData.day}T12:00`).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" });
  for (const button of $("flow-days").children) button.setAttribute("aria-pressed", String(button.dataset.day === flowDay));
  $("flow-when").textContent = today ? `Today, up to ${now}` : `${date}${estimated ? " · partly estimated" : ""}`;
  $("flow-explain-title").textContent = today ? `Today so far, up to ${now}` : date;
  $("flow-story").replaceChildren(...(flowData.flows.length ? flowStory(flowData) : ["Nothing was measured."]).map(line => el("p", {}, line)));
  $("flow-note").textContent = today ? "The day isn't over yet: this is from midnight until now."
    : estimated ? "The app was only running for part of the day, so some of the split is estimated." : "";
  drawFlow();
}
// The ⓘ: a hint on hover, and on a click or tap a see-through box with the day's story. Escape, ✕ or a click elsewhere shuts it.
function explainFlow(open, refocus = false) {
  const box = $("flow-explain");
  box.hidden = !open;
  $("flow-info").setAttribute("aria-expanded", String(open));
  if (open) {  // over the chart, below the day buttons wherever they've wrapped to, and no taller than the panel
    const top = $("flow-when").offsetTop;
    box.style.top = `${top}px`;
    box.style.maxHeight = `${box.offsetParent.clientHeight - top + 12}px`;  // into the panel's padding
    box.querySelector(".close").focus();
  } else if (refocus) $("flow-info").focus();
}
$("flow-info").addEventListener("click", () => explainFlow($("flow-explain").hidden, true));
$("flow-explain").querySelector(".close").addEventListener("click", () => explainFlow(false, true));
document.addEventListener("keydown", event => { if (event.key === "Escape" && !$("flow-explain").hidden) explainFlow(false, true); });
document.addEventListener("pointerdown", event => {
  if (!$("flow-explain").hidden && !event.target.closest("#flow-explain, #flow-info, #flow-days")) explainFlow(false);
});
async function loadPower() {
  try { showPower(await api("/api/power")); } catch { /* try again shortly */ }
}
async function loadFlow() {
  const device = $("power").dataset.device;
  if (!device) return;
  try {
    let data = await api("/api/energy", { device, day: flowDay === "today" ? localDate() : dayBefore() });
    if (!flowChosen && flowDay === "yesterday" && !data.flows.length) {  // no readings yesterday: today's will have to do
      flowDay = "today";
      data = await api("/api/energy", { device, day: localDate() });
    }
    flowData = data;
    showFlow();
  } catch { /* keep the last one */ }
}
$("flow-days").addEventListener("click", event => {
  const day = event.target.closest("button")?.dataset.day;
  if (!day || day === flowDay) return;
  flowDay = day;
  flowChosen = true;
  loadFlow();
});
loadPower().then(loadFlow);
setInterval(loadPower, 30 * 1000);
setInterval(loadFlow, 5 * 60 * 1000);
new ResizeObserver(() => drawFlow()).observe($("flow"));
