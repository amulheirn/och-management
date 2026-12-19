"""An AVM FRITZ!Box DSL router, read over TR-064 (AVM's interface for apps on the home network, port 49000).

Without a password, from the status it shares over UPnP ("Transmit status information over UPnP"):
whether the DSL line is up, its sync speeds, internet traffic and how long it has been connected.
With a FRITZ!Box user (a web credential with a username): the line's quality (noise margin,
attenuation, the most it could manage), its error counts, model and firmware, and the event log,
which goes on the Logs page. Everything is read only.
"""
import asyncio
import datetime as dt
import re
import sqlite3
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

from .base import Alert, CheckResult, Collector, Metric

PORT = 49000
STATUS = ("/igdupnp/control/WANCommonIFC1", "urn:schemas-upnp-org:service:WANCommonInterfaceConfig:1")
CONNECTION = ("/igdupnp/control/WANIPConn1", "urn:schemas-upnp-org:service:WANIPConnection:1")
DSL = ("/upnp/control/wandslifconfig1", "urn:dslforum-org:service:WANDSLInterfaceConfig:1")
DEVICE = ("/upnp/control/deviceinfo", "urn:dslforum-org:service:DeviceInfo:1")
SECURITY = ("/upnp/control/lanconfigsecurity", "urn:dslforum-org:service:LANConfigSecurity:1")
# What a FRITZ!Box user may do, by the names on its FRITZ!Box Users page.
RIGHTS = {"BoxAdmin": "FRITZ!Box Settings", "Phone": "Voice messages, faxes and call list", "Dial": "Dialling",
          "NAS": "NAS content", "HomeAuto": "Smart Home", "App": "Apps", "VPN": "VPN"}
LOG_LABEL = "Event log"
LOG_LINE = re.compile(r"^(\d\d)\.(\d\d)\.(\d\d) (\d\d):(\d\d):(\d\d) (.+)$")
TROUBLE = re.compile(r"fail|error|lost|interrupt|abort|time-?out|not |no |unable|denied|blocked|disconnect|resync|fehl|abbr|gestört", re.I)


class Rejected(Exception):
    """The box turned the user name or password down."""


class NotAllowed(OSError):
    """Signed in, but the box doesn't let this user do that (its error 606, "Action Not Authorized")."""


def envelope(action: str, service: str) -> bytes:
    return (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
            f' s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:{action} xmlns:u="{service}"/>'
            f"</s:Body></s:Envelope>").encode()


def answer(body: bytes) -> Dict[str, str]:
    """The New... values in a SOAP answer, by name without the "New"."""
    found = {}
    for node in ET.fromstring(body).iter():
        name = node.tag.rsplit("}", 1)[-1]
        if name.startswith("New"):
            found[name[3:]] = (node.text or "").strip()
    return found


def number(values: Dict[str, str], key: str) -> Optional[float]:
    try:
        return float(values[key])
    except (KeyError, ValueError):
        return None


def duration(seconds: float) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days} d {hours} h" if days else f"{hours} h {rest // 60} min" if hours else f"{rest // 60} min"


def log_lines(text: str) -> List[Tuple[float, str]]:
    """(time, message) from the box's event log, oldest first. Its lines start "19.12.26 11:22:33"."""
    rows = []
    for line in text.splitlines():
        match = LOG_LINE.match(line.strip())
        if match:
            day, month, year, hour, minute, second, message = match.groups()
            try:
                when = dt.datetime(2000 + int(year), int(month), int(day), int(hour), int(minute), int(second))
            except ValueError:
                continue
            rows.append((when.timestamp(), message.strip()))
    return sorted(rows, key=lambda r: r[0])


class FritzboxCollector(Collector):
    def __init__(self, device, options, config):
        super().__init__(device, options, config)
        credential = config.credentials.get(options.get("credential")) if options.get("credential") else None
        self.user = str(credential.get("username") or "") if credential else ""
        self.password = str(credential["password"]) if credential else None
        self.rejected = False
        self.base = f"http://{device.host}:{int(options.get('port', PORT))}"
        self.counters: Dict[str, Tuple[float, float]] = {}
        self.errors: Dict[str, float] = {}
        self.log_source = f"{device.name}/{LOG_LABEL}"
        self.conn = sqlite3.connect(str(config.database), check_same_thread=False) if self.password else None
        self.logged: Optional[Tuple[float, set]] = None  # the newest log time stored, and the messages at that time

    # --- talking to the box ---

    def _call(self, place: Tuple[str, str], action: str, secret: bool = False) -> Dict[str, str]:
        url, service = place
        request = urllib.request.Request(self.base + url, data=envelope(action, service), headers={
            "Content-Type": 'text/xml; charset="utf-8"', "SoapAction": f"{service}#{action}", "User-Agent": "homenms"})
        handlers = []
        if secret:
            passwords = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            passwords.add_password(None, self.base, self.user, self.password)
            handlers.append(urllib.request.HTTPDigestAuthHandler(passwords))  # the password itself is never sent
        try:
            with urllib.request.build_opener(*handlers).open(request, timeout=8) as response:
                return answer(response.read(1_000_000))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise Rejected() from None
            body = exc.read(20_000)
            if re.search(rb"<errorCode>\s*606\s*<", body) or b"Not Authorized" in body:
                raise NotAllowed(action) from None
            detail = re.search(rb"<errorDescription>([^<]*)", body)
            raise OSError(f"the box said {exc.code} to {action}" + (f" ({detail.group(1).decode(errors='replace')})" if detail else ""))

    async def call(self, place: Tuple[str, str], action: str, secret: bool = False) -> Dict[str, str]:
        return await asyncio.get_running_loop().run_in_executor(None, self._call, place, action, secret)

    def _rate(self, key: str, count: Optional[float], now: float) -> Optional[float]:
        if count is None:
            return None
        before, self.counters[key] = self.counters.get(key), (count, now)
        if before is None or count < before[0] or now <= before[1]:  # first reading, or the box restarted
            return None
        return (count - before[0]) * 8 / (now - before[1])

    def _increase(self, key: str, total: Optional[float]) -> Optional[float]:
        if total is None:
            return None
        before, self.errors[key] = self.errors.get(key), total
        return None if before is None or total < before else total - before

    # --- polling ---

    async def poll(self) -> CheckResult:
        result = CheckResult(ok=True)
        try:
            link = await self.call(STATUS, "GetCommonLinkProperties")
            traffic = await self.call(STATUS, "GetAddonInfos")
        except (OSError, ET.ParseError, Rejected) as exc:
            return CheckResult(ok=False, error=f"the FRITZ!Box didn't answer ({exc}). Is \"Transmit status information over UPnP\" on?")
        now = time.monotonic()
        up = link.get("PhysicalLinkStatus") == "Up"
        result.facts["DSL line"] = "Up" if up else link.get("PhysicalLinkStatus") or "Unknown"
        if not up:
            result.alerts.append(Alert("The DSL line is down (no sync)"))
        for way, key in (("down", "Layer1DownstreamMaxBitRate"), ("up", "Layer1UpstreamMaxBitRate")):
            if up and number(link, key):
                result.metrics.append(Metric(f"sync.{way}", f"Sync speed {way}", number(link, key), "bps", "line"))
        row = {"name": "DSL", "description": "Internet (DSL)", "enabled": True, "state": "up" if up else "down",
               "speed": number(link, "Layer1DownstreamMaxBitRate")}
        for way, key in (("in", "X_AVM_DE_TotalBytesReceived64"), ("out", "X_AVM_DE_TotalBytesSent64")):
            row[way] = self._rate(way, number(traffic, key), now)
            if row[way] is not None:
                result.metrics.append(Metric(f"if.DSL.{way}", f"DSL {way}", row[way], "bps", "interface"))
        result.interfaces.append(row)
        result.traffic_interface = "DSL"
        try:
            connection = await self.call(CONNECTION, "GetStatusInfo")
            if connection.get("ConnectionStatus") == "Connected":
                result.facts["Connected for"] = duration(number(connection, "Uptime") or 0)
            elif up:
                why = connection.get("LastConnectionError")
                result.alerts.append(Alert("Not connected to the internet" + (f" ({why})" if why and why != "ERROR_NONE" else "")))
        except (OSError, ET.ParseError, Rejected):
            pass  # some boxes connect with PPP instead; the line figures above still stand
        if self.password:
            await self._private(result, up)
        return result

    async def _private(self, result: CheckResult, up: bool) -> None:
        """What needs the FRITZ!Box user: line quality, errors, model and firmware, and the event log.
        Each is read by itself, so one the user may not read doesn't stop the others."""
        if self.rejected:  # trying again every minute would lock the user out for longer each time
            result.alerts.append(Alert("The FRITZ!Box turned down the user name or password. Save them again on the Admin page to retry"))
            return
        refused: List[str] = []
        try:
            for what, read in (("model and event log", self._device), ("line details", self._dsl if up else None)):
                if read is None:
                    continue
                try:
                    await read(result)
                except NotAllowed:
                    refused.append(what)
                except (OSError, ET.ParseError) as exc:
                    result.alerts.append(Alert(f"No {what}: {exc}"))
            if refused:
                result.alerts.append(Alert(f"The FRITZ!Box won't give its {' or '.join(refused)} to this user. {await self._who()}"))
        except Rejected:
            self.rejected = True
            result.alerts.append(Alert("The FRITZ!Box turned down the user name or password. Save them again on the Admin page to retry"))

    async def _device(self, result: CheckResult) -> None:
        info = await self.call(DEVICE, "GetInfo", secret=True)
        if info.get("ModelName"):
            result.facts["Model"] = info["ModelName"]
        if info.get("SoftwareVersion"):
            result.facts["Firmware"] = f"FRITZ!OS {info['SoftwareVersion']}"
        if number(info, "UpTime"):
            result.facts["Uptime"] = duration(number(info, "UpTime"))
        self._log(info.get("DeviceLog") or "")

    async def _dsl(self, result: CheckResult) -> None:
        line = await self.call(DSL, "GetInfo", secret=True)
        totals = await self.call(DSL, "GetStatisticsTotal", secret=True)
        self._line(result, line, totals)

    async def _who(self) -> str:
        """Who the box says the app is signed in as, and what that user may do: so the fix is plain."""
        if not self.user:
            return "The credential has no user name: add the FRITZ!Box user's name to it on the Admin page."
        try:
            me = await self.call(SECURITY, "X_AVM-DE_GetCurrentUser", secret=True)
        except (OSError, ET.ParseError, Rejected):
            me = {}
        name = me.get("X_AVM-DE_CurrentUsername") or self.user
        rights = re.findall(r"<path>([^<]*)</path>\s*<access>([^<]*)</access>",
                            (me.get("X_AVM-DE_CurrentUserRights") or "").replace("&lt;", "<").replace("&gt;", ">"))
        allowed = [RIGHTS.get(path, path) for path, access in rights if access.lower() != "none"]
        fix = (f"On the FRITZ!Box, under System → FRITZ!Box Users, edit {name} and tick \"FRITZ!Box Settings\""
               " (if you've just added the user, confirm it on the box first).")
        if not me:
            return fix
        return f"It is signed in as {name}, who may use: {', '.join(allowed) or 'nothing'}. {fix}"

    def _line(self, result: CheckResult, line: Dict[str, str], totals: Dict[str, str]) -> None:
        for way, side in (("down", "Downstream"), ("up", "Upstream")):
            margin, loss, most = (number(line, f"{side}{k}") for k in ("NoiseMargin", "Attenuation", "MaxRate"))
            if margin is not None:  # the box gives tenths of a dB
                result.metrics.append(Metric(f"margin.{way}", f"Noise margin {way}", margin / 10, "dB", "line"))
            if loss is not None:
                result.metrics.append(Metric(f"attenuation.{way}", f"Attenuation {way}", loss / 10, "dB", "line"))
            if most:  # kbit/s
                result.metrics.append(Metric(f"attainable.{way}", f"Attainable {way}", most * 1000, "bps", "line"))
        for key, label, field in (("errors.crc", "CRC errors", "CRCErrors"), ("errors.fec", "Corrected errors (FEC)", "FECErrors"),
                                  ("errors.crc_up", "CRC errors (exchange end)", "ATUCCRCErrors")):
            added = self._increase(key, number(totals, field))
            if added is not None:
                result.metrics.append(Metric(key, f"{label} since last check", added, "", "line"))

    def _log(self, text: str) -> None:
        """Store the event log lines that are new since last time."""
        if not self.conn or not text:
            return
        if self.logged is None:
            try:
                row = self.conn.execute("SELECT max(ts) FROM logs WHERE source = ?", (self.log_source,)).fetchone()
                newest = float(row[0] or 0)
                same = {m for (m,) in self.conn.execute("SELECT message FROM logs WHERE source = ? AND ts = ?", (self.log_source, newest))}
            except sqlite3.Error:  # no logs table yet
                newest, same = 0.0, set()
            self.logged = (newest, same)
        newest, same = self.logged
        rows = [(ts, message) for ts, message in log_lines(text) if ts > newest or (ts == newest and message not in same)]
        if not rows:
            return
        with self.conn:
            self.conn.executemany("INSERT INTO logs (source, ts, severity, message) VALUES (?, ?, ?, ?)",
                                  [(self.log_source, ts, 4 if TROUBLE.search(m) else 6, m) for ts, m in rows])
        last = rows[-1][0]
        self.logged = (last, {m for ts, m in rows if ts == last} | (same if last == newest else set()))

    def close(self) -> None:
        if self.conn:
            self.conn.close()
