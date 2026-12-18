"""What public addresses are: a name from reverse DNS, and from whois the company running the network.

Looked up in the background and remembered for a while.
"""
import ipaddress
import logging
import queue
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# Team Cymru's whois service covers every registry and answers with the network's operator in one line.
WHOIS = ("whois.cymru.com", 43)
COMPANY = re.compile(r"(?:,? (?:inc|llc|ltd|limited|corporation|corp|co|gmbh|ag|se|sa|ab|bv|plc|b\.v|s\.a)\.?)+$", re.I)
# Networks that belong to VPN services. The config's "vpn" list adds to these.
VPNS = ("cato networks", "zscaler", "netskope", "tailscale", "nordvpn", "mullvad", "expressvpn")
FOUND_LIFE, MISSING_LIFE = 86400, 3600
MOST, WORKERS = 5000, 4
NAME = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)+$")


def lookup(address: str) -> Optional[str]:
    try:
        name = socket.gethostbyaddr(address)[0].rstrip(".")
    except OSError:
        return None
    # Whoever owns the address chooses this text, so only accept what looks like a host name.
    return name if len(name) <= 253 and NAME.match(name) and not name.endswith(".arpa") else None


def parse_owner(reply: str) -> Optional[str]:
    """The company in "13150 | 85.255.17.62 | ... | CATON - CATO NETWORKS LTD, IL": Cato Networks."""
    fields = [part.strip() for part in (reply.strip().splitlines() or [""])[-1].split("|")]
    if len(fields) != 7 or not fields[0].split(" ")[0].isdigit():
        return None
    name = re.sub(r", [A-Z]{2}$", "", fields[6])
    name = COMPANY.sub("", name.split(" - ", 1)[-1]).strip(" ,")
    name = "".join(c for c in name if c.isprintable())[:60]
    return (name.title() if name.isupper() and " " in name else name) or None


def whois(address: str) -> Optional[str]:
    try:
        with socket.create_connection(WHOIS, 10) as conn:
            conn.sendall(f" -v {address}\r\n".encode())
            reply = b""
            while len(reply) < 10000:
                part = conn.recv(4096)
                if not part:
                    break
                reply += part
    except OSError:
        return None
    return parse_owner(reply.decode("utf-8", "replace"))


def is_vpn(address: str, owner: Optional[str], extra: List[str]) -> bool:
    if any(word.lower() in (owner or "").lower() for word in (*VPNS, *extra)):
        return True
    for word in extra:
        try:
            if ipaddress.ip_address(address) in ipaddress.ip_network(word, strict=False):
                return True
        except ValueError:
            pass
    return False


def is_public(text: str) -> bool:
    try:
        return ipaddress.ip_address(text).is_global
    except ValueError:
        return False


class Names:
    def __init__(self, find: Callable[[str], Optional[str]] = lookup):
        self.find = find
        self.known: Dict[str, Tuple[Optional[str], float]] = {}  # address: name, when to look again
        self.wanted: "queue.Queue[str]" = queue.Queue()
        self.waiting = set()
        self.lock = threading.Lock()
        self.started = False

    def get(self, address: str) -> Optional[str]:
        """The name if it's known by now. Never waits: an unknown one is looked up for next time."""
        if not is_public(address):
            return None
        with self.lock:
            name, expires = self.known.get(address, (None, 0))
            if expires < time.monotonic() and address not in self.waiting:
                self.waiting.add(address)
                self.wanted.put(address)
                if not self.started:
                    self.started = True
                    for _ in range(WORKERS):  # daemons, so a slow DNS server can't hold up quitting
                        threading.Thread(target=self._work, daemon=True).start()
        return name

    def _work(self) -> None:
        while True:
            address = self.wanted.get()
            name = None
            try:
                name = self.find(address)
            except Exception:
                log.exception("looking up %s failed", address)
            finally:
                with self.lock:
                    self.waiting.discard(address)
                    while len(self.known) >= MOST:
                        self.known.pop(next(iter(self.known)))
                    self.known[address] = (name, time.monotonic() + (FOUND_LIFE if name else MISSING_LIFE))


class Addresses:
    def __init__(self, names: Optional[Names] = None, owners: Optional[Names] = None):
        self.names, self.owners = names or Names(), owners or Names(whois)

    def label(self, rows: List[Dict[str, Any]], vpn: List[str]) -> List[Dict[str, Any]]:
        result = []
        for row in rows:
            owner = self.owners.get(row["key"])
            result.append({**row, "name": row["name"] or self.names.get(row["key"]), "owner": owner, "vpn": is_vpn(row["key"], owner, vpn)})
        return result
