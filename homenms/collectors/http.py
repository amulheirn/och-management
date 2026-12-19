"""Web pages: does the address answer, how quickly, and does its certificate have long left.

Fetches the page the way a browser would (without running anything on it) and doesn't follow
redirects: a redirect is an answer, so it counts as up. That matters for pages behind a sign-in,
such as Cloudflare Access, which send you to a login page. Set expect: 200 to require the page
itself. Also keeps the site's favicon, fetched once a day, for the Websites page.
"""
import asyncio
import datetime as dt
import html.parser
import http.client
import socket
import sqlite3
import ssl
import time
import urllib.parse
from typing import Any, Dict, Optional, Tuple

from ..config import Config, Device
from .base import Alert, CheckResult, Collector, Metric

TIMEOUT = 10
AGENT = "HomeNMS website check"
PAGE_LIMIT = 512 * 1024     # read this much of a page, to find its icon
ICON_LIMIT = 200 * 1024
ICON_LIFE = 86400
CERT_WARN_DAYS = 14


class IconFinder(html.parser.HTMLParser):
    """The best <link rel="icon"> in a page: SVG or the largest size given."""

    def __init__(self) -> None:
        super().__init__()
        self.best: Optional[Tuple[int, str]] = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        a = {k: v or "" for k, v in attrs}
        rel = a.get("rel", "").lower().split()
        if tag != "link" or not a.get("href") or not ({"icon", "apple-touch-icon"} & set(rel)):
            return
        sizes = [int(s.split("x")[0]) for s in a.get("sizes", "").lower().split() if s.split("x")[0].isdigit()]
        score = 1000 if a.get("type") == "image/svg+xml" or a["href"].lower().endswith(".svg") else max(sizes or [16])
        score -= 1 if "apple-touch-icon" in rel else 0  # prefer the page's own icon at the same size
        if self.best is None or score > self.best[0]:
            self.best = (score, a["href"])


def fetch(url: str, limit: int) -> Tuple[int, Dict[str, str], bytes, Optional[dict], float]:
    """(status, headers, start of the body, certificate, seconds until the headers came). Runs on a worker thread."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not a web address: {url}")
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if parts.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=TIMEOUT,
                                                                        context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=TIMEOUT)
    try:
        started = time.monotonic()
        conn.request("GET", path, headers={"User-Agent": AGENT, "Accept": "text/html,image/*;q=0.9,*/*;q=0.8",
                                           "Accept-Encoding": "identity"})
        response = conn.getresponse()
        took = time.monotonic() - started
        cert = conn.sock.getpeercert() if parts.scheme == "https" and conn.sock else None
        body = response.read(limit)
        return response.status, {k.lower(): v for k, v in response.getheaders()}, body, cert, took
    finally:
        conn.close()


def describe(exc: Exception) -> str:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"certificate problem: {exc.verify_message}"
    if isinstance(exc, socket.gaierror):
        return "the name doesn't resolve"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"no answer within {TIMEOUT} seconds"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    return str(exc) or type(exc).__name__


def icon_type(data: bytes) -> Optional[str]:
    """What an icon is, judged by its contents. Anything else is refused."""
    for start, kind in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
                        (b"\x00\x00\x01\x00", "image/x-icon")):
        if data.startswith(start):
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    head = data[:2000].decode("utf-8", "ignore").lstrip("﻿ \r\n\t").lower()
    return "image/svg+xml" if head.startswith(("<svg", "<?xml", "<!--")) and "<svg" in head else None


class Icons:
    """Favicons, kept in the database."""

    def __init__(self, database: Any):
        self.conn = sqlite3.connect(str(database), check_same_thread=False)
        self.conn.execute("CREATE TABLE IF NOT EXISTS favicons (device TEXT PRIMARY KEY, type TEXT, data BLOB, fetched REAL) WITHOUT ROWID")

    def get(self, device: str) -> Optional[Tuple[str, bytes, float]]:
        row = self.conn.execute("SELECT type, data, fetched FROM favicons WHERE device = ?", (device,)).fetchone()
        return (row[0], row[1], row[2]) if row else None

    def put(self, device: str, kind: Optional[str], data: bytes) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO favicons (device, type, data, fetched) VALUES (?, ?, ?, ?)",
                              (device, kind, data, time.time()))

    def close(self) -> None:
        self.conn.close()


class HttpCollector(Collector):
    def __init__(self, device: Device, options: Dict[str, Any], config: Config):
        super().__init__(device, options, config)
        self.url = str(options.get("url") or f"https://{device.host}/")
        self.expect = options.get("expect")
        self.icons = Icons(config.database)
        self.through: Optional[str] = None  # Cloudflare, when its servers answered last time

    async def poll(self) -> CheckResult:
        try:
            status, headers, body, cert, took = await asyncio.to_thread(fetch, self.url, PAGE_LIMIT)
        except Exception as exc:  # noqa: BLE001 - every failure means the same thing: not up
            return CheckResult(ok=False, error=describe(exc), facts={"Through": self.through} if self.through else {})
        result = CheckResult(ok=True, metrics=[Metric("http.latency", "Response time", round(took * 1000, 1), "ms")])
        result.facts["Address"] = self.url.split("://", 1)[-1].rstrip("/")
        result.facts["Answer"] = f"{status} {http.client.responses.get(status, '')}".strip()
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            target = urllib.parse.urlsplit(urllib.parse.urljoin(self.url, headers["location"]))
            same = target.netloc == urllib.parse.urlsplit(self.url).netloc
            result.facts["Sends you to"] = (target.path if same else f"{target.hostname}{target.path}")[:100] or "/"
        if headers.get("server"):
            result.facts["Server"] = headers["server"][:60]
        # Cloudflare's servers stamp every answer they pass on with a CF-Ray: the site is behind its proxy.
        self.through = "Cloudflare" if "cf-ray" in headers or headers.get("server", "").lower() == "cloudflare" else None
        if self.through:
            result.facts["Through"] = self.through
        wanted = int(self.expect) if self.expect else None
        if (wanted and status != wanted) or (not wanted and status >= 400):
            error = f"answered {result.facts['Answer']}" + (f", not {wanted}" if wanted else "")
            if headers.get("cf-mitigated", "").lower() == "challenge":
                # Cloudflare wants to run a script first: a browser passes, a check like this one can't.
                error = "stopped by Cloudflare's bot check"
                result.facts["Blocked by"] = "Cloudflare bot check (allow this check in Cloudflare)"
            return CheckResult(ok=False, error=error, metrics=result.metrics, facts=result.facts)
        if cert and cert.get("notAfter"):
            ends = dt.datetime.utcfromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]))
            days = (ends - dt.datetime.utcnow()).days
            result.facts["Certificate"] = f"Valid until {ends:%d %b %Y} ({days} days)"
            result.metrics.append(Metric("http.cert_days", "Certificate days left", float(days), "days"))
            if days < CERT_WARN_DAYS:
                result.alerts.append(Alert(f"The certificate runs out in {days} days"))
        await self._icon(status, headers, body)
        return result

    async def _icon(self, status: int, headers: Dict[str, str], body: bytes) -> None:
        kept = self.icons.get(self.device.name)
        if kept and time.time() - kept[2] < (ICON_LIFE if kept[0] else 3600):  # none found last time: try again sooner
            return
        where = self.url
        if status >= 300:  # a redirect, perhaps to a sign-in page: use the icon on the site's own home page
            where = urllib.parse.urljoin(self.url, "/")
            try:
                status, headers, body, _, _ = await asyncio.to_thread(fetch, where, PAGE_LIMIT)
            except Exception:  # noqa: BLE001
                status = 0
        candidates = []
        if status < 300 and "html" in headers.get("content-type", ""):
            finder = IconFinder()
            try:
                finder.feed(body.decode(errors="replace"))
            except Exception:  # noqa: BLE001 - a page too broken to read just has no icon link
                pass
            if finder.best:
                candidates.append(urllib.parse.urljoin(where, finder.best[1]))
        candidates.append(urllib.parse.urljoin(where, "/favicon.ico"))
        for url in candidates:
            for _ in range(3):  # follow a couple of redirects
                try:
                    code, got, data, _, _ = await asyncio.to_thread(fetch, url, ICON_LIMIT + 1)
                except Exception:  # noqa: BLE001
                    break
                if code in (301, 302, 303, 307, 308) and got.get("location"):
                    url = urllib.parse.urljoin(url, got["location"])
                    continue
                if code == 200 and len(data) <= ICON_LIMIT and icon_type(data):
                    self.icons.put(self.device.name, icon_type(data), data)
                    return
                break
        self.icons.put(self.device.name, None, b"")  # none found: try again tomorrow

    def close(self) -> None:
        self.icons.close()
