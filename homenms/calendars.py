"""Today's events for the home page, from calendars' private iCal links.

Apple (a calendar shared as a Public Calendar) and Google (the calendar's "Secret address in iCal format") both give
one. The link is a secret: it lives in .env, and is never logged or sent back out. Each calendar is fetched at most
every quarter of an hour, however many screens show the page; nothing is ever sent to it but the request itself.
"""
import asyncio
import datetime as dt
import functools
import logging
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

log = logging.getLogger(__name__)

FRESH = 15 * 60       # seconds a calendar is used for before it's fetched again
RETRY = 5 * 60        # seconds to wait after a failure
STALE = 24 * 3600     # an older copy is still used, marked as old, when a new one can't be had
LARGEST = 20_000_000  # bytes: a calendar bigger than this isn't read
WINDOWS_ZONES = {     # Outlook's names for the zones most likely to turn up
    "GMT Standard Time": "Europe/London", "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin", "Romance Standard Time": "Europe/Paris",
    "Central Europe Standard Time": "Europe/Budapest", "Central European Standard Time": "Europe/Warsaw",
    "E. Europe Standard Time": "Europe/Bucharest", "FLE Standard Time": "Europe/Kiev", "GTB Standard Time": "Europe/Athens",
    "Eastern Standard Time": "America/New_York", "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver", "Pacific Standard Time": "America/Los_Angeles",
    "AUS Eastern Standard Time": "Australia/Sydney", "India Standard Time": "Asia/Kolkata", "UTC": "UTC",
}

Moment = Union[dt.datetime, dt.date]


def web_address(url: str) -> str:
    """The link as fetched: webcal:// is https:// by another name."""
    url = url.strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    return url


# --- reading the file ---

def _lines(text: str) -> Iterable[str]:
    """Lines, with folded ones (continued on the next line after a space or tab) joined back up."""
    line = None
    for raw in text.splitlines():
        if raw[:1] in (" ", "\t") and line is not None:
            line += raw[1:]
            continue
        if line is not None:
            yield line
        line = raw
    if line is not None:
        yield line


def _split(line: str) -> Tuple[str, Dict[str, str], str]:
    """NAME;PARAM=value;...:VALUE, minding quoted parameter values, which can hold : and ;."""
    quoted, cut, parts, start = False, None, [], 0
    for i, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif not quoted and char == ";":
            parts.append(line[start:i])
            start = i + 1
        elif not quoted and char == ":":
            cut = i
            break
    if cut is None:
        return "", {}, ""
    parts.append(line[start:cut])
    params = {}
    for part in parts[1:]:
        key, _, value = part.partition("=")
        params[key.upper()] = value.strip('"')
    return parts[0].upper(), params, line[cut + 1:]


def _text(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value).strip()


def _zone(name: Optional[str], aliases: Dict[str, str]) -> Optional[dt.tzinfo]:
    """A TZID as a time zone: an IANA name, after any alias the file gave it; None for the local time."""
    if not name:
        return None
    for candidate in (aliases.get(name), name, WINDOWS_ZONES.get(name), name.rsplit("/", 2)[-2:] and "/".join(name.rsplit("/", 2)[-2:])):
        if candidate:
            try:
                return ZoneInfo(candidate)
            except (ValueError, OSError, KeyError):
                continue
    return None


@functools.lru_cache(maxsize=1)
def local_zone() -> Optional[dt.tzinfo]:
    """This computer's time zone by name, so a repeating event with no zone keeps its time across the clocks changing."""
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        target = os.path.realpath("/etc/localtime")
        name = target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""
    if not name:
        try:
            name = Path("/etc/timezone").read_text().strip()
        except OSError:
            pass
    try:
        return ZoneInfo(name) if name else None
    except (ValueError, OSError, KeyError):
        return None


def _moment(value: str, params: Dict[str, str], aliases: Dict[str, str]) -> Optional[Moment]:
    """A DATE (a whole day) or DATE-TIME: UTC if it ends in Z, else in its TZID, else local (made aware)."""
    value = value.strip()
    try:
        if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
            return dt.datetime.strptime(value[:8], "%Y%m%d").date()
        when = dt.datetime.strptime(value.rstrip("Zz")[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    if value[-1:] in "Zz":
        return when.replace(tzinfo=dt.timezone.utc)
    zone = _zone(params.get("TZID"), aliases) or local_zone()  # no zone: it's the local time
    return when.replace(tzinfo=zone) if zone else when.astimezone()


_DURATION = re.compile(r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _duration(value: str) -> Optional[dt.timedelta]:
    match = _DURATION.match(value.strip().upper())
    if not match:
        return None
    sign, weeks, days, hours, minutes, seconds = match.groups()
    length = dt.timedelta(weeks=int(weeks or 0), days=int(days or 0), hours=int(hours or 0),
                          minutes=int(minutes or 0), seconds=int(seconds or 0))
    return -length if sign == "-" else length


@dataclass
class Event:
    uid: str
    title: str
    start: Moment
    end: Moment
    location: str = ""
    rule: str = ""                     # RRULE, if it repeats
    extra: List[Moment] = field(default_factory=list)    # RDATE
    skipped: List[Moment] = field(default_factory=list)  # EXDATE
    replaces: Optional[Moment] = None  # RECURRENCE-ID: this is one changed occurrence of a repeating event
    cancelled: bool = False

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, dt.datetime)


def parse(text: str) -> List[Event]:
    """The events in an iCalendar file. Anything it can't make sense of is left out, not fatal."""
    aliases: Dict[str, str] = {}
    events: List[Event] = []
    current: Optional[Dict[str, Any]] = None
    zone_id, depth = None, []
    lines = list(_lines(text))
    # Time zones first, as an event can come before the zone it uses.
    for line in lines:
        name, params, value = _split(line)
        if name == "BEGIN" and value.upper() == "VTIMEZONE":
            zone_id = None
        elif name == "TZID":
            zone_id = value.strip()
        elif name == "X-LIC-LOCATION" and zone_id:
            aliases[zone_id] = value.strip()
    for line in lines:
        name, params, value = _split(line)
        if name == "BEGIN":
            depth.append(value.upper())
            if value.upper() == "VEVENT" and depth == ["VCALENDAR", "VEVENT"]:
                current = {"skipped": [], "extra": []}
            continue
        if name == "END":
            if depth and depth[-1] == value.upper():
                depth.pop()
            if value.upper() == "VEVENT" and current is not None:
                event = _event(current)
                if event:
                    events.append(event)
                current = None
            continue
        if current is None or depth[-1:] != ["VEVENT"]:
            continue  # alarms inside an event, time zones, and so on
        if name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
            current[name] = _moment(value, params, aliases)
        elif name in ("EXDATE", "RDATE"):
            if params.get("VALUE") != "PERIOD":
                current["skipped" if name == "EXDATE" else "extra"] += [
                    m for m in (_moment(v, params, aliases) for v in value.split(",")) if m is not None]
        elif name in ("SUMMARY", "LOCATION", "UID", "STATUS", "RRULE", "DURATION"):
            current[name] = value if name in ("RRULE", "DURATION", "UID") else _text(value)
    return events


def _event(raw: Dict[str, Any]) -> Optional[Event]:
    start = raw.get("DTSTART")
    if start is None:
        return None
    end = raw.get("DTEND")
    length = _duration(raw.get("DURATION", "")) if raw.get("DURATION") else None
    if end is None or type(end) is not type(start):
        end = start + (length if length else dt.timedelta(days=1) if not isinstance(start, dt.datetime) else dt.timedelta())
    return Event(uid=str(raw.get("UID") or id(raw)), title=raw.get("SUMMARY") or "(No title)", start=start, end=end,
                 location=raw.get("LOCATION") or "", rule=raw.get("RRULE", ""), extra=raw["extra"], skipped=raw["skipped"],
                 replaces=raw.get("RECURRENCE-ID"), cancelled=str(raw.get("STATUS", "")).upper() == "CANCELLED")


# --- which events are on a day ---

def _key(moment: Moment) -> Any:
    """Something two occurrences agree on when they're the same one, whatever zone each is written in."""
    if isinstance(moment, dt.datetime):
        return moment.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return moment


def _naive(moment: Moment) -> dt.datetime:
    """An all-day event's date, as midnight, so dateutil can repeat it."""
    return dt.datetime.combine(moment, dt.time()) if not isinstance(moment, dt.datetime) else moment.replace(tzinfo=None)


def _rule(event: Event) -> str:
    """The RRULE, with an UNTIL that dateutil accepts: in UTC when the start has a zone, and the same kind as the start."""
    def until(match: "re.Match[str]") -> str:
        value = match.group(1)
        if event.all_day:
            return f"UNTIL={value[:8]}T235959"
        if value.upper().endswith("Z"):
            return f"UNTIL={value}"
        moment = _moment(value if "T" in value.upper() else value[:8] + "T235959", {}, {})
        if not isinstance(moment, dt.datetime):
            return ""
        local = moment.replace(tzinfo=event.start.tzinfo) if moment.tzinfo else moment
        return "UNTIL=" + local.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rule = re.sub(r"UNTIL=([0-9TZtz]+)", until, event.rule)
    return ";".join(part for part in rule.split(";") if part)


def _starts(event: Event, first: dt.datetime, last: dt.datetime) -> List[Moment]:
    """When a repeating event starts between first and last (both local, with a zone)."""
    length = (_naive(event.end) - _naive(event.start)) if event.all_day else (event.end - event.start)
    starts: List[Moment] = []
    try:
        if event.all_day:
            rule = rrulestr(_rule(event), dtstart=_naive(event.start))
            starts = [m.date() for m in rule.between(_naive(first) - length, _naive(last), inc=True)]
        elif re.search(r"FREQ=(SECONDLY|MINUTELY)", event.rule, re.I):
            starts = []  # not something a family calendar has, and expensive to follow
        else:
            starts = list(rrulestr(_rule(event), dtstart=event.start).between(first - length, last, inc=True))
    except (ValueError, TypeError, OverflowError) as exc:
        log.debug("calendar: skipped a repeating event's rule: %s", exc)
        starts = [event.start]
    starts += event.extra
    skipped = {_key(m) for m in event.skipped}
    return [m for m in starts if _key(m) not in skipped]


def _span(start: Moment, end: Moment) -> Tuple[dt.datetime, dt.datetime]:
    """Start and end as local times with a zone; a whole-day event runs from midnight to midnight."""
    def local(moment: Moment) -> dt.datetime:
        if isinstance(moment, dt.datetime):
            return moment.astimezone()
        return dt.datetime.combine(moment, dt.time()).astimezone()
    return local(start), local(end)


def on_day(events: List[Event], day: dt.date) -> List[Dict[str, Any]]:
    """The events that are on during a (local) day: whole-day ones first, then by start."""
    first = dt.datetime.combine(day, dt.time()).astimezone()
    last = dt.datetime.combine(day + dt.timedelta(days=1), dt.time()).astimezone()
    changed = {(e.uid, _key(e.replaces)) for e in events if e.replaces is not None}
    result = []
    for event in events:
        try:
            result += _occurrences(event, first, last, changed)
        except Exception as exc:  # something in one event this doesn't follow: leave that event out, not the calendar
            log.debug("calendar: skipped an event: %r", exc)
    unique = {(e["title"], e["start"], e["end"]): e for e in result}  # the same event on two calendars, or listed twice
    return sorted(unique.values(), key=lambda e: (not e["all_day"], e["start"], e["title"].lower()))


def _occurrences(event: Event, first: dt.datetime, last: dt.datetime, changed: set) -> List[Dict[str, Any]]:
    """When one event is on between first and last."""
    result: List[Dict[str, Any]] = []
    if event.cancelled:
        return result  # a cancelled occurrence has already taken its original out, through changed
    if event.rule and event.replaces is None:
        starts = [s for s in _starts(event, first, last) if (event.uid, _key(s)) not in changed]
    elif event.replaces is None:
        skipped = {_key(m) for m in event.skipped}
        starts = [m for m in [event.start, *event.extra] if _key(m) not in skipped]
    else:
        starts = [event.start]
    length = event.end - event.start
    for start in starts:
        begins, ends = _span(start, start + length)
        if ends <= begins:
            ends = begins + dt.timedelta(minutes=1)  # a moment, such as a reminder: still worth showing
        if begins < last and ends > first:
            whole = event.all_day or (begins <= first and ends >= last)
            result.append({"title": event.title, "location": event.location, "all_day": whole,
                           "start": int(begins.timestamp()), "end": int(ends.timestamp())})
    return result


# --- fetching ---

class NotCalendar(ValueError):
    """The link answered, but not with a calendar (a sign-in page, say)."""

    def __init__(self, info: Dict[str, Any], first: str):
        super().__init__("the link didn't give a calendar")
        self.info, self.first = info, first


class Calendars:
    """Each calendar's events, fetched now and then and kept here."""

    def __init__(self):
        self.kept: Dict[str, Dict[str, Any]] = {}  # url: {events, fetched, failed, error}
        self.lock = asyncio.Lock()

    @staticmethod
    def _fetch(url: str) -> Tuple[str, Dict[str, Any]]:
        """The calendar's text, and what the answer was like (for the admin page's test)."""
        address = web_address(url)
        request = urllib.request.Request(address, headers={"User-Agent": "homenms", "Accept": "text/calendar, */*"})
        began = time.monotonic()
        with urllib.request.urlopen(request, timeout=20, context=ssl.create_default_context()) as response:
            data = response.read(LARGEST + 1)
            final = response.geturl()
            info = {"status": response.status, "reason": response.reason, "type": response.headers.get_content_type(),
                    "bytes": len(data), "ms": round((time.monotonic() - began) * 1000),
                    "moved_to": urllib.parse.urlsplit(final).hostname if final != address else None}
        if len(data) > LARGEST:
            raise ValueError("the calendar is too big to read")
        text = data.decode("utf-8-sig", "replace")
        if "BEGIN:VCALENDAR" not in text[:2000].upper():
            first = next((line.strip() for line in text.splitlines() if line.strip()), "")
            raise NotCalendar(info, first[:100])
        return text, info

    @staticmethod
    def _why(exc: BaseException) -> str:
        """What went wrong, in words that never include the link."""
        if isinstance(exc, urllib.error.HTTPError):
            return {401: "the calendar wants a password: is it shared publicly?", 403: "the calendar refused: is it still shared publicly?",
                    404: "there's no calendar at that link any more: is it still shared publicly?"}.get(
                        exc.code, f"the calendar answered HTTP {exc.code} {exc.reason}")
        if isinstance(exc, NotCalendar):
            return f"the link gave {exc.info['type']}, not a calendar"
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return "the calendar took too long to answer"
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            if isinstance(reason, ssl.SSLCertVerificationError):
                return f"couldn't check the calendar's certificate ({reason.verify_message})"
            if isinstance(reason, socket.gaierror):
                return "couldn't find the calendar's server: is the internet working?"
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return "the calendar took too long to answer"
            return f"couldn't reach the calendar ({reason})"
        if isinstance(exc, ValueError):
            return str(exc)
        return f"couldn't read the calendar ({type(exc).__name__})"

    async def test(self, url: str) -> Dict[str, Any]:
        """Fetch a link afresh and report on the answer: for the admin page's Test button. Nothing is kept."""
        report: Dict[str, Any] = {"ok": False, "host": urllib.parse.urlsplit(web_address(url)).hostname}
        try:
            text, report["answer"] = await asyncio.to_thread(self._fetch, url)
        except NotCalendar as exc:
            report.update(answer=exc.info, error=self._why(exc), starts=exc.first)
            return report
        except Exception as exc:
            report["error"] = self._why(exc)
            if isinstance(exc, urllib.error.HTTPError):
                report["answer"] = {"status": exc.code, "reason": exc.reason, "type": exc.headers.get_content_type() if exc.headers else None}
            return report
        try:
            events = await asyncio.to_thread(parse, text)
            today = dt.date.today()
            report.update(ok=True, events=len(events), repeating=sum(bool(e.rule) for e in events),
                          today=await asyncio.to_thread(on_day, events, today), next=None)
            for ahead in range(1, 60):  # the next day with anything on, for a calendar that's empty today
                found = await asyncio.to_thread(on_day, events, today + dt.timedelta(days=ahead))
                if found:
                    report["next"] = {"date": (today + dt.timedelta(days=ahead)).isoformat(), **found[0]}
                    break
        except Exception as exc:
            log.exception("calendar test: couldn't read the events")
            report.update(ok=False, error=f"the calendar arrived but its events couldn't be read ({type(exc).__name__})")
        return report

    async def _refresh(self, name: str, url: str) -> Dict[str, Any]:
        kept = self.kept.setdefault(url, {"events": None, "fetched": 0.0, "failed": 0.0, "error": None})
        now = time.time()
        if now - kept["fetched"] < FRESH or now - kept["failed"] < RETRY:
            return kept
        try:
            text, _ = await asyncio.to_thread(self._fetch, url)
            kept.update(events=await asyncio.to_thread(parse, text), fetched=time.time(), error=None)
        except Exception as exc:  # no network, a refusal, or something that isn't a calendar
            kept.update(failed=time.time(), error=self._why(exc))
            log.warning("calendar '%s': %s", name, kept["error"])
        return kept

    async def today(self, calendars: List[Tuple[str, str]], day: Optional[dt.date] = None, days: int = 2) -> Dict[str, Any]:
        """Today's events, and the next days' (tomorrow's, by default), from every calendar."""
        day = day or dt.date.today()
        async with self.lock:
            kept = [(name, await self._refresh(name, url)) for name, url in calendars]
            for url in set(self.kept) - {url for _, url in calendars}:
                del self.kept[url]  # a calendar that's been taken out
        listed: List[List[Dict[str, Any]]] = [[] for _ in range(days)]
        problems, stale = [], False
        for i, (name, state) in enumerate(kept):
            usable = state["events"] is not None and time.time() - state["fetched"] < STALE
            if state["error"]:
                problems.append({"calendar": name, "error": state["error"]})
                stale = stale or usable
            if not usable:
                continue
            try:
                for n in range(days):
                    found = await asyncio.to_thread(on_day, state["events"], day + dt.timedelta(days=n))
                    listed[n] += [{**e, "calendar": name, "colour": i % 8} for e in found]
            except Exception as exc:  # never seen, but it mustn't take the other calendars with it
                log.exception("calendar '%s': couldn't work out the events", name)
                problems.append({"calendar": name, "error": f"couldn't work out the events ({type(exc).__name__})"})

        def tidy(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            unique = {(e["title"], e["start"], e["end"]): e for e in events}
            return sorted(unique.values(), key=lambda e: (not e["all_day"], e["start"], e["title"].lower()))
        shown = [{"date": (day + dt.timedelta(days=n)).isoformat(), "events": tidy(events)} for n, events in enumerate(listed)]
        return {"date": day.isoformat(), "calendars": [name for name, _ in calendars], "events": shown[0]["events"],
                "days": shown, "problems": problems, "stale": stale}

    def status(self, url: str) -> Dict[str, Any]:
        """For the admin page: whether a calendar could be read, and how many events it has."""
        kept = self.kept.get(url) or {}
        return {"error": kept.get("error"), "fetched": int(kept.get("fetched") or 0) or None,
                "events": len(kept["events"]) if kept.get("events") is not None else None}

    def forget(self, url: str) -> None:
        """Fetch this calendar afresh next time: its link or settings have just been saved."""
        self.kept.pop(url, None)
