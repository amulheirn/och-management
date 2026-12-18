"""Whether a device is connected to its cloud service, judged from the firewall's traffic log.

For devices with no local interface that hold one connection open to their maker's servers, such
as X-Sense alarm hubs (MQTT, port 8883). If that connection drops, the maker's app stops getting
alerts, which is worth knowing. Needs a firewall in the config with a traffic log (page: traffic)
that includes interim logs for long sessions; FortiGates send these by default.
"""
import asyncio
import socket
import time
from typing import Any, Dict, Optional

from ..config import Config, Device
from ..sessions import SESSIONS
from .base import Alert, CheckResult, Collector


def minutes(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m} minute{'s' if m != 1 else ''}" if m < 120 else f"{m // 60} hours"


class CloudCollector(Collector):
    def __init__(self, device: Device, options: Dict[str, Any], config: Config):
        super().__init__(device, options, config)
        self.traffic = any(source.traffic for source in config.logs)
        self.address: Optional[str] = None

    async def poll(self) -> CheckResult:
        if not self.traffic:
            return CheckResult(ok=False, error="needs a firewall traffic log (a syslog log with page: traffic)")
        if self.address is None:
            try:
                found = await asyncio.get_running_loop().getaddrinfo(self.device.host, None, family=socket.AF_INET)
                self.address = found[0][4][0]
            except OSError as exc:
                return CheckResult(ok=False, error=f"cannot resolve {self.device.host}: {exc}")
        port = int(self.options.get("port", 8883))
        within = int(self.options.get("within", 600))
        service = str(self.options.get("service") or "its cloud")
        now, last = time.time(), SESSIONS.seen(self.address, port)
        if last is not None and now - last <= within:
            return CheckResult(ok=True, facts={"Cloud": f"Connected to {service}"})
        if last is None and now - SESSIONS.since < within:
            return CheckResult(ok=True, facts={"Cloud": "Checking…"})  # just started: give it time to show up
        gone = f"for {minutes(now - last)}" if last is not None else f"in the last {minutes(now - SESSIONS.since)}"
        return CheckResult(ok=True, facts={"Cloud": f"Not connected {gone}"},
                           alerts=[Alert(f"Not connected to {service} {gone}: its app may not get alerts")])
