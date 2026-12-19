"""Who is on the Wi-Fi right now, from the access points' client lists and the firewall's logs.

The poller reports each access point's clients here; checks such as the car's look them up.
Devices being watched (cars) have their signal strength recorded, every few seconds while they're
connected, so a visit's signal can be seen fading as a car drives away, or holding steady as it
goes to sleep on the drive.
"""
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from .hosts import Hosts, normal


class WiFi:
    def __init__(self) -> None:
        self.lists: Dict[str, Tuple[float, int, List[Dict[str, Any]]]] = {}  # access point -> (when, poll interval, clients)
        self.hosts: Optional[Hosts] = None  # the firewall's view, set when the app starts
        self.watched: Dict[str, str] = {}  # MAC -> the device it is (a car), whose signal is recorded

    def watch(self, mac: str, device: str) -> None:
        mac = normal(mac.replace("-", ":"))
        if mac:
            self.watched[mac] = device

    def signals(self, clients: List[Dict[str, Any]]) -> Dict[str, float]:
        """Watched device -> its signal (dBm), for those among these clients."""
        found = {}
        for client in clients:
            device = self.watched.get(normal(client.get("mac", "")) or "")
            if device and client.get("signal") is not None:
                found[device] = float(client["signal"])
        return found

    def report(self, ap: str, clients: List[Dict[str, Any]], interval: int, now: Optional[float] = None) -> None:
        self.lists[ap] = (now or time.time(), interval, clients)

    def forget(self, keep: List[str]) -> None:
        self.lists = {ap: v for ap, v in self.lists.items() if ap in keep}

    def find(self, mac: str, now: Optional[float] = None) -> Optional[Tuple[str, Dict[str, Any]]]:
        """(access point, client) for a device on the Wi-Fi now. Lists older than two polls don't count."""
        mac, now = normal(mac), now or time.time()
        for ap, (when, interval, clients) in self.lists.items():
            if now - when <= 2 * interval + 30:
                for client in clients:
                    if normal(client.get("mac", "")) == mac:
                        return ap, client
        return None

    def firewall_seen(self, mac: str) -> Optional[float]:
        """When the firewall last logged the device (DHCP or traffic) since the app started."""
        return self.hosts.logged.get(normal(mac) or "") if self.hosts else None


WIFI = WiFi()

VISIT_GAP = 150  # seconds without a reading that end a visit (readings are 10 to 60 seconds apart)


def visits(conn: sqlite3.Connection, device: str, since: int, limit: int = 8) -> List[Dict[str, Any]]:
    """A watched device's recent spells on the Wi-Fi, newest first, each with its signal readings."""
    spells: List[List[List[float]]] = []
    for ts, value in conn.execute("SELECT ts, value FROM samples WHERE device = ? AND metric = 'signal' AND ts >= ? ORDER BY ts",
                                  (device, since)):
        if not spells or ts - spells[-1][-1][0] > VISIT_GAP:
            spells.append([])
        spells[-1].append([ts, value])
    return [{"start": points[0][0], "end": points[-1][0], "first": points[0][1], "last": points[-1][1],
             "strongest": max(p[1] for p in points), "weakest": min(p[1] for p in points), "points": points}
            for points in reversed(spells[-limit:])]
