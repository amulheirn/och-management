"""How the network fits together, worked out from what the checks already see.

The switches here keep no table of which device is on which port that can be read (the Netgear Plus switches
offer none), so links come from, most certain first:

- links set by hand: links: in the config, which always win
- Wi-Fi: each access point's list of its clients, matched to devices by address or name
- traffic: the two ends of a cable see the same traffic, in and out swapped. A day of port counters is
  compared; the busier direction must also rise and fall together at both ends, and be more than the
  background broadcasts every switch port carries, which look alike everywhere
- a switch port described with a device's name, such as "Firewall"
- the firewall's traffic log, for which of its networks a device is on when nothing closer is known
"""
import re
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

INTERNET = "internet"
WINDOW = 24 * 3600
BUCKET = 600
MIN_BUCKETS = 30            # five hours of overlap, at least
MAX_ERROR = 0.2             # how far apart the two ends may be, as a share of all their traffic
MIN_CORRELATION = 0.8
NOT_A_PORT = re.compile(r"^(ath|wlan|wl\d|bridge|br\d|vlan|ovs|sit|lo$|tun|ip6|gre|dummy|docker|veth|ssl\.|npu|mesh|ppp)", re.I)
WAN = re.compile(r"^(wan|ppp|dsl|lte)", re.I)
SWITCHES = ("switch", "firewall")
CACHE_SECONDS = 600

Endpoint = Tuple[str, str]  # device, interface


def pearson(x: List[float], y: List[float]) -> float:
    n = len(x)
    if n < 2:
        return 0.0
    mx, my = sum(x) / n, sum(y) / n
    sx = sum((a - mx) ** 2 for a in x) ** 0.5
    sy = sum((b - my) ** 2 for b in y) ** 0.5
    if not sx or not sy:
        return 0.0
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (sx * sy)


def load_series(database: Path, devices: Iterable[str], now: float) -> Dict[Tuple[str, str, str], Dict[int, float]]:
    """Ten-minute averages of every interface's traffic over the last day: (device, interface, in|out) -> bucket -> bit/s."""
    names = list(devices)
    if not names:
        return {}
    sums: Dict[Tuple[str, str, str], Dict[int, List[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute(f"SELECT device, metric, ts, value FROM samples WHERE ts >= ? AND metric LIKE 'if.%' "
                            f"AND device IN ({','.join('?' * len(names))})", (int(now - WINDOW), *names))
        for device, metric, ts, value in rows:
            m = re.match(r"if\.(.+)\.(in|out)$", metric)
            if m and value is not None:
                cell = sums[(device, m.group(1), m.group(2))][ts // BUCKET]
                cell[0] += value
                cell[1] += 1
    finally:
        conn.close()
    return {key: {b: total / count for b, (total, count) in cells.items()} for key, cells in sums.items()}


def compare(series, a: Endpoint, b: Endpoint, background: Dict[str, float]) -> Optional[Tuple[float, float]]:
    """(error, correlation) if a and b could be the two ends of one cable, else None."""
    parts = [series.get((*end, way)) for end in (a, b) for way in ("in", "out")]
    if not all(parts):
        return None
    a_in, a_out, b_in, b_out = parts
    buckets = sorted(set(a_in) & set(a_out) & set(b_in) & set(b_out))
    if len(buckets) < MIN_BUCKETS:
        return None
    volume = sum(a_in[k] + a_out[k] + b_in[k] + b_out[k] for k in buckets)
    if not volume:
        return None
    error = sum(abs(a_in[k] - b_out[k]) + abs(a_out[k] - b_in[k]) for k in buckets) / volume
    x, y = (a_in, b_out) if sum(a_in[k] for k in buckets) >= sum(a_out[k] for k in buckets) else (a_out, b_in)
    busier = sum(x[k] for k in buckets) / len(buckets)
    if busier < 20_000 or busier < 2 * max(background.get(a[0], 0), background.get(b[0], 0)):
        return None  # only the broadcasts that every port carries: alike everywhere, so proof of nothing
    return error, pearson([x[k] for k in buckets], [y[k] for k in buckets])


def match_cables(series, ports: Dict[str, List[str]], kinds: Dict[str, str]) -> List[Dict[str, Any]]:
    """Pairs of ports whose traffic mirrors each other, best first, each port used once."""
    background = {}
    for device, names in ports.items():
        if kinds.get(device) == "switch":
            outs = [sum(s.values()) / len(s) for n in names if (s := series.get((device, n, "out")))]
            if outs:
                background[device] = min(outs)
    ends = [(d, n) for d, names in ports.items() for n in names]
    found = []
    for i, a in enumerate(ends):
        for b in ends[i + 1:]:
            if a[0] == b[0] or not ({kinds.get(a[0]), kinds.get(b[0])} & set(SWITCHES)):
                continue
            result = compare(series, a, b, background)
            if result and result[0] <= MAX_ERROR and result[1] >= MIN_CORRELATION:
                found.append((result[0], result[1], a, b))
    used, uplinked, joined, links = set(), set(), set(), []
    for error, correlation, a, b in sorted(found, key=lambda f: f[0]):
        pair = frozenset((a[0], b[0]))
        if a in used or b in used or pair in joined:
            continue
        # A device that isn't a switch has one way in.
        if any(kinds.get(end[0]) not in SWITCHES and end[0] in uplinked for end in (a, b)):
            continue
        used |= {a, b}
        joined.add(pair)
        uplinked |= {end[0] for end in (a, b) if kinds.get(end[0]) not in SWITCHES}
        links.append({"a": a, "b": b, "how": "traffic", "match": round(1 - error, 3), "correlation": round(correlation, 3)})
    return links


def _segments(database: Path) -> Dict[str, str]:
    """Each local address's firewall interface, from the latest traffic log line it was the source of."""
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=10)
    try:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'flows'").fetchone()
        if not exists:
            return {}
        return {key: interface for key, interface, _ in conn.execute(
            "SELECT key, a, max(ts) FROM flows WHERE kind = 'a' GROUP BY key")}
    finally:
        conn.close()


class Topology:
    """Builds the map on request; the traffic matching, the slow part, is kept for ten minutes."""

    def __init__(self, database: Path):
        self.database = database
        self.cached: Optional[Tuple[float, Any]] = None

    def build(self, states: List[Dict[str, Any]], manual: List[Dict[str, Any]], now: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        states = [s for s in states if s["type"] != "website" and not s.get("builtin")]  # this computer has its own page
        kinds = {s["name"]: s["type"] for s in states}
        ifaces = {s["name"]: {i["name"]: i for i in s.get("interfaces") or []} for s in states}
        ports = {name: [n for n, i in found.items() if i.get("state") == "up" and not NOT_A_PORT.match(n)
                        and not (kinds[name] == "firewall" and WAN.match(n))] for name, found in ifaces.items()}
        if not self.cached or now - self.cached[0] > CACHE_SECONDS:
            series = load_series(self.database, [n for n, p in ports.items() if p], now)
            self.cached = (now, (series, match_cables(series, ports, kinds), _segments(self.database)))
        series, cables, segments = self.cached[1]

        nodes: Dict[str, Dict[str, Any]] = {}
        links: List[Dict[str, Any]] = []
        placed, used = set(), set()

        def node(id_: str, **fields) -> str:
            nodes.setdefault(id_, {"id": id_, **fields})
            return id_

        def link(a: str, b: str, how: str, ends: Tuple[Optional[Endpoint], Optional[Endpoint]] = (None, None), **extra):
            links.append({"nodes": [a, b], "how": how, "ends": list(ends), **extra})
            for end in ends:
                if end:
                    used.add(tuple(end))

        for s in states:
            node(f"device:{s['name']}", kind="device", label=s["name"], device=s["name"], type=s["type"],
                 vendor=s.get("vendor"), status=s["status"], link=s.get("link"), host=s["host"])
        by_name = {s["name"]: s for s in states}
        by_host = {s["host"]: s["name"] for s in states}

        # By hand: "Device" or "Device:port" at each end.
        for entry in manual:
            ends = []
            for side in ("from", "to"):
                device, _, port = str(entry.get(side, "")).partition(":")
                ends.append((device.strip(), port.strip() or None))
            if all(d in by_name for d, _ in ends):
                (da, pa), (db, pb) = ends
                link(f"device:{da}", f"device:{db}", "config", ((da, pa) if pa else None, (db, pb) if pb else None))
                placed |= {da, db}

        # Wi-Fi: definite, from the access points' own lists. A client seen by two keeps the stronger signal.
        heard: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        for s in states:
            for client in s.get("clients") or []:
                mac = client.get("mac")
                best = heard.get(mac)
                if not best or (client.get("signal") or -999) > (best[1].get("signal") or -999):
                    heard[mac] = (s["name"], client)
        for mac, (ap, client) in sorted(heard.items()):
            device = by_host.get(client.get("ip")) or (client.get("name") if client.get("name") in by_name else None)
            wifi = {"signal": client.get("signal"), "rate": client.get("speed"), "band": client.get("band")}  # rate: Mbps
            if device and device != ap:
                if device not in placed:
                    link(f"device:{ap}", f"device:{device}", "wifi", **wifi)
                    placed.add(device)
            else:
                label = client.get("name") or client.get("kind") or client.get("ip") or mac
                link(f"device:{ap}", node(f"client:{mac}", kind="client", label=label, ip=client.get("ip"), mac=mac,
                                          maker=client.get("kind")), "wifi", **wifi)

        # Away from the Wi-Fi now (a car): where it last joined, from its own check.
        for s in states:
            joined = re.match(r"(?:Connected to|Last joined) (.+?)(?: · |$)", (s.get("facts") or {}).get("Wi-Fi", ""))
            if s["name"] not in placed and joined and kinds.get(joined.group(1)) == "accesspoint":
                link(f"device:{joined.group(1)}", f"device:{s['name']}", "wifi", away=s["status"] != "up")
                placed.add(s["name"])

        # Cables found from traffic.
        for cable in cables:
            a, b = cable["a"], cable["b"]
            if a in used or b in used:
                continue
            if kinds[a[0]] not in SWITCHES and a[0] in placed or kinds[b[0]] not in SWITCHES and b[0] in placed:
                continue
            link(f"device:{a[0]}", f"device:{b[0]}", "traffic", (a, b), match=cable["match"])
            placed |= {d for d in (a[0], b[0]) if kinds[d] not in SWITCHES}

        # Switch ports named after a device.
        for s in states:
            if s["type"] != "switch":
                continue
            for name in ports.get(s["name"], []):
                text = (ifaces[s["name"]][name].get("description") or "").strip()
                if (s["name"], name) in used or len(text) < 4 or text.lower() == name.lower():
                    continue
                named = [d for d in by_name if d != s["name"] and re.search(rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])", d, re.I)]
                if len(named) == 1 and named[0] not in placed and kinds[named[0]] not in ("switch",):
                    link(f"device:{s['name']}", f"device:{named[0]}", "description", ((s["name"], name), None))
                    if kinds[named[0]] not in SWITCHES:
                        placed.add(named[0])

        # The firewall's own interfaces: the internet, and networks nothing else explains.
        behind: Dict[str, str] = {}  # firewall interface -> the node at its far end
        # A DSL router (a FRITZ!Box) sits between the firewall's first internet port and the internet.
        router = next((s["name"] for s in states if s["type"] == "router" and s["name"] not in placed), None)
        for s in states:
            if s["type"] != "firewall":
                continue
            for name, i in ifaces[s["name"]].items():
                if i.get("state") != "up" or NOT_A_PORT.match(name):
                    continue
                if WAN.match(name):
                    node(INTERNET, kind="internet", label="Internet")
                    if router:
                        link(f"device:{s['name']}", f"device:{router}", "wan", ((s["name"], name), None))
                        link(f"device:{router}", INTERNET, "wan", ((router, "DSL"), None) if "DSL" in ifaces.get(router, {}) else (None, None))
                        placed.add(router)
                        router = None
                    else:
                        link(f"device:{s['name']}", INTERNET, "wan", ((s["name"], name), None))
                elif (s["name"], name) not in used:
                    behind[name] = node(f"network:{s['name']}:{name}", kind="network", label=name, device=s["name"])
                    link(f"device:{s['name']}", behind[name], "network", ((s["name"], name), None))
            for item in links:
                for end, other in zip(item["ends"], reversed(item["nodes"])):
                    if end and end[0] == s["name"] and end[1] not in behind:
                        behind[end[1]] = other

        # Everything else with a place in the firewall's log: on that network, port not known.
        for s in states:
            if s["name"] in placed or s["type"] in SWITCHES:
                continue
            interface = segments.get(s["host"])
            far = behind.get(interface) if interface else None
            if far and far != f"device:{s['name']}":
                hub = far if far.startswith("network:") else node(f"somewhere:{far}", kind="somewhere", label="Port not known")
                if hub != far and not any(item["nodes"] == [far, hub] for item in links):
                    link(far, hub, "somewhere")
                link(hub, f"device:{s['name']}", "somewhere")
                placed.add(s["name"])

        # Ports with something on them that isn't a known device: shown by their description.
        for s in states:
            if s["type"] != "switch":
                continue
            for name in ports.get(s["name"], []):
                if (s["name"], name) in used:
                    continue
                text = (ifaces[s["name"]][name].get("description") or "").strip()
                label = text if text and text.lower() != name.lower() else name
                link(f"device:{s['name']}", node(f"port:{s['name']}:{name}", kind="port", label=label, port=name,
                                                 device=s["name"]), "port", ((s["name"], name), None))

        # Not placed at all: kept together, linked to nothing.
        for s in states:
            device_id = f"device:{s['name']}"
            if not any(device_id in item["nodes"] for item in links):
                nodes[device_id]["unplaced"] = True

        self._orient(nodes, links)
        for item in links:
            item.update(self._stats(item, ifaces, series))
        return {"now": int(now), "nodes": list(nodes.values()), "links": links}

    @staticmethod
    def _orient(nodes: Dict[str, Dict[str, Any]], links: List[Dict[str, Any]]) -> None:
        """Each link from the end nearer the internet (or the firewall) to the other; each node gets its depth."""
        around = defaultdict(list)
        for item in links:
            a, b = item["nodes"]
            around[a].append(b)
            around[b].append(a)
        depth: Dict[str, int] = {}

        def spread(root: str, start: int) -> None:
            depth[root], queue = start, [root]
            while queue:
                here = queue.pop(0)
                for there in around[here]:
                    if there not in depth:
                        depth[there] = depth[here] + 1
                        queue.append(there)
        for root in ([INTERNET] if INTERNET in nodes else []) + sorted(n["id"] for n in nodes.values() if n.get("type") == "firewall"):
            if root not in depth:
                spread(root, 0 if root == INTERNET else 1)
        below = max(depth.values(), default=0) + 1  # anything not joined to those goes underneath
        for root in sorted(nodes):
            if root not in depth:
                spread(root, below)
        for n in nodes.values():
            n["depth"] = depth.get(n["id"], 0)
        for item in links:
            a, b = item["nodes"]
            if depth.get(b, 0) < depth.get(a, 0):
                item["nodes"], item["ends"] = [b, a], list(reversed(item["ends"]))

    @staticmethod
    def _stats(item: Dict[str, Any], ifaces, series) -> Dict[str, Any]:
        """Traffic on a link, measured at the end nearer the internet if it can be, as down (away from it) and up."""
        speeds = [ifaces[e[0]][e[1]].get("speed") for e in item["ends"] if e and e[1] in ifaces.get(e[0], {})]
        speed = min((s for s in speeds if s), default=None)
        for side, end in enumerate(item["ends"]):
            if not end or end[1] not in ifaces.get(end[0], {}):
                continue
            port = ifaces[end[0]][end[1]]
            if port.get("in") is None and port.get("out") is None:
                continue
            down_way, up_way = ("out", "in") if side == 0 else ("in", "out")
            history = {way: series.get((end[0], end[1], way)) or {} for way in ("in", "out")}
            def summary(way):
                values = list(history[way].values())
                return (sum(values) / len(values), max(values)) if values else (None, None)
            avg_down, peak_down = summary(down_way)
            avg_up, peak_up = summary(up_way)
            return {"meter": {"device": end[0], "port": end[1], "down": f"if.{end[1]}.{down_way}", "up": f"if.{end[1]}.{up_way}"},
                    "down": port.get(down_way), "up": port.get(up_way), "speed": speed,
                    "errors": port.get("errors"), "avg_down": avg_down, "avg_up": avg_up, "peak_down": peak_down, "peak_up": peak_up}
        return {"meter": None, **({"speed": speed} if speed else {})}
