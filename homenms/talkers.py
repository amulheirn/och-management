"""Top talkers and flows between interfaces, added up from FortiGate traffic logs as they arrive."""
import ipaddress
import re
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BUCKET = 300
MAX_SESSIONS = 50000
KINDS = ("client", "destination", "application")
FIELD = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S*)')


def parse_fields(line: str) -> Dict[str, str]:
    return {key: value.strip('"') for key, value in FIELD.findall(line)}


def _private(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_private
    except ValueError:
        return False


def _int(value: Optional[str]) -> int:
    return int(value) if value and value.isdigit() else 0


class Talkers:
    def __init__(self, path: Path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS talkers (device TEXT, ts INTEGER, kind TEXT, key TEXT, name TEXT,"
            " down INTEGER, up INTEGER, PRIMARY KEY (device, kind, ts, key)) WITHOUT ROWID")
        self.needs_backfill = not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'flows'").fetchone()
        # One row per pair of interfaces, whichever side opened the session: a sorts before b, and
        # ab is bytes from a to b. kind says what key is: a host on side a, one on side b, or an application.
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS flows (device TEXT, ts INTEGER, kind TEXT, a TEXT, b TEXT, key TEXT, name TEXT,"
            " ab INTEGER, ba INTEGER, PRIMARY KEY (device, kind, ts, a, b, key)) WITHOUT ROWID")
        self.pending: Dict[tuple, list] = {}
        self.pending_flows: Dict[tuple, list] = {}
        self.sessions: "OrderedDict[tuple, Tuple[int, int]]" = OrderedDict()

    def _new_bytes(self, device: str, f: Dict[str, str]) -> Tuple[int, int]:
        """Bytes (sent, received) not yet counted for this session.

        Long sessions are logged every couple of minutes with running totals and again when
        they close, so simply adding up sentbyte would count them many times over.
        """
        sent, received = _int(f.get("sentbyte")), _int(f.get("rcvdbyte"))
        key = (device, f.get("sessionid"))
        last_sent, last_received = self.sessions.pop(key, (0, 0))
        if f.get("action") in (None, "", "accept"):  # may still be open (UDP always says accept)
            self.sessions[key] = (sent, received)
            if len(self.sessions) > MAX_SESSIONS:
                self.sessions.popitem(last=False)
        if "sentdelta" in f or "rcvddelta" in f:
            return _int(f.get("sentdelta")), _int(f.get("rcvddelta"))
        if sent < last_sent or received < last_received:  # session id was reused
            return sent, received
        return sent - last_sent, received - last_received

    def backfill(self, sources: Dict[str, str]) -> None:
        """Work out flows from the logs already stored, the first time this version runs.

        sources maps log source id to device. Top talkers already counted these lines.
        """
        if not self.needs_backfill:
            return
        self.needs_backfill = False
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'logs'").fetchone():
            return
        for source, device in sources.items():
            for ts, line in self.conn.execute("SELECT ts, message FROM logs WHERE source = ? ORDER BY id", (source,)):
                self.record(device, line, ts, flows_only=True)
        self.flush()

    def _add_flow(self, device: str, bucket: int, f: Dict[str, str], application: str, sent: int, received: int) -> None:
        a, b = f.get("srcintf"), f.get("dstintf")
        if not a or not b:
            return
        # Inside hosts are keyed by address; outside ones by site name when the firewall knows it.
        near = (f["srcip"], f.get("srcname"))
        address, name = f.get("dstip", ""), f.get("hostname") or f.get("dstname")
        far = (address, name) if _private(address) else (name or address, None)
        if a == b:
            sent, received = sent + received, 0
        elif a > b:
            a, b, near, far, sent, received = b, a, far, near, received, sent
        for kind, (key, label) in (("a", near), ("b", far), ("application", (application, None))):
            row = self.pending_flows.setdefault((device, bucket, kind, a, b, key), [None, 0, 0])
            row[0] = label or row[0]
            row[1] += sent
            row[2] += received

    def record(self, device: str, line: str, now: Optional[float] = None, flows_only: bool = False) -> None:
        if "sentbyte=" not in line:
            return
        f = parse_fields(line)
        if f.get("type") != "traffic" or f.get("subtype") != "forward" or not f.get("srcip"):
            return
        sent, received = self._new_bytes(device, f)
        if not sent and not received:
            return
        bucket = int(now or time.time()) // BUCKET * BUCKET
        application = f.get("app") or f.get("service") or "unknown"
        self._add_flow(device, bucket, f, application, sent, received)
        if flows_only:
            return
        source, target = f["srcip"], f.get("dstip", "")
        inbound = f.get("srcintfrole") == "wan" or (not _private(source) and _private(target))
        if inbound:  # a port forward: the inside host is the client we care about
            client, name, peer, peer_name = target, f.get("dstname"), source, f.get("srcname")
            up, down = received, sent
        else:
            client, name, peer = source, f.get("srcname"), target
            peer_name = f.get("hostname") or f.get("dstname")
            up, down = sent, received
        for kind, key, label in (("client", client, name), ("destination", peer_name or peer, None),
                                 ("application", application, None)):
            row = self.pending.setdefault((device, bucket, kind, key), [None, 0, 0])
            row[0] = label or row[0]
            row[1] += down
            row[2] += up

    def flush(self) -> None:
        if not self.pending and not self.pending_flows:
            return
        rows, self.pending = [(*key, *value) for key, value in self.pending.items()], {}
        flows, self.pending_flows = [(*key, *value) for key, value in self.pending_flows.items()], {}
        with self.conn:
            self.conn.executemany(
                "INSERT INTO talkers (device, ts, kind, key, name, down, up) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT DO UPDATE SET down = down + excluded.down, up = up + excluded.up,"
                " name = COALESCE(excluded.name, name)", rows)
            self.conn.executemany(
                "INSERT INTO flows (device, ts, kind, a, b, key, name, ab, ba) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT DO UPDATE SET ab = ab + excluded.ab, ba = ba + excluded.ba,"
                " name = COALESCE(excluded.name, name)", flows)

    def top(self, device: str, since: int, limit: int = 10) -> Dict[str, List[Dict[str, Any]]]:
        # Own connection: called from worker threads.
        conn = sqlite3.connect(self.path)
        try:
            return {kind: [dict(zip(("key", "name", "down", "up"), row)) for row in conn.execute(
                "SELECT key, MAX(name), SUM(down), SUM(up) FROM talkers WHERE device = ? AND kind = ? AND ts >= ?"
                " GROUP BY key ORDER BY SUM(down) + SUM(up) DESC LIMIT ?", (device, kind, since, limit))]
                for kind in KINDS}
        finally:
            conn.close()

    def pairs(self, device: str, since: int) -> List[Dict[str, Any]]:
        """Bytes each way between every pair of interfaces, busiest first."""
        conn = sqlite3.connect(self.path)
        try:
            return [dict(zip(("a", "b", "ab", "ba"), row)) for row in conn.execute(
                "SELECT a, b, SUM(ab), SUM(ba) FROM flows WHERE device = ? AND kind = 'application' AND ts >= ?"
                " GROUP BY a, b ORDER BY SUM(ab) + SUM(ba) DESC", (device, since))]
        finally:
            conn.close()

    def between(self, device: str, a: str, b: Optional[str], since: int, bucket: int, limit: int = 10) -> Dict[str, Any]:
        """Who and what made up the traffic between a and b, or between a and everything else.

        In every row "sent" is bytes from a's side and "received" is bytes towards it.
        """
        args = {"device": device, "a": a, "b": b, "since": since, "bucket": bucket, "limit": limit}
        # The same flows seen from a's side, whichever way round they are stored.
        seen = ("(SELECT ts, key, name, ab AS sent, ba AS received FROM flows WHERE device = :device AND ts >= :since"
                " AND kind = '{0}' AND a = :a AND (:b IS NULL OR b = :b) UNION ALL"
                " SELECT ts, key, name, ba, ab FROM flows WHERE device = :device AND ts >= :since"
                " AND kind = '{1}' AND b = :a AND a <> b AND (:b IS NULL OR a = :b))")
        conn = sqlite3.connect(self.path)
        try:
            result = {field: [dict(zip(("key", "name", "sent", "received"), row)) for row in conn.execute(
                f"SELECT key, MAX(name), SUM(sent), SUM(received) FROM {seen.format(*kinds)}"
                " GROUP BY key ORDER BY SUM(sent) + SUM(received) DESC LIMIT :limit", args)]
                for field, kinds in (("near", "ab"), ("far", "ba"), ("application", ("application",) * 2))}
            result["series"] = [list(row) for row in conn.execute(
                "SELECT ts / :bucket * :bucket AS t, SUM(sent), SUM(received)"
                f" FROM {seen.format('application', 'application')} GROUP BY t ORDER BY t", args)]
            result["first"] = conn.execute("SELECT MIN(ts) FROM flows WHERE device = :device AND kind = 'application'"
                                           " AND ts >= :since", args).fetchone()[0]
            return result
        finally:
            conn.close()

    def prune(self, before: float) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM flows WHERE ts < ?", (before,))
            self.conn.execute("DELETE FROM talkers WHERE ts < ?", (before,))

    def close(self) -> None:
        self.conn.close()
