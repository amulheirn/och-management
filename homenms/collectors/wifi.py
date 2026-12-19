"""Whether a device is on the Wi-Fi, and through which access point: where a car is parked.

A car's Wi-Fi only joins for a few minutes after it is switched on or parked, so when it isn't
on the Wi-Fi it is shown as off (asleep or out), with where and when it was last seen. That is
kept in the database so it survives restarts.
"""
import datetime as dt
import re
import sqlite3
import time
from typing import Any, Dict, Optional, Tuple

from ..config import Config, Device
from ..hosts import normal
from ..presence import WIFI
from .base import CheckResult, Collector

ONLINE = 180  # seconds since the firewall last logged it that still count as on the Wi-Fi


def when(ts: float, now: Optional[float] = None) -> str:
    """"13:32 today", "18:29 yesterday", "Mon 14 Dec, 09:10"."""
    then, today = dt.datetime.fromtimestamp(ts), dt.datetime.fromtimestamp(now or time.time()).date()
    days = (today - then.date()).days
    return f"{then:%H:%M} today" if days == 0 else f"{then:%H:%M} yesterday" if days == 1 else f"{then:%a} {then.day} {then:%b}, {then:%H:%M}"


class WifiCollector(Collector):
    def __init__(self, device: Device, options: Dict[str, Any], config: Config):
        super().__init__(device, options, config)
        digits = re.sub(r"[^0-9a-f]", "", str(options.get("mac", "")).lower())  # checked when the config was read
        self.mac = normal(":".join(digits[i:i + 2] for i in range(0, 12, 2))) or ""
        self.ap = str(options.get("ap") or "")
        self.there = str(options.get("there") or (f"Near {self.ap}" if self.ap else "At home"))
        self.elsewhere = str(options.get("elsewhere") or "At home")
        self.conn = sqlite3.connect(str(config.database), check_same_thread=False)
        self.conn.execute("CREATE TABLE IF NOT EXISTS wifi_seen (mac TEXT PRIMARY KEY, ap TEXT, seen REAL) WITHOUT ROWID")
        self.logged: Optional[float] = None  # the last firewall log line about it from before the app started
        WIFI.watch(self.mac, device.name)  # so its signal is recorded while it's connected

    def _logged_before(self) -> float:
        if self.logged is None:
            self.logged = 0.0
            try:  # LIKE ignores case, and the firewall writes MACs both ways
                row = self.conn.execute("SELECT max(ts) FROM logs WHERE message LIKE ?", (f"%mac=\"{self.mac}\"%",)).fetchone()
                self.logged = float(row[0] or 0)
            except sqlite3.Error:  # no logs table yet
                pass
        return self.logged

    def _last(self) -> Tuple[Optional[str], float]:
        row = self.conn.execute("SELECT ap, seen FROM wifi_seen WHERE mac = ?", (self.mac,)).fetchone()
        return (row[0], row[1]) if row else (None, 0.0)

    def place(self, ap: Optional[str]) -> Optional[str]:
        return None if ap is None else self.there if ap == self.ap else self.elsewhere

    async def poll(self) -> CheckResult:
        now = time.time()
        found = WIFI.find(self.mac, now)
        if found:
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO wifi_seen (mac, ap, seen) VALUES (?, ?, ?)", (self.mac, found[0], now))
        ap, ap_seen = self._last()
        firewall = max(WIFI.firewall_seen(self.mac) or 0.0, self._logged_before())
        seen = max(ap_seen, firewall)
        online = bool(found) or (firewall and now - firewall <= ONLINE)
        facts = {"Parked": self.place(ap) or "Not known yet"}
        if found:
            client = found[1]
            signal = f"{client['signal']} dBm" if client.get("signal") is not None else None
            facts["Wi-Fi"] = " · ".join(filter(None, (f"Connected to {found[0]}", client.get("band"), signal)))
        elif ap:
            facts["Wi-Fi"] = f"Last joined {ap}"
        elif not online:
            facts["Wi-Fi"] = "Where it parks shows once it joins an access point"
        if seen:
            facts["Last seen"] = "Now" if online else when(seen, now)
        return CheckResult(ok=True, asleep=not online, facts=facts)

    def close(self) -> None:
        self.conn.close()
