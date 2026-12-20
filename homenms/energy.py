"""A day's energy flows for a home battery: where the energy came from and where it went.

The battery only reports daily totals per source or use (solar made, used at home, charged,
discharged), not which went where. The split comes from the power readings taken at each poll:
each reading is shared out the way the battery itself prioritises it (solar serves the home
first, then the battery, then the grid). Whatever the battery's totals show that the readings
don't (the app wasn't running all day) is shared out the same way, and the result is scaled to
the battery's totals, so the numbers agree with its own app.
"""
import datetime as dt
import sqlite3
from typing import Dict, List, Optional, Tuple

SOURCES = ("solar", "battery", "grid")
SINKS = ("home", "battery", "grid")
# Who serves whom first. Battery to battery and grid to grid can't happen.
ORDER = (("solar", "home"), ("solar", "battery"), ("solar", "grid"),
         ("battery", "home"), ("battery", "grid"),
         ("grid", "home"), ("grid", "battery"))
POWER = ("power.solar", "power.battery", "power.grid", "power.home")
TOTALS = {("source", "solar"): "energy.solar", ("source", "battery"): "energy.discharged",
          ("sink", "home"): "energy.home", ("sink", "battery"): "energy.charged"}
MAX_GAP = 300  # seconds: a reading stands for at most this long; longer gaps are left out


def allocate(solar: float, battery: float, grid: float, home: float) -> Dict[Tuple[str, str], float]:
    """One reading's power (W) by route. battery: + charging; grid: + importing."""
    supply = {"solar": max(solar, 0.0), "battery": max(-battery, 0.0), "grid": max(grid, 0.0)}
    demand = {"home": max(home, 0.0), "battery": max(battery, 0.0), "grid": max(-grid, 0.0)}
    routes = {}
    for source, sink in ORDER:
        amount = min(supply[source], demand[sink])
        if amount > 0:
            routes[(source, sink)] = amount
            supply[source] -= amount
            demand[sink] -= amount
    return routes


def integrate(readings: List[Tuple[int, Dict[str, float]]], end: int) -> Tuple[Dict[Tuple[str, str], float], int]:
    """kWh by route from readings [(ts, {metric: W})] in time order, and the seconds covered."""
    energy: Dict[Tuple[str, str], float] = {}
    covered = 0
    for i, (ts, values) in enumerate(readings):
        if any(m not in values for m in POWER):
            continue
        following = readings[i + 1][0] if i + 1 < len(readings) else end
        seconds = max(0, min(following - ts, MAX_GAP))
        covered += seconds
        routes = allocate(values["power.solar"], values["power.battery"], values["power.grid"], values["power.home"])
        for route, watts in routes.items():
            energy[route] = energy.get(route, 0.0) + watts * seconds / 3.6e6
    return energy, covered


def fit(energy: Dict[Tuple[str, str], float], totals: Dict[Tuple[str, str], float], rounds: int = 50) -> Dict[Tuple[str, str], float]:
    """Scale the routes so the sources and uses the battery reports add up to its figures.

    Grid import and export aren't reported per day, so they are left free and follow along.
    """
    energy = dict(energy)
    for _ in range(rounds):
        for (side, name), target in totals.items():
            routes = [r for r in energy if r[0 if side == "source" else 1] == name]
            have = sum(energy[r] for r in routes)
            if have > 0:
                for r in routes:
                    energy[r] *= target / have
    return energy


def unexplained(energy: Dict[Tuple[str, str], float], totals: Dict[Tuple[str, str], float]) -> Dict[Tuple[str, str], float]:
    """Routes for the part of the battery's totals that the readings don't cover, shared out in the
    usual order; the grid makes up any shortfall and takes anything left over."""
    def missing(side: str, name: str) -> float:
        seen = sum(v for r, v in energy.items() if r[0 if side == "source" else 1] == name)
        return max(totals.get((side, name), 0.0) - seen, 0.0)
    supply = {"solar": missing("source", "solar"), "battery": missing("source", "battery")}
    demand = {"home": missing("sink", "home"), "battery": missing("sink", "battery")}
    routes: Dict[Tuple[str, str], float] = {}
    for source, sink in (("solar", "home"), ("solar", "battery"), ("battery", "home")):
        amount = min(supply[source], demand[sink])
        routes[(source, sink)] = amount
        supply[source] -= amount
        demand[sink] -= amount
    routes[("grid", "home")], routes[("grid", "battery")] = demand["home"], demand["battery"]
    routes[("solar", "grid")], routes[("battery", "grid")] = supply["solar"], supply["battery"]
    return {r: v for r, v in routes.items() if v > 0}


def day_bounds(day: dt.date) -> Tuple[int, int]:
    start = dt.datetime.combine(day, dt.time())
    return int(start.timestamp()), int((start + dt.timedelta(days=1)).timestamp())


def day_energy(conn: sqlite3.Connection, device: str, day: dt.date, now: Optional[int] = None) -> Dict:
    start, end = day_bounds(day)
    now = int(dt.datetime.now().timestamp()) if now is None else now
    end = min(end, now)
    rows = conn.execute(
        f"SELECT ts, metric, value FROM samples WHERE device = ? AND ts >= ? AND ts < ?"
        f" AND metric IN ({', '.join('?' * (len(POWER) + len(TOTALS)))}) ORDER BY ts",
        (device, start, end, *POWER, *TOTALS.values())).fetchall()
    readings: List[Tuple[int, Dict[str, float]]] = []
    last: Dict[str, float] = {}
    for ts, metric, value in rows:
        if metric in POWER:
            if not readings or readings[-1][0] != ts:
                readings.append((ts, {}))
            readings[-1][1][metric] = value
        else:
            last[metric] = value  # the battery's running total for the day; its last value is the day's
    energy, covered = integrate(readings, end)
    totals = {key: last[metric] for key, metric in TOTALS.items() if metric in last}
    for route, kwh in unexplained(energy, totals).items():
        energy[route] = energy.get(route, 0.0) + kwh
    fitted = fit(energy, totals)
    flows = [{"from": s, "to": t, "kwh": round(fitted[(s, t)], 3)} for s, t in ORDER if fitted.get((s, t), 0) >= 0.0005]
    return {
        "day": day.isoformat(), "start": start, "end": end,
        "covered": round(covered / max(end - start, 1), 3),  # share of the day with readings
        "flows": flows,
        "sources": {s: round(sum(f["kwh"] for f in flows if f["from"] == s), 3) for s in SOURCES},
        "uses": {s: round(sum(f["kwh"] for f in flows if f["to"] == s), 3) for s in SINKS},
        "reported": {f"{side}.{name}": value for (side, name), value in totals.items()},
    }


# For the Home page's gauge: what counts as low and high is this house's own normal use.
SCALE_DAYS = 14
SCALE_DEFAULT = {"low": 500.0, "high": 1500.0, "top": 4000.0, "learned": False}


def usage_scale(conn: sqlite3.Connection, device: str, now: int) -> Dict[str, object]:
    """Home power (W) below which use is lower than usual (the quietest 40% of readings) and above which it's
    more than usual (the busiest 20%), and the gauge's top. Until there's a day of readings, plain guesses."""
    values = [row[0] for row in conn.execute(
        "SELECT value FROM samples WHERE device = ? AND metric = 'power.home' AND ts >= ? AND value >= 0 ORDER BY value",
        (device, now - SCALE_DAYS * 86400))]
    if len(values) < 500:
        return dict(SCALE_DEFAULT)
    at = lambda share: values[min(len(values) - 1, int(len(values) * share))]
    low, high = at(0.4), max(at(0.8), at(0.4) + 100)
    top = max(at(0.99) * 1.1, high * 2)
    return {"low": round(low), "high": round(high), "top": float(-(-top // 1000) * 1000), "learned": True}


SOLAR_DEFAULT_TOP = 4000.0


def solar_top(conn: sqlite3.Connection, device: str, now: int) -> float:
    """The solar gauge's top (W): the most the panels have made lately, rounded up to a whole kilowatt."""
    row = conn.execute("SELECT MAX(value) FROM samples WHERE device = ? AND metric = 'power.solar' AND ts >= ?",
                       (device, now - SCALE_DAYS * 86400)).fetchone()
    peak = row[0] if row and row[0] else 0
    return float(max(1000, -(-peak // 1000) * 1000)) if peak >= 500 else SOLAR_DEFAULT_TOP
