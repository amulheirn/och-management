"""Printers over IPP (port 631), the protocol they print with: state, problems, supplies, paper.

For printers without SNMP, such as Canon SELPHY photo printers. Only asks for attributes, so it
never prints or changes anything.
"""
import asyncio
import re
import struct
from typing import Any, Dict, List, Optional, Tuple

from .base import Alert, CheckResult, Collector, Metric

TIMEOUT = 8
WANTED = ("printer-state", "printer-state-reasons", "printer-info", "printer-make-and-model", "printer-firmware-string-version",
          "marker-names", "marker-levels", "marker-types", "marker-low-levels", "media-ready")
STATES = {3: "Idle", 4: "Printing", 5: "Stopped"}
# printer-state-reasons keywords (RFC 8011 and PWG 5100), less their -report/-warning/-error ending.
REASONS = {
    "media-empty": "Out of paper", "media-needed": "Needs paper", "media-jam": "Paper jam", "media-low": "Paper low",
    "input-tray-missing": "Paper tray missing", "output-tray-missing": "Output tray missing", "output-area-full": "Output tray full",
    "marker-supply-empty": "Ink or ribbon empty", "marker-supply-low": "Ink or ribbon low", "marker-supply-missing": "Ink or ribbon missing",
    "toner-empty": "Toner empty", "toner-low": "Toner low", "marker-waste-full": "Waste ink full", "marker-waste-almost-full": "Waste ink almost full",
    "cover-open": "Cover open", "door-open": "Door open", "interlock-open": "Cover open", "offline": "Offline", "paused": "Paused",
    "shutdown": "Shutting down", "spool-area-full": "Print queue full", "other": "Problem reported",
}
# Paper names (PWG 5101.1) people would recognise; the size is added from the name itself.
PAPER = {"iso_a4": "A4", "iso_a5": "A5", "iso_a6": "A6", "na_letter": "Letter", "na_legal": "Legal", "jpn_hagaki": "Postcard",
         "na_index-4x6": "4×6 photo", "oe_photo-l": "L photo", "om_card": "Card", "iso_c6": "C6 envelope", "iso_dl": "DL envelope"}


def attribute(tag: int, name: str, value: str) -> bytes:
    raw = value.encode()
    return struct.pack(">BH", tag, len(name)) + name.encode() + struct.pack(">H", len(raw)) + raw


def request(uri: str) -> bytes:
    """Get-Printer-Attributes, IPP 2.0."""
    body = struct.pack(">BBHI", 2, 0, 0x000B, 1) + b"\x01"
    body += attribute(0x47, "attributes-charset", "utf-8") + attribute(0x48, "attributes-natural-language", "en")
    body += attribute(0x45, "printer-uri", uri)
    for i, name in enumerate(WANTED):
        body += attribute(0x44, "" if i else "requested-attributes", name)
    return body + b"\x03"


def parse(data: bytes) -> Tuple[int, Dict[str, List[Any]]]:
    """(status code, {attribute: [values]}). Collections and other structured values are skipped."""
    if len(data) < 8:
        raise ValueError("reply too short")
    status, i, name, found = struct.unpack(">H", data[2:4])[0], 8, None, {}
    while i < len(data):
        tag = data[i]
        i += 1
        if tag == 0x03:
            break
        if tag < 0x10:  # the start of a group
            name = None
            continue
        size = struct.unpack(">H", data[i:i + 2])[0]
        key = data[i + 2:i + 2 + size].decode(errors="replace")
        i += 2 + size
        size = struct.unpack(">H", data[i:i + 2])[0]
        raw = data[i + 2:i + 2 + size]
        i += 2 + size
        if tag in (0x21, 0x23) and size == 4:
            value: Any = struct.unpack(">i", raw)[0]
        elif tag == 0x22 and size == 1:
            value = bool(raw[0])
        elif tag in (0x41, 0x42, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49):  # text, name, keyword, uri and the like
            value = raw.decode(errors="replace")
        else:
            value = None
        if key:
            name = key
            found.setdefault(name, [])
        if name and value is not None:
            found[name].append(value)
    return status, found


def unchunk(body: bytes) -> bytes:
    out = b""
    while body:
        size, _, body = body.partition(b"\r\n")
        length = int(size.split(b";")[0] or b"0", 16)
        if not length:
            break
        out, body = out + body[:length], body[length + 2:]
    return out


def paper(name: str) -> str:
    """"jpn_hagaki_100x148mm" -> "Postcard (100×148 mm)"."""
    size = re.search(r"_(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)(mm|in)$", name)
    base = name[:size.start()] if size else name
    title = PAPER.get(base) or base.split("_", 1)[-1].replace("-", " ").capitalize()
    return f"{title} ({size.group(1)}×{size.group(2)} {size.group(3)})" if size else title


def interpret(attrs: Dict[str, List[Any]]) -> CheckResult:
    first = lambda key: (attrs.get(key) or [None])[0]  # noqa: E731
    make = str(first("printer-make-and-model") or "")
    result = CheckResult(ok=True, vendor="canon" if "canon" in make.lower() else None)
    facts: List[Tuple[str, Optional[str]]] = [("State", STATES.get(first("printer-state")))]
    for reason in attrs.get("printer-state-reasons", []):
        if reason == "none" or reason.endswith("-report"):
            continue
        base = re.sub(r"-(warning|error)$", "", reason)
        result.alerts.append(Alert(REASONS.get(base) or base.replace("-", " ").capitalize()))
    names, levels, kinds = attrs.get("marker-names", []), attrs.get("marker-levels", []), attrs.get("marker-types", [])
    lows = attrs.get("marker-low-levels", [])
    for i, level in enumerate(levels):
        kind = (kinds[i] if i < len(kinds) else "").replace("-", " ")
        label = names[i] if i < len(names) else f"Supply {i + 1}"
        label = f"{label} {kind}".strip() if kind and kind.split()[-1].lower() not in label.lower() else label
        if level >= 0:
            low = i < len(lows) and level <= lows[i]
            result.metrics.append(Metric(f"supply.ipp.{i + 1}", label, float(level), "%", "supply", low))
        else:  # -2: can't say, -3: some left
            facts.append((label[0].upper() + label[1:], "Some remaining" if level == -3 else "Fitted (level not reported)"))
    media = [paper(m) for m in attrs.get("media-ready", []) if m]
    facts += [("Paper", ", ".join(media) or None), ("Model", str(first("printer-info") or make.replace(" HTTP", "")) or None),
              ("Firmware", first("printer-firmware-string-version"))]
    result.facts = {k: str(v) for k, v in facts if v}
    return result


class IppCollector(Collector):
    async def poll(self) -> CheckResult:
        path = str(self.options.get("path", "ipp/print")).lstrip("/")
        port = int(self.options.get("port", 631))
        host = self.device.host
        body = request(f"ipp://{host}:{port}/{path}")
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            return CheckResult(ok=False, error="no reply over IPP")
        try:
            writer.write(f"POST /{path} HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/ipp\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(), TIMEOUT)  # Connection: close, so it ends
        except (OSError, asyncio.TimeoutError) as exc:
            return CheckResult(ok=False, error=f"IPP: {exc or 'no reply'}")
        finally:
            writer.close()
        head, _, payload = reply.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 200 " not in status_line:
            return CheckResult(ok=False, error=f"IPP: {status_line or 'no reply'}")
        if b"transfer-encoding: chunked" in head.lower():
            payload = unchunk(payload)
        try:
            status, attrs = parse(payload)
        except (ValueError, struct.error) as exc:
            return CheckResult(ok=False, error=f"IPP: unreadable reply ({exc})")
        if status >= 0x0400:
            return CheckResult(ok=False, error=f"IPP: the printer refused (status {status:#06x})")
        return interpret(attrs)
