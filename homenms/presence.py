"""Who is on the Wi-Fi right now, from the access points' client lists and the firewall's logs.

The poller reports each access point's clients here; checks such as the car's look them up.
"""
import time
from typing import Any, Dict, List, Optional, Tuple

from .hosts import Hosts, normal


class WiFi:
    def __init__(self) -> None:
        self.lists: Dict[str, Tuple[float, int, List[Dict[str, Any]]]] = {}  # access point -> (when, poll interval, clients)
        self.hosts: Optional[Hosts] = None  # the firewall's view, set when the app starts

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
