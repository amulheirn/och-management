"""Visitor figures for your own domains, from Cloudflare's analytics.

Reads Cloudflare's GraphQL Analytics API every few minutes, read-only. It uses the httpRequestsAdaptiveGroups and
firewallEventsAdaptive datasets, which every plan has, with a month of history. Each hour's figures are kept in the
database like any other reading, so the graphs go back as far as the rest of the history. The last day's top pages,
countries, answers and security events are kept in memory.

It needs an API token with Zone · Analytics · Read for the domains, and Zone · Zone · Read to find each domain from its
name. Without that second permission, give the zone ID instead. The older Global API Key works too, with the
account's email address. The token is sent to Cloudflare's API and nowhere else, and is never shown or logged.
"""
import asyncio
import datetime as dt
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .config import CloudflareSettings
from .db import Store

log = logging.getLogger(__name__)

API = "https://api.cloudflare.com/client/v4"
EVERY = 300            # seconds between reads of the hourly figures
LISTS_EVERY = 900      # and of the top pages, countries, answers and security events
LIMITS_EVERY = 6 * 3600
TIMEOUT = 20
LARGEST = 5_000_000    # bytes: a bigger answer isn't read
HOUR, DAY = 3600, 86400
CACHED = ("hit", "stale", "updating", "revalidated")  # answered by Cloudflare without asking the site
METRICS = ("requests", "visits", "bytes", "cached", "errors")
TOP = 8
SECURITY_LIMIT = 1000
ZONE_ID = re.compile(r"^[0-9a-f]{32}$")
NEEDS_ANALYTICS = "the token needs Zone · Analytics · Read for this domain"
NEEDS_ZONE = ("to find the domain the token needs Zone · Zone · Read, or give its zone ID "
              "(on the domain's Overview page in Cloudflare)")
SOURCES = {  # what stopped a request, in words
    "securitylevel": "Security level", "bic": "Browser integrity check", "waf": "WAF", "firewallmanaged": "Managed rules",
    "firewallcustom": "Your custom rules", "firewallrules": "Firewall rules", "ratelimit": "Rate limiting",
    "botfight": "Bot fight mode", "botmanagement": "Bot management", "hot": "Hotlink protection",
    "uablock": "User agent blocking", "l7ddos": "DDoS protection", "ip": "IP access rules", "iprange": "IP access rules",
    "asn": "IP access rules", "country": "IP access rules", "zonelockdown": "Zone lockdown",
    "validation": "Bad request", "apishield": "API shield", "sanitycheck": "Sanity check", "dlp": "Data loss prevention",
}


def device_name(domain: str) -> str:
    """Where a domain's hourly figures are kept in the samples table."""
    return f"cloudflare:{domain}"


class CloudflareError(Exception):
    """What went wrong, in words fit to show: never the token."""


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(text: str) -> int:
    return int(dt.datetime.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp())


def action_word(action: str) -> str:
    a = (action or "").lower()
    if "solved" in a or "bypass" in a or a == "allow":
        return "Let through"
    if "block" in a or a in ("drop", "connection_close", "force_connection_close"):
        return "Blocked"
    if "challenge" in a:
        return "Challenged"
    return {"log": "Logged", "skip": "Skipped"}.get(a, action or "?")


def explain(answer: Any, status: Optional[int] = None) -> str:
    """Cloudflare's own error messages, joined up."""
    errors = answer.get("errors") if isinstance(answer, dict) else None
    messages = [str(e.get("message") if isinstance(e, dict) else e) for e in errors or []]
    text = "; ".join(dict.fromkeys(m.strip() for m in messages if m and m.strip()))[:300]
    return text or (f"Cloudflare said {status}" if status else "Cloudflare sent an answer that couldn't be read")


def _filter(start: float, end: float, **extra: Any) -> str:
    """A GraphQL filter: times in UTC, and only requests from visitors (not Cloudflare's own Workers)."""
    parts = {"datetime_geq": iso(start), "datetime_lt": iso(end), **extra}
    return "{" + ", ".join(f"{k}: {json.dumps(v)}" for k, v in parts.items()) + "}"


class Client:
    """Cloudflare's API. Blocking: used from a worker thread."""

    def __init__(self, settings: CloudflareSettings, api: str = API):
        self.settings, self.api = settings, api

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "homenms"}
        if self.settings.email:  # the Global API Key
            headers.update({"X-Auth-Email": self.settings.email, "X-Auth-Key": self.settings.token})
        else:
            headers["Authorization"] = f"Bearer {self.settings.token}"
        return headers

    def call(self, path: str, body: Optional[Dict[str, Any]] = None, hint: str = "") -> Dict[str, Any]:
        request = urllib.request.Request(self.api + path, headers=self._headers(), method="GET" if body is None else "POST",
                                         data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT, context=ssl.create_default_context()) as response:
                answer = json.loads(response.read(LARGEST))
        except urllib.error.HTTPError as exc:
            try:
                answer = json.loads(exc.read(65536))
            except ValueError:
                answer = None
            text = explain(answer, exc.code)
            if exc.code in (401, 403):
                text = f"{text}: {hint or 'check the API token'}"
            raise CloudflareError(text) from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise CloudflareError(f"no answer from Cloudflare within {TIMEOUT} seconds") from None
            if isinstance(reason, socket.gaierror):
                raise CloudflareError("can't look up Cloudflare's address: is the internet connection down?") from None
            raise CloudflareError(f"can't reach Cloudflare: {reason}") from None
        except (socket.timeout, TimeoutError):
            raise CloudflareError(f"no answer from Cloudflare within {TIMEOUT} seconds") from None
        except ValueError:
            raise CloudflareError("Cloudflare sent an answer that couldn't be read") from None
        if not isinstance(answer, dict):
            raise CloudflareError("Cloudflare sent an answer that couldn't be read")
        return answer

    def zone_id(self, domain: str) -> str:
        """The zone a domain is in: the name itself, or the one it's part of (www.example.com is in example.com)."""
        labels = domain.split(".")
        for i in range(len(labels) - 1):
            answer = self.call("/zones?" + urllib.parse.urlencode({"name": ".".join(labels[i:])}), hint=NEEDS_ZONE)
            if answer.get("success") is False:
                raise CloudflareError(f"{explain(answer)}: {NEEDS_ZONE}")
            found = [z for z in answer.get("result") or [] if isinstance(z, dict) and ZONE_ID.match(str(z.get("id", "")))]
            if found:
                return str(found[0]["id"])
        raise CloudflareError(f"Cloudflare has no domain called {domain} that this token can see")

    def graphql(self, zone: str, body: str) -> Dict[str, Any]:
        assert ZONE_ID.match(zone)
        answer = self.call("/graphql", {"query": f'{{ viewer {{ zones(filter: {{zoneTag: "{zone}"}}) {{ {body} }} }} }}'},
                           hint=NEEDS_ANALYTICS)
        if answer.get("errors"):
            text = explain(answer)
            if any(word in text.lower() for word in ("authz", "authoriz", "permission", "access")):
                text = f"{text}: {NEEDS_ANALYTICS}"
            raise CloudflareError(text)
        zones = ((answer.get("data") or {}).get("viewer") or {}).get("zones") or []
        if not zones or not isinstance(zones[0], dict):
            raise CloudflareError(f"Cloudflare sent no figures for this domain: {NEEDS_ANALYTICS}")
        return zones[0]

    def limits(self, zone: str) -> Dict[str, Dict[str, Any]]:
        """How far back, and over how long, this domain's plan lets each dataset be read."""
        fields = "enabled maxDuration notOlderThan maxPageSize"
        found = self.graphql(zone, f"settings {{ httpRequestsAdaptiveGroups {{ {fields} }} firewallEventsAdaptive {{ {fields} }} }}")
        return {k: v for k, v in (found.get("settings") or {}).items() if isinstance(v, dict)}

    def hours(self, zone: str, start: float, end: float, page: int) -> Dict[int, Dict[str, float]]:
        """Each hour's requests, visits, bytes, requests answered from the cache, and server errors."""
        found = self.graphql(zone, (
            f"hours: httpRequestsAdaptiveGroups(limit: {page}, filter: {_filter(start, end, requestSource='eyeball')}) "
            "{ count sum { edgeResponseBytes visits } dimensions { datetimeHour cacheStatus } } "
            f"failed: httpRequestsAdaptiveGroups(limit: {page}, filter: {_filter(start, end, requestSource='eyeball', edgeResponseStatus_geq=500)}) "
            "{ count dimensions { datetimeHour } }"))
        result: Dict[int, Dict[str, float]] = {}
        for row in found.get("hours") or []:
            hour = result.setdefault(moment(row["dimensions"]["datetimeHour"]), dict.fromkeys(METRICS, 0))
            count, sums = row.get("count") or 0, row.get("sum") or {}
            hour["requests"] += count
            hour["visits"] += sums.get("visits") or 0
            hour["bytes"] += sums.get("edgeResponseBytes") or 0
            if row["dimensions"].get("cacheStatus") in CACHED:
                hour["cached"] += count
        for row in found.get("failed") or []:
            result.setdefault(moment(row["dimensions"]["datetimeHour"]), dict.fromkeys(METRICS, 0))["errors"] += row.get("count") or 0
        return result

    def top(self, zone: str, start: float, end: float, dimensions: str, **extra: Any) -> List[Dict[str, Any]]:
        found = self.graphql(zone, f"top: httpRequestsAdaptiveGroups(limit: {TOP + 4}, orderBy: [count_DESC], "
                                   f"filter: {_filter(start, end, requestSource='eyeball', **extra)}) {{ count dimensions {{ {dimensions} }} }}")
        return [{**(row.get("dimensions") or {}), "count": row.get("count") or 0} for row in found.get("top") or []]

    def security(self, zone: str, start: float, end: float, page: int) -> List[Dict[str, Any]]:
        found = self.graphql(zone, f"events: firewallEventsAdaptive(limit: {page}, orderBy: [datetime_DESC], "
                                   f"filter: {_filter(start, end)}) "
                                   "{ datetime action source clientCountryName clientRequestHTTPHost clientRequestPath }")
        return list(found.get("events") or [])


@dataclass
class Zone:
    domain: str
    id: Optional[str] = None
    error: Optional[str] = None
    updated: Optional[float] = None       # last read without trouble
    failed: Optional[float] = None
    limits: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    limits_read: float = 0
    totals: Optional[Dict[str, Any]] = None
    lists: Dict[str, Any] = field(default_factory=dict)
    lists_read: float = 0
    filled: bool = False                  # the history from before the app started has been read


class Cloudflare:
    """Keeps each domain's figures fresh while the app runs."""

    def __init__(self, settings: Optional[CloudflareSettings], store: Store, keep_days: int = 30, api: Optional[str] = None):
        self.settings, self.store = settings, store
        self.keep = min(keep_days, 31) * DAY
        self.client = Client(settings, api or API) if settings else None
        self.zones = {domain: Zone(domain, zone) for domain, zone in settings.domains} if settings else {}
        self.task: Optional[asyncio.Task] = None
        self.lock: Optional[asyncio.Lock] = None
        self.first: Optional[asyncio.Event] = None

    def start(self) -> None:
        self.lock, self.first = asyncio.Lock(), asyncio.Event()
        if self.zones:
            self.task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass

    async def _loop(self) -> None:
        while True:
            await self.read_all()
            if self.first:
                self.first.set()
            await asyncio.sleep(EVERY)

    async def ready(self, timeout: float) -> None:
        """Wait (a while) for the first reading, so a page saving the settings can say whether they work."""
        if self.first and self.zones:
            try:
                await asyncio.wait_for(asyncio.shield(self.first.wait()), timeout)
            except asyncio.TimeoutError:
                pass

    async def read_all(self, everything: bool = False) -> None:
        assert self.lock
        async with self.lock:
            for zone in self.zones.values():
                await self.read(zone, everything)

    async def read(self, zone: Zone, everything: bool = False) -> None:
        now = time.time()
        try:
            await self._read(zone, now, everything)
            zone.error, zone.updated = None, now
        except CloudflareError as exc:
            zone.error, zone.failed = str(exc), now
            log.info("Cloudflare: %s: %s", zone.domain, exc)
        except Exception as exc:  # a surprise in the answer: say so, and try again next time
            zone.error, zone.failed = f"{type(exc).__name__}: {exc}", now
            log.exception("Cloudflare: %s: reading failed", zone.domain)

    def _limit(self, zone: Zone, dataset: str) -> Tuple[int, int, int]:
        """(widest time range in one query, how far back, most rows) for a dataset, with safe guesses if unknown."""
        found = zone.limits.get(dataset) or {}
        if found.get("enabled") is False:
            raise CloudflareError(f"Cloudflare doesn't offer {dataset} on this domain's plan")
        return (max(HOUR, int(found.get("maxDuration") or DAY)), int(found.get("notOlderThan") or 31 * DAY),
                max(100, min(int(found.get("maxPageSize") or 1000), 5000)))

    async def _read(self, zone: Zone, now: float, everything: bool) -> None:
        assert self.client
        client = self.client
        if not zone.id:
            zone.id = await asyncio.to_thread(client.zone_id, zone.domain)
        if everything or now - zone.limits_read > LIMITS_EVERY:
            try:
                zone.limits = await asyncio.to_thread(client.limits, zone.id)
                zone.limits_read = now
            except CloudflareError as exc:  # guess; the reading itself will say if something's wrong
                log.debug("Cloudflare: %s: no limits: %s", zone.domain, exc)
        span, back, page = self._limit(zone, "httpRequestsAdaptiveGroups")
        hour = int(now) // HOUR * HOUR
        start = hour - 23 * HOUR  # the last 24 hours, counting this one so far
        hours = await self._hours(zone, start, now, span, page)
        self._keep(zone.domain, hours, start, now)
        totals = dict.fromkeys(METRICS, 0)
        for figures in hours.values():
            for key in METRICS:
                totals[key] += figures[key]
        zone.totals = {**totals, "since": start, "until": int(now)}
        if not zone.filled:
            try:
                await self._fill(zone, now, start, span, back, page)
            except CloudflareError as exc:  # today's figures are in: try the older ones again next time
                log.info("Cloudflare: %s: couldn't read the earlier history: %s", zone.domain, exc)
        if everything or now - zone.lists_read > LISTS_EVERY:
            await self._lists(zone, now, span)
            zone.lists_read = now

    async def _hours(self, zone: Zone, start: float, end: float, span: int, page: int) -> Dict[int, Dict[str, float]]:
        assert self.client and zone.id
        result: Dict[int, Dict[str, float]] = {}
        step = max(HOUR, min(span, DAY) // HOUR * HOUR)
        while start < end:
            result.update(await asyncio.to_thread(self.client.hours, zone.id, start, min(start + step, end), page))
            start += step
        return result

    def _keep(self, domain: str, hours: Dict[int, Dict[str, float]], start: int, now: float) -> None:
        """Store each finished hour, with nothing for an hour without visitors (rather than a gap)."""
        for ts in range(start, int(now) // HOUR * HOUR, HOUR):
            self.store.write(device_name(domain), ts, {k: float(v) for k, v in (hours.get(ts) or dict.fromkeys(METRICS, 0)).items()})

    async def _fill(self, zone: Zone, now: float, until: int, span: int, back: int, page: int) -> None:
        """Hours from before the app was running (or while it was off), as far back as the history is kept."""
        earliest = (int(now) - min(self.keep, back - HOUR)) // HOUR * HOUR + HOUR
        have = {ts for (ts,) in self.store.conn.execute(
            "SELECT ts FROM samples WHERE device = ? AND metric = 'requests' AND ts >= ?", (device_name(zone.domain), earliest))}
        missing = [ts for ts in range(earliest, until, HOUR) if ts not in have]
        if missing:
            start = missing[0]
            hours = await self._hours(zone, start, until, span, page)
            self._keep(zone.domain, hours, start, until)
        zone.filled = True

    async def _lists(self, zone: Zone, now: float, span: int) -> None:
        assert self.client and zone.id
        client, zid = self.client, zone.id
        start = now - min(DAY, span)
        lists: Dict[str, Any] = {"since": int(start)}

        async def one(name: str, work) -> None:
            try:
                lists[name] = {"items": await asyncio.to_thread(work)}
            except CloudflareError as exc:
                lists[name] = {"error": str(exc)}

        await one("countries", lambda: [{"country": r.get("clientCountryName") or "XX", "count": r["count"]}
                                        for r in client.top(zid, start, now, "clientCountryName")][:TOP])
        await one("answers", lambda: [{"status": r.get("edgeResponseStatus"), "count": r["count"]}
                                      for r in client.top(zid, start, now, "edgeResponseStatus")])

        def pages() -> List[Dict[str, Any]]:
            try:  # web pages only, not the pictures and scripts on them
                rows = client.top(zid, start, now, "clientRequestHTTPHost clientRequestPath", edgeResponseContentTypeName="html")
                lists["pages_only"] = True
            except CloudflareError:
                rows = client.top(zid, start, now, "clientRequestHTTPHost clientRequestPath")
                lists["pages_only"] = False
            return [{"host": r.get("clientRequestHTTPHost"), "path": r.get("clientRequestPath"), "count": r["count"]} for r in rows][:TOP]
        await one("pages", pages)
        try:
            span_events, _, page = self._limit(zone, "firewallEventsAdaptive")
            page = min(page, SECURITY_LIMIT)
            events = await asyncio.to_thread(client.security, zid, now - min(DAY, span_events), now, page)
            kinds: Dict[str, int] = {}
            for event in events:
                kinds[action_word(event.get("action"))] = kinds.get(action_word(event.get("action")), 0) + 1
            lists["security"] = {"count": len(events), "more": len(events) >= page, "kinds": kinds, "recent": [{
                "ts": moment(e["datetime"]) if e.get("datetime") else None, "action": action_word(e.get("action")),
                "source": SOURCES.get(str(e.get("source") or "").lower(), e.get("source")), "country": e.get("clientCountryName"),
                "host": e.get("clientRequestHTTPHost"), "path": e.get("clientRequestPath")} for e in events[:TOP]]}
        except CloudflareError as exc:
            lists["security"] = {"error": str(exc)}
        zone.lists = lists

    # --- for the pages ---

    def status(self) -> List[Dict[str, Any]]:
        return [{"domain": z.domain, "error": z.error, "updated": z.updated, "failed": z.failed,
                 "requests": (z.totals or {}).get("requests"), "visits": (z.totals or {}).get("visits")}
                for z in self.zones.values()]

    def describe(self, hours: float) -> Dict[str, Any]:
        now = int(time.time())
        bucket = HOUR * max(1, -(-int(hours * 3600 / 200) // HOUR))  # about 200 points, whole hours
        since = now - int(hours * 3600)
        return {"enabled": bool(self.zones), "now": now, "since": since, "bucket": bucket, "zones": [{
            "domain": z.domain, "error": z.error, "updated": z.updated, "failed": z.failed, "totals": z.totals, "lists": z.lists,
            "series": self.store.history(device_name(z.domain), list(METRICS), since, bucket)} for z in self.zones.values()]}
