"use strict";
// Light or dark pages. Auto turns them dark from sunset to sunrise where the site is (set on the Admin page),
// or follows the device until that's set. Loaded in <head>, so a dark page never flashes light. Kept per browser.
(() => {
  const MODE_KEY = "homenms-theme", SUN_KEY = "homenms-sun";
  const MODES = [["auto", "Auto"], ["light", "Light"], ["dark", "Dark"], ["device", "Same as device"]];
  const device = matchMedia("(prefers-color-scheme: dark)");
  const read = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } };
  const write = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* this visit only */ } };
  let mode = read(MODE_KEY, "auto"), sun = read(SUN_KEY, null), timer = null, picker = null;
  if (!MODES.some(([m]) => m === mode)) mode = "auto";

  function sunDark() {  // null when the site's place isn't known
    if (!sun?.located) return null;
    const now = Date.now() / 1000;
    if (!sun.next || now < sun.next) return sun.dark;
    return now - sun.next < 6 * 3600 ? !sun.dark : null;  // the change came while the computer slept: until we hear
  }
  const time = ts => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  function apply() {
    const dark = mode === "dark" || (mode === "device" && device.matches) || (mode === "auto" && (sunDark() ?? device.matches));
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    const auto = picker?.querySelector('option[value="auto"]');
    if (!auto) return;
    const now = sunDark();
    auto.textContent = now == null ? "Auto (same as device)"
      : sun.next && Date.now() / 1000 < sun.next ? `Auto · ${now ? "light" : "dark"} at ${time(sun.next)}` : `Auto · ${now ? "dark" : "light"}`;
    picker.title = now == null ? "Set the site's place on the Admin page for dark pages from sunset" : "Dark from sunset to sunrise";
  }
  async function refresh() {
    clearTimeout(timer);
    try {
      const response = await fetch("/api/sun", { cache: "no-store" });
      if (response.ok) write(SUN_KEY, sun = await response.json());
    } catch { /* keep what we knew */ }
    apply();
    // Again just after the next sunrise or sunset, and at least hourly.
    const wait = sun?.next ? sun.next * 1000 - Date.now() + 5000 : Infinity;
    timer = setTimeout(refresh, Math.max(5000, Math.min(wait, 3600e3)));
  }

  apply();
  device.addEventListener("change", apply);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  window.addEventListener("homenms-sun", refresh);  // the Admin page changed the place
  document.addEventListener("DOMContentLoaded", () => {
    const nav = document.querySelector("header nav");
    if (nav) {
      picker = document.createElement("select");
      picker.id = "theme";
      picker.setAttribute("aria-label", "Theme");
      for (const [value, label] of MODES) picker.append(Object.assign(document.createElement("option"), { value, textContent: label }));
      picker.value = mode;
      picker.addEventListener("change", () => { write(MODE_KEY, mode = picker.value); apply(); });
      nav.prepend(picker);
    }
    refresh();
  });
})();
