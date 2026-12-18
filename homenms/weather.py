"""The forecast for the home page, from Open-Meteo: free, and needs no account or key.

Only the site's place goes with the request, rounded to about a kilometre. The answer is kept for a quarter of an
hour, however many screens are showing the page.
"""
import asyncio
import json
import logging
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

URL = "https://api.open-meteo.com/v1/forecast"
FRESH = 15 * 60      # seconds an answer is used for
RETRY = 5 * 60       # seconds to wait after a failure
STALE = 6 * 3600     # an older answer is still shown, marked as old, when a new one can't be had
HOURS, DAYS = 12, 3

# WMO weather codes: what to call them, and a picture by day and by night.
CODES = {
    0: ("Clear", "☀️", "🌙"), 1: ("Mostly clear", "🌤️", "🌙"), 2: ("Partly cloudy", "⛅", "☁️"), 3: ("Cloudy", "☁️", "☁️"),
    45: ("Fog", "🌫️", "🌫️"), 48: ("Freezing fog", "🌫️", "🌫️"),
    51: ("Light drizzle", "🌦️", "🌧️"), 53: ("Drizzle", "🌦️", "🌧️"), 55: ("Heavy drizzle", "🌧️", "🌧️"),
    56: ("Freezing drizzle", "🌧️", "🌧️"), 57: ("Freezing drizzle", "🌧️", "🌧️"),
    61: ("Light rain", "🌦️", "🌧️"), 63: ("Rain", "🌧️", "🌧️"), 65: ("Heavy rain", "🌧️", "🌧️"),
    66: ("Freezing rain", "🌧️", "🌧️"), 67: ("Freezing rain", "🌧️", "🌧️"),
    71: ("Light snow", "🌨️", "🌨️"), 73: ("Snow", "🌨️", "🌨️"), 75: ("Heavy snow", "❄️", "❄️"), 77: ("Snow grains", "🌨️", "🌨️"),
    80: ("Showers", "🌦️", "🌧️"), 81: ("Showers", "🌧️", "🌧️"), 82: ("Heavy showers", "🌧️", "🌧️"),
    85: ("Snow showers", "🌨️", "🌨️"), 86: ("Heavy snow showers", "❄️", "❄️"),
    95: ("Thunderstorm", "⛈️", "⛈️"), 96: ("Thunderstorm with hail", "⛈️", "⛈️"), 99: ("Thunderstorm with hail", "⛈️", "⛈️"),
}


def describe(code: Any, day: Any = True) -> Dict[str, Any]:
    text, sun, moon = CODES.get(code if isinstance(code, int) else -1, ("", "🌡️", "🌡️"))
    if code == 0 and day:
        text = "Sunny"
    return {"code": code, "text": text, "icon": sun if day in (True, 1, None) else moon}


def _round(value: Any) -> Optional[int]:
    return round(value) if isinstance(value, (int, float)) else None


def summarise(raw: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """Open-Meteo's answer, cut down to what the page shows. Times are the site's own (local) times."""
    current, hourly, daily = raw.get("current") or {}, raw.get("hourly") or {}, raw.get("daily") or {}

    def at(series: Dict[str, Any], name: str, i: int) -> Any:
        values = series.get(name) or []
        return values[i] if i < len(values) else None

    stamp = str(current.get("time") or "")
    times: List[str] = [str(t) for t in hourly.get("time") or []]
    this_hour = next((i for i, t in enumerate(times) if t[:13] == stamp[:13]), None)
    hours = []
    for i, t in enumerate(times):
        if t > stamp and len(hours) < HOURS:
            hours.append({"time": t[11:16], "temp": _round(at(hourly, "temperature_2m", i)),
                          "rain": at(hourly, "precipitation_probability", i),
                          **describe(at(hourly, "weather_code", i), at(hourly, "is_day", i))})
    days = []
    for i, day in enumerate(daily.get("time") or []):
        days.append({"date": day, "high": _round(at(daily, "temperature_2m_max", i)), "low": _round(at(daily, "temperature_2m_min", i)),
                     "rain": at(daily, "precipitation_probability_max", i), **describe(at(daily, "weather_code", i)),
                     "sunrise": str(at(daily, "sunrise", i) or "")[11:16], "sunset": str(at(daily, "sunset", i) or "")[11:16]})
    return {
        "located": True,
        "now": {"temp": _round(current.get("temperature_2m")), "feels": _round(current.get("apparent_temperature")),
                "wind": _round(current.get("wind_speed_10m")), "day": bool(current.get("is_day", 1)),
                "rain": at(hourly, "precipitation_probability", this_hour) if this_hour is not None else None,
                **describe(current.get("weather_code"), current.get("is_day", 1))},
        "today": days[0] if days else None,
        "days": days[1:1 + DAYS],
        "hours": hours,
        "updated": int(time.time() if now is None else now),
        "source": "Open-Meteo",
    }


class Weather:
    def __init__(self, url: Optional[str] = None):
        self.url = url or URL
        self.kept: Optional[Tuple[Tuple[float, float], float, Dict[str, Any]]] = None
        self.failed = 0.0
        self.lock = asyncio.Lock()

    def _fetch(self, place: Tuple[float, float]) -> Dict[str, Any]:
        query = urllib.parse.urlencode({
            "latitude": place[0], "longitude": place[1], "timezone": "auto", "forecast_days": 1 + DAYS,
            "wind_speed_unit": "mph",
            "current": "temperature_2m,apparent_temperature,weather_code,is_day,wind_speed_10m",
            "hourly": "temperature_2m,weather_code,precipitation_probability,is_day",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        })
        request = urllib.request.Request(f"{self.url}?{query}", headers={"User-Agent": "homenms", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read(2_000_000))

    async def get(self, latitude: float, longitude: float) -> Dict[str, Any]:
        place = (round(latitude, 2), round(longitude, 2))
        async with self.lock:
            kept = self.kept if self.kept and self.kept[0] == place else None
            if kept and time.time() - kept[1] < FRESH:
                return kept[2]
            if time.time() - self.failed > RETRY:
                try:
                    data = summarise(await asyncio.to_thread(self._fetch, place))
                    self.kept = (place, time.time(), data)
                    return data
                except Exception as exc:  # no network, a refusal, or an answer that isn't what was asked for
                    self.failed = time.time()
                    log.warning("weather: couldn't get the forecast: %s", exc)
            if kept and time.time() - kept[1] < STALE:
                return {**kept[2], "stale": True}
            return {"located": True, "error": "The forecast can't be fetched just now."}
