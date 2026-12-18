"""ICMP reachability via the system ping binary (no root needed)."""
import asyncio
import re
import sys

from .base import Alert, CheckResult, Collector, Metric

LOSS = re.compile(r"([\d.]+)% packet loss")
AVERAGE = re.compile(r"= [\d.]+/([\d.]+)/")


def parse_ping(output: str) -> CheckResult:
    loss = LOSS.search(output)
    if not loss or float(loss.group(1)) >= 100:
        return CheckResult(ok=False, error="no reply to ping")
    percent = float(loss.group(1))
    result = CheckResult(ok=True, metrics=[Metric("ping.loss", "Packet loss", percent, "%", warn=percent > 0)])
    average = AVERAGE.search(output)
    if average:
        result.metrics.insert(0, Metric("ping.latency", "Latency", float(average.group(1)), "ms"))
    if percent > 0:
        result.alerts.append(Alert(f"{percent:.0f}% packet loss"))
    return result


class PingCollector(Collector):
    async def poll(self) -> CheckResult:
        timeout = "2000" if sys.platform == "darwin" else "2"  # ms on macOS, s on Linux
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "3", "-i", "0.3", "-W", timeout, self.device.host,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 15)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            raise
        if not out and err:
            return CheckResult(ok=False, error=err.decode(errors="replace").strip()[:200])
        return parse_ping(out.decode(errors="replace"))
