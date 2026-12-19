"""The computer this app runs on (a Raspberry Pi, say): CPU, memory, temperature, disks and network
traffic, read from Linux's /proc and /sys, so nothing needs installing. Readings over their limits
become alerts. Elsewhere (a Mac while developing) only the load and the disks can be read.

Network shares (the NAS's photos) can hang when the NAS is away, so they are measured on a thread
of their own, and one that hasn't answered isn't asked again until it does.
"""
import asyncio
import concurrent.futures
import os
import platform
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import SYSTEM_DEFAULTS
from .base import Alert, CheckResult, Collector, Metric
# Disks worth showing: real file systems and network shares, not the kernel's own.
DISKS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "zfs",
         "nfs", "nfs4", "cifs", "smb3"}
NETWORK_DISKS = {"nfs", "nfs4", "cifs", "smb3"}
SHARE_TIMEOUT = 3.0


def size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def duration(seconds: float) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days} d {hours} h" if days else f"{hours} h {rest // 60} min" if hours else f"{rest // 60} min"


def unescape(path: str) -> str:
    """/proc/mounts writes spaces and the like as \\040."""
    return path.encode().decode("unicode_escape") if "\\" in path else path


class SystemCollector(Collector):
    def __init__(self, device, options, config):
        super().__init__(device, options, config)
        self.root = Path(options.get("root") or "/")  # a stand-in /proc and /sys, for tests
        self.limits = {**SYSTEM_DEFAULTS, **(options.get("limits") or {})}
        self.database = Path(config.database)
        self.cpu: Optional[Tuple[float, float]] = None  # (busy, total) jiffies at the last poll
        self.counters: Dict[str, Tuple[int, float]] = {}
        self.shares = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="homenms-shares")
        self.waiting: Dict[str, "concurrent.futures.Future"] = {}  # network shares still being measured
        self.details: Dict[str, Any] = {}  # for the Server page: what the metrics can't hold

    def _read(self, *parts: str) -> Optional[str]:
        try:
            return (self.root.joinpath(*parts)).read_text(errors="replace")
        except OSError:
            return None

    # --- the readings ---

    def _cpu(self) -> Optional[float]:
        text = self._read("proc", "stat")
        if not text:
            return None
        fields = [float(x) for x in text.split("\n", 1)[0].split()[1:]]
        idle = fields[3] + (fields[4] if len(fields) > 4 else 0)  # idle and waiting for the disk
        busy, total = sum(fields[:8]) - idle, sum(fields[:8])
        before, self.cpu = self.cpu, (busy, total)
        if not before or total <= before[1]:
            return None
        return max(0.0, min(100.0, 100 * (busy - before[0]) / (total - before[1])))

    def _memory(self) -> Dict[str, float]:
        text = self._read("proc", "meminfo") or ""
        values = {}
        for line in text.splitlines():
            name, _, rest = line.partition(":")
            if rest.strip():
                values[name] = float(rest.split()[0]) * 1024  # kB
        return values

    def _temperature(self) -> Optional[float]:
        zones = sorted(self.root.joinpath("sys", "class", "thermal").glob("thermal_zone*"))
        chosen = next((z for z in zones if "cpu" in (self._read(str(z.relative_to(self.root)), "type") or "")), zones[0] if zones else None)
        text = self._read(str(chosen.relative_to(self.root)), "temp") if chosen else None
        try:
            return float(text.strip()) / 1000 if text else None
        except ValueError:
            return None

    def _interfaces(self) -> Dict[str, Tuple[int, int]]:
        """Bytes received and sent by each wired or Wi-Fi interface: not the loopback, Docker's and the like."""
        found = {}
        net = self.root.joinpath("sys", "class", "net")
        for line in (self._read("proc", "net", "dev") or "").splitlines()[2:]:
            name, _, rest = line.partition(":")
            name, numbers = name.strip(), rest.split()
            if name == "lo" or len(numbers) < 9 or (net.is_dir() and not (net / name / "device").exists()):
                continue
            found[name] = (int(numbers[0]), int(numbers[8]))
        return found

    def _rate(self, key: str, count: int, now: float) -> Optional[float]:
        before, self.counters[key] = self.counters.get(key), (count, now)
        if not before or count < before[0] or now <= before[1]:
            return None
        return (count - before[0]) * 8 / (now - before[1])

    def _mounts(self) -> List[Tuple[str, str, str]]:
        """(device, where, type) for each disk, once each: the same disk turns up again at bind mounts."""
        text = self._read("proc", "mounts")
        if text is None:  # not Linux: the disks holding the system and the database
            return [("system", "/", "local"), ("data", str(self.database.resolve().parent), "local")]
        seen: Dict[str, Tuple[str, str, str]] = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 3 or parts[2] not in DISKS:
                continue
            device, where = parts[0], unescape(parts[1])
            if device not in seen or len(where) < len(seen[device][1]):
                seen[device] = (device, where, parts[2])
        return sorted(seen.values(), key=lambda m: (m[1] != "/", m[1]))

    async def _disk(self, where: str, kind: str) -> Optional[os.statvfs_result]:
        if kind not in NETWORK_DISKS:
            try:
                return os.statvfs(where)
            except OSError:
                return None
        pending = self.waiting.get(where)
        if pending is None or pending.done():
            pending = self.waiting[where] = self.shares.submit(os.statvfs, where)
        try:
            # Shielded: a share that hangs is left to finish in its own time, not abandoned and asked again.
            found = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(pending)), SHARE_TIMEOUT)
        except asyncio.TimeoutError:
            raise TimeoutError(where) from None
        except OSError:
            return None
        self.waiting.pop(where, None)
        return found

    def _about(self) -> Dict[str, str]:
        model = (self._read("proc", "device-tree", "model") or "").strip("\x00\n ")
        release = {}
        for line in (self._read("etc", "os-release") or "").splitlines():
            key, _, value = line.partition("=")
            release[key] = value.strip().strip('"')
        uptime = self._read("proc", "uptime")
        status = self._read("proc", "self", "status") or ""
        rss = next((float(line.split()[1]) * 1024 for line in status.splitlines() if line.startswith("VmRSS:")), None)
        if rss is None and sys.platform == "darwin":
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS
        stored = sum(p.stat().st_size for p in self.database.parent.glob(self.database.name + "*") if p.is_file())
        about = {
            "Computer": socket.gethostname().split(".")[0],
            "Model": model or platform.machine(),
            "System": release.get("PRETTY_NAME") or f"{platform.system()} {platform.release()}",
            "Uptime": duration(float(uptime.split()[0])) if uptime else "",
            "Python": platform.python_version(),
            "App memory": size(rss) if rss else "",
            "Database": size(stored),
        }
        return {k: v for k, v in about.items() if v}

    # --- polling ---

    def _over(self, result: CheckResult, key: str, value: float, text: str) -> bool:
        limit = self.limits.get(key)
        if limit is None or value < float(limit):
            return False
        result.alerts.append(Alert(text.format(value=value, limit=float(limit))))
        return True

    async def poll(self) -> CheckResult:
        result = CheckResult(ok=True)
        now = time.monotonic()
        cpu = self._cpu()
        if cpu is not None:
            warn = self._over(result, "cpu", cpu, "CPU at {value:.0f}% (limit {limit:g}%)")
            result.metrics.append(Metric("cpu", "CPU", round(cpu, 1), "%", "general", warn))
        load = self._read("proc", "loadavg")
        loads = [float(x) for x in load.split()[:3]] if load else list(os.getloadavg()) if hasattr(os, "getloadavg") else []
        if loads:
            result.metrics.append(Metric("load", "Load (1 minute)", round(loads[0], 2), "", "load"))
        memory = self._memory()
        if memory.get("MemTotal"):
            total, available = memory["MemTotal"], memory.get("MemAvailable", memory.get("MemFree", 0))
            used = 100 * (total - available) / total
            warn = self._over(result, "memory", used, "Memory {value:.0f}% used (limit {limit:g}%)")
            result.metrics.append(Metric("memory", "Memory", round(used, 1), "%", "general", warn))
            self.details["memory"] = {"total": total, "used": total - available}
            if memory.get("SwapTotal"):
                swap = 100 * (memory["SwapTotal"] - memory.get("SwapFree", 0)) / memory["SwapTotal"]
                result.metrics.append(Metric("swap", "Swap", round(swap, 1), "%", "load"))
                self.details["swap"] = {"total": memory["SwapTotal"], "used": memory["SwapTotal"] - memory.get("SwapFree", 0)}
        temperature = self._temperature()
        if temperature is not None:
            warn = self._over(result, "temperature", temperature, "Temperature {value:.0f} °C (limit {limit:g} °C)")
            result.metrics.append(Metric("temperature", "Temperature", round(temperature, 1), "°C", "general", warn))

        stat = self._read("proc", "stat") or ""
        cores = sum(1 for line in stat.splitlines() if line[:3] == "cpu" and line[3:4].isdigit()) or os.cpu_count() or 1
        self.details["cores"] = cores
        self.details["load"] = loads

        traffic = self.limits.get("traffic")
        for name, (received, sent) in self._interfaces().items():
            speed = (self._read("sys", "class", "net", name, "speed") or "").strip()
            state = (self._read("sys", "class", "net", name, "operstate") or "up").strip()
            row = {"name": name, "description": name, "enabled": True, "state": state if state in ("up", "down") else "up",
                   "speed": int(speed) * 1e6 if speed.lstrip("-").isdigit() and int(speed) > 0 else None, "in": None, "out": None}
            for way, count in (("in", received), ("out", sent)):
                row[way] = self._rate(f"{name}.{way}", count, now)
                if row[way] is None:
                    continue
                result.metrics.append(Metric(f"if.{name}.{way}", f"{name} {way}", row[way], "bps", "interface"))
                if traffic is not None:
                    self._over(result, "traffic", row[way] / 1e6, f"{name} {'receiving' if way == 'in' else 'sending'}"
                               " {value:.0f} Mbit/s (limit {limit:g} Mbit/s)")
            result.interfaces.append(row)
        moving = [i for i in result.interfaces if i["in"] is not None]
        if moving:
            result.traffic_interface = max(moving, key=lambda i: (i["in"] or 0) + (i["out"] or 0))["name"]

        disks = []
        for device, where, kind in self._mounts():
            try:
                found = await self._disk(where, kind)
            except TimeoutError:
                disks.append({"where": where, "kind": kind, "error": "not answering"})
                result.alerts.append(Alert(f"Disk {where} isn't answering (is the share's server on?)"))
                continue
            if not found or not found.f_blocks:
                continue
            total = found.f_blocks * found.f_frsize
            free = found.f_bavail * found.f_frsize
            used = total - found.f_bfree * found.f_frsize
            percent = 100 * used / (used + free) if used + free else 0
            warn = self._over(result, "disk", percent, f"Disk {where} {{value:.0f}}% full (limit {{limit:g}}%)")
            result.metrics.append(Metric(f"storage.{where}", where, round(percent, 1), "%", "storage", warn))
            disks.append({"where": where, "kind": kind, "network": kind in NETWORK_DISKS, "total": total, "used": used,
                          "free": free, "percent": round(percent, 1), "over": warn})
        self.details["disks"] = disks
        self.details["about"] = self._about()
        result.facts.update({k: v for k, v in self.details["about"].items() if k in ("Model", "System", "Uptime")})
        if str(self.details["about"].get("Model", "")).startswith("Raspberry Pi"):
            result.vendor = "raspberrypi"
        if not self.root.joinpath("proc", "stat").exists():
            result.facts["Note"] = "CPU, memory, temperature and traffic can only be read on Linux"
        return result

    def close(self) -> None:
        self.shares.shutdown(wait=False, cancel_futures=True)
