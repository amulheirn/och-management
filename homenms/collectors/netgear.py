"""Netgear "Plus" switches (GS908E and similar), over NSDP, the protocol Netgear's own discovery tool uses.

These have no SNMP. NSDP needs no password to read, and this only ever sends read requests. The GS908E gives
its name, model and firmware this way but not its port status or traffic. Those come from its web pages, if
the check has a credential: log in, read two pages, log out. Nothing on the switch is ever changed.
"""
import asyncio
import hashlib
import html
import http.client
import http.cookiejar
import random
import re
import struct
import time
import urllib.parse
import urllib.request
from itertools import zip_longest
from typing import Any, Dict, List, Optional, Tuple

from .base import Alert, CheckResult, Collector, Metric

PORT, REPLY_PORT = 63322, 63321  # switches only answer requests sent from the second
SENDER = bytes.fromhex("020000000001")  # a made-up hardware address: it can't be blank, but isn't checked
READ, READ_REPLY = 1, 2
MODEL, NAME, FIRMWARE, END = 0x0001, 0x0003, 0x000D, 0xFFFF
HEADER = struct.Struct(">BBHI6s6sHH4sI")
TRIES, TIMEOUT = 3, 2
WEB_TIMEOUT = 10
COUNTER = 2**32  # the byte counters start again at zero after this


def request(sequence: int) -> bytes:
    items = b"".join(struct.pack(">HH", item, 0) for item in (MODEL, NAME, FIRMWARE, END))
    return HEADER.pack(1, READ, 0, 0, SENDER, bytes(6), 0, sequence, b"NSDP", 0) + items


def parse(data: bytes, sequence: int) -> Dict[int, str]:
    """The values in a reply; empty if it isn't the reply to this request."""
    if len(data) < HEADER.size:
        return {}
    fields = HEADER.unpack_from(data)
    if fields[1] != READ_REPLY or fields[7] != sequence or fields[8] != b"NSDP":
        return {}
    values, at = {}, HEADER.size
    while at + 4 <= len(data):
        item, length = struct.unpack_from(">HH", data, at)
        if item == END:
            break
        raw = data[at + 4:at + 4 + length].split(b"\0")[0].decode("utf-8", "replace")
        values[item] = "".join(c for c in raw if c.isprintable()).strip()
        at += 4 + length
    return values


class Reply(asyncio.DatagramProtocol):
    def __init__(self, sequence: int):
        self.sequence = sequence
        self.values: asyncio.Future = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        values = parse(data, self.sequence)
        if values and not self.values.done():
            self.values.set_result(values)

    def error_received(self, exc):
        if not self.values.done():
            self.values.set_exception(exc)


class WebError(Exception):
    pass


class WrongPassword(WebError):
    pass


def scramble(password: str, rand: str) -> str:
    """What the login page sends: the MD5 of the password and its random number, interleaved."""
    return hashlib.md5("".join(a + b for a, b in zip_longest(password, rand, fillvalue="")).encode()).hexdigest()


def read_pages(base: str, password: str) -> Tuple[str, str]:
    """The dashboard and port statistics pages. Blocking."""
    jar = http.cookiejar.CookieJar()
    web = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))

    def fetch(page: str, data: Optional[bytes] = None) -> str:
        with web.open(f"{base}/{page}", data, WEB_TIMEOUT) as reply:
            return reply.read(1_000_000).decode("utf-8", "replace")

    rand = re.search(r"""id=['"]rand['"] value=['"](\d+)""", fetch("login.cgi"))
    if not rand:
        raise WebError("this switch's login page isn't one this app knows")
    reply = fetch("login.cgi", urllib.parse.urlencode({"password": scramble(password, rand.group(1))}).encode())
    if not len(jar):
        if "maximum number of sessions" in reply:
            raise WebError("too many people are logged in to the switch")
        if "password" in reply.lower():
            raise WrongPassword("the switch rejected the password")
        raise WebError("couldn't log in to the switch")
    try:
        return fetch("dashboard.cgi"), fetch("portStatistics.cgi")
    finally:
        try:
            fetch("logout.cgi", b"")  # it only allows a few logins at a time
        except OSError:
            pass


def parse_ports(dashboard: str, statistics: str) -> List[Dict[str, Any]]:
    counts = {int(n): tuple(map(int, rest)) for n, *rest in re.findall(
        r"<li><span>(\d+)</span><span>(\d+)</span><span>(\d+)</span><span>(\d+)</span></li>", statistics)}
    ports = []
    for block in re.split(r'<li class="list_item index_li">', dashboard)[1:]:
        values = dict(re.findall(r'<input type="hidden"[^>]*?\bclass="(\w+)" value="([^"]*)"', block))
        state = re.search(r'<span class="">\s*([^<]*?)\s*</span>', block)
        if not values.get("port", "").isdigit() or not state:
            continue
        number, speed = int(values["port"]), re.match(r"(\d+)M", values.get("LinkedSpeed", ""))
        received, sent, errors = counts.get(number, (None, None, None))
        ports.append({"number": number, "name": html.unescape(values.get("portName", "")).strip(), "state": state.group(1).upper(),
                      "speed": int(speed.group(1)) * 1e6 if speed else None, "in": received, "out": sent, "errors": errors})
    return ports


class NetgearCollector(Collector):
    def __init__(self, device, options, config):
        super().__init__(device, options, config)
        credential = config.credentials.get(options.get("credential")) if config else None
        self.password = str(credential["password"]) if credential else None
        self.rejected = False
        self.last: Dict[str, int] = {}
        self.last_time = 0.0
        self.traffic_interface = options.get("traffic_interface")

    async def poll(self) -> CheckResult:
        result = await self._discover()
        if result.ok and self.password:
            try:
                await self._ports(result)
            except WebError as exc:
                result.alerts.append(Alert(f"No port data: {exc}"))
            except (OSError, http.client.HTTPException) as exc:
                result.alerts.append(Alert(f"No port data: the switch's web page didn't answer ({exc})"))
        return result

    async def _ports(self, result: CheckResult) -> None:
        if self.rejected:  # trying again every minute could lock the user out
            raise WrongPassword("the switch rejected the password. Save it again on the Admin page to retry")
        base = f"http://{self.device.host}:{int(self.options.get('web_port', 80))}"
        try:
            pages = await asyncio.get_running_loop().run_in_executor(None, read_pages, base, self.password)
        except WrongPassword:
            self.rejected = True
            raise
        ports = parse_ports(*pages)
        if not ports:
            raise WebError("the switch's pages aren't laid out as expected")
        rates = self.rates(ports, time.monotonic())
        for port in ports:
            name, state = f"Port {port['number']}", port["state"]
            row = {"name": name, "description": port["name"] or name, "enabled": "DISABLE" not in state,
                   "state": {"UP": "up", "AVAILABLE": "down"}.get(state, state.lower()),
                   "speed": port["speed"], "errors": port["errors"]}
            for way in ("in", "out"):
                row[way] = rates.get(f"{name}.{way}")
                if row[way] is not None and state == "UP":
                    result.metrics.append(Metric(f"if.{name}.{way}", f"{name} {way}", row[way], "bps", "interface"))
            result.interfaces.append(row)
        if self.traffic_interface is None and rates:
            # Pick once and stick with it, so a graph doesn't jump between ports.
            self.traffic_interface = max(rates, key=rates.get).rsplit(".", 1)[0]
        result.traffic_interface = self.traffic_interface

    def rates(self, ports: List[Dict[str, Any]], now: float) -> Dict[str, float]:
        """Bits per second since the last poll."""
        counts = {f"Port {p['number']}.{way}": p[way] for p in ports for way in ("in", "out") if p[way] is not None}
        speeds = {f"Port {p['number']}.{way}": p["speed"] or 0 for p in ports for way in ("in", "out")}
        before, elapsed, self.last, self.last_time = self.last, now - self.last_time, counts, now
        moved = [k for k in counts if k in before and counts[k] != before[k]]
        # A lower count means the counter wrapped, unless they're all lower: then they were cleared, or it restarted.
        if elapsed <= 0 or (len(moved) > 1 and all(counts[k] < before[k] for k in moved)):
            return {}
        rates = {k: (n - before[k]) % COUNTER * 8 / elapsed for k, n in counts.items() if k in before}
        return {k: rate for k, rate in rates.items() if rate <= speeds[k] * 1.1}  # faster than the cable is a misreading

    async def _discover(self) -> CheckResult:
        sequence = random.randrange(1, 0xFFFF)
        address = (self.device.host, int(self.options.get("port", PORT)))
        transport = None
        try:
            transport, reply = await asyncio.get_running_loop().create_datagram_endpoint(
                # reuse_port: switches are polled at the same time, each on its own connected socket.
                lambda: Reply(sequence), local_addr=("0.0.0.0", REPLY_PORT), remote_addr=address, reuse_port=True)
            for _ in range(TRIES):
                transport.sendto(request(sequence))
                done, _ = await asyncio.wait([reply.values], timeout=TIMEOUT)
                if done:
                    values = reply.values.result()
                    break
            else:
                return CheckResult(ok=False, error="no reply to Netgear discovery")
        except OSError as exc:
            return CheckResult(ok=False, error=str(exc))
        finally:
            if transport:
                transport.close()
        labels = (("Model", MODEL), ("Name on the switch", NAME), ("Firmware", FIRMWARE))
        return CheckResult(ok=True, vendor="netgear", facts={label: values[i] for label, i in labels if values.get(i)})
