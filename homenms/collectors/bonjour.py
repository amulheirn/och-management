"""Apple AirPort base stations, via what they announce over Bonjour.

Firmware for these has no supported status API, but the announcement carries the
network name, channels and firmware version. It must come from the local subnet.
"""
from typing import Dict, Optional

from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from .base import CheckResult, Collector

SERVICE = "_airport._tcp.local."
LABELS = [("raNm", "Network name"), ("raCh", "2.4 GHz channel"), ("rCh2", "5 GHz channel"), ("syVs", "Firmware")]


def parse_airport(txt: bytes) -> Dict[str, str]:
    """The TXT record is one string holding every field: 'waMA=..,raNm=..,raCh=6'."""
    raw = b""
    while txt:  # undo the DNS length-prefixed chunks
        raw += txt[1:txt[0] + 1]
        txt = txt[txt[0] + 1:]
    fields: Dict[str, str] = {}
    last: Optional[str] = None
    for part in raw.decode("utf-8", "replace").split(","):
        key, equals, value = part.partition("=")
        if equals and len(key) == 4:
            fields[key] = value
            last = key
        elif last:  # a comma inside a value, such as a network name
            fields[last] += "," + part
    return {label: fields[key] for key, label in LABELS if fields.get(key)}


class AirportCollector(Collector):
    def __init__(self, device, options, config):
        super().__init__(device, options, config)
        self.name = str(options.get("name", device.name))  # as shown in AirPort Utility

    async def poll(self) -> CheckResult:
        async with AsyncZeroconf() as zeroconf:
            info = AsyncServiceInfo(SERVICE, f"{self.name}.{SERVICE}")
            # Returns False if only part of the record arrived; the TXT part is all we need.
            await info.async_request(zeroconf.zeroconf, 4000)
            facts = parse_airport(info.text or b"")
        if not facts:
            return CheckResult(ok=False, error=f"no AirPort named '{self.name}' answered on this network")
        return CheckResult(ok=True, facts=facts, vendor="apple")
