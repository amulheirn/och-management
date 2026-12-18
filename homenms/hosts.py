"""Who is behind a hardware (MAC) address: learned from FortiGate logs and this machine's ARP table."""
import asyncio
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .talkers import _private, parse_fields

MAC = re.compile(r"^(?:[0-9a-f]{1,2}:){5}[0-9a-f]{1,2}$")
ARP_LINE = re.compile(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]{11,17}) ")
NAME_LIFE = 7 * 86400


def normal(mac: str) -> Optional[str]:
    mac = mac.strip().lower()
    if not MAC.match(mac):
        return None
    mac = ":".join(part.zfill(2) for part in mac.split(":"))  # macOS drops leading zeros
    return None if mac in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00") else mac


async def arp_table() -> List[Tuple[str, str]]:
    """(address, MAC) pairs this machine has talked to lately."""
    if sys.platform == "linux":
        rows = [line.split() for line in Path("/proc/net/arp").read_text().splitlines()[1:]]
        return [(row[0], row[3]) for row in rows if len(row) > 3]
    process = await asyncio.create_subprocess_exec(
        "/usr/sbin/arp", "-an", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    output, _ = await process.communicate()
    return ARP_LINE.findall(output.decode("ascii", "replace"))


class Hosts:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.needs_backfill = not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'hosts'").fetchone()
        self.conn.execute("CREATE TABLE IF NOT EXISTS hosts (mac TEXT PRIMARY KEY, ip TEXT, name TEXT, kind TEXT,"
                          " seen REAL, name_seen REAL) WITHOUT ROWID")
        self.known: Dict[str, Dict[str, Any]] = {
            row[0]: dict(zip(("ip", "name", "kind", "seen", "name_seen"), row[1:]))
            for row in self.conn.execute("SELECT mac, ip, name, kind, seen, name_seen FROM hosts")}
        self.changed = set()
        self.logged: Dict[str, float] = {}  # when the firewall last logged each (not the ARP table, which lingers)

    def learn(self, mac: str, ip: Optional[str], name: Optional[str] = None, kind: Optional[str] = None,
              now: Optional[float] = None) -> None:
        mac, now = normal(mac), now or time.time()
        if not mac:
            return
        host = self.known.setdefault(mac, {"ip": None, "name": None, "kind": None, "seen": 0, "name_seen": 0})
        host.update(ip=ip or host["ip"], kind=kind or host["kind"], seen=now)
        if name and name != "N/A":
            # A host can go by several names at once, some of them random identifiers. Settle on one, the way
            # top talkers does (last in the alphabet), until it hasn't been used for a while.
            if name >= (host["name"] or "") or host["name_seen"] < now - NAME_LIFE:
                host.update(name=name, name_seen=now)
        self.changed.add(mac)

    def learn_line(self, line: str, now: Optional[float] = None) -> None:
        """Pick up names from a FortiGate log line."""
        if "mac=" not in line or not line.startswith("date="):
            return
        f = parse_fields(line)
        for side in ("src", "dst", ""):
            if f.get(f"{side}mac") and (side != "dst" or f.get("dstintfrole") != "wan"):
                mac = normal(f[f"{side}mac"])
                if mac:
                    self.logged[mac] = now or time.time()
        if f.get("type") == "traffic":
            kind = " ".join(dict.fromkeys(v for v in (f.get("srchwvendor"), f.get("srcfamily")) if v)) or None
            for side, about in (("src", kind), ("dst", None)):
                # Beyond a WAN port, the hardware address is only the next router's.
                if f.get(f"{side}mac") and f.get(f"{side}intfrole") != "wan" and _private(f.get(f"{side}ip", "")):
                    self.learn(f[f"{side}mac"], f[f"{side}ip"], f.get(f"{side}name"), about, now)
        elif f.get("mac") and f.get("ip"):  # DHCP
            self.learn(f["mac"], f["ip"], f.get("hostname"), None, now)

    def backfill(self, sources: Iterable[str]) -> None:
        """Learn from the logs already stored, the first time this version runs."""
        if self.needs_backfill and self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'logs'").fetchone():
            for source in sources:
                for ts, line in self.conn.execute("SELECT ts, message FROM logs WHERE source = ? ORDER BY id", (source,)):
                    self.learn_line(line, ts)
            self.flush()
        self.needs_backfill = False

    def describe(self, mac: str) -> Dict[str, Optional[str]]:
        host = self.known.get(normal(mac) or "", {})
        return {field: host.get(field) for field in ("ip", "name", "kind")}

    def flush(self) -> None:
        if not self.changed:
            return
        changed, self.changed = self.changed, set()
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO hosts (mac, ip, name, kind, seen, name_seen) VALUES (?, ?, ?, ?, ?, ?)", [
                (mac, *(self.known[mac][k] for k in ("ip", "name", "kind", "seen", "name_seen"))) for mac in changed])

    def prune(self, before: float) -> None:
        self.known = {mac: host for mac, host in self.known.items() if host["seen"] >= before}
        self.changed &= set(self.known)
        with self.conn:
            self.conn.execute("DELETE FROM hosts WHERE seen < ?", (before,))

    def close(self) -> None:
        self.conn.close()
