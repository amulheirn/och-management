"""SNMP v1/v2c/v3: system info, interfaces, CPU/memory/disk, printer supplies, custom OIDs."""
import logging
import time
import warnings
from typing import Any, Dict, List, Optional, Tuple

from pyasn1.type import constraint
from pysnmp.hlapi.v3arch import asyncio as hlapi
from pysnmp.proto import rfc1902, rfc1905

from ..config import ConfigError
from .base import Alert, CheckResult, Collector, Metric

log = logging.getLogger(__name__)

# pysnmp's AES code uses a cryptography API that warns on every start; nothing we can act on.
warnings.filterwarnings("ignore", message=".*CFB.*")


def _accept_oversized_integers() -> None:
    """Agents with big disks send INTEGERs above 2^31 (net-snmp does this for storage sizes).

    pysnmp discards such a reply whole, which then looks like a timeout. Widen the range
    on the one type object used to decode incoming integer values.
    """
    spec = rfc1902.SimpleSyntax.componentType["integer-value"].asn1Object
    wide = constraint.ConstraintsIntersection(constraint.ValueRangeConstraint(-2**63, 2**64 - 1))
    spec.__dict__["subtypeSpec"] = wide
    spec._readOnly["subtypeSpec"] = wide


_accept_oversized_integers()

AUTH = {
    "md5": hlapi.usmHMACMD5AuthProtocol,
    "sha": hlapi.usmHMACSHAAuthProtocol,
    "sha224": hlapi.usmHMAC128SHA224AuthProtocol,
    "sha256": hlapi.usmHMAC192SHA256AuthProtocol,
    "sha384": hlapi.usmHMAC256SHA384AuthProtocol,
    "sha512": hlapi.usmHMAC384SHA512AuthProtocol,
}
PRIV = {
    "des": hlapi.usmDESPrivProtocol,
    "3des": hlapi.usm3DESEDEPrivProtocol,
    "aes": hlapi.usmAesCfb128Protocol,
    "aes192": hlapi.usmAesBlumenthalCfb192Protocol,
    "aes256": hlapi.usmAesBlumenthalCfb256Protocol,
    "aes192c": hlapi.usmAesCfb192Protocol,
    "aes256c": hlapi.usmAesCfb256Protocol,
}

SYS_DESCR, SYS_UPTIME, SYS_NAME, SYS_LOCATION = (f"1.3.6.1.2.1.1.{n}.0" for n in (1, 3, 5, 6))
IF_TABLE = "1.3.6.1.2.1.2.2.1"
IFX_TABLE = "1.3.6.1.2.1.31.1.1.1"
HR_CPU = "1.3.6.1.2.1.25.3.3.1.2"
HR_STORAGE = "1.3.6.1.2.1.25.2.3.1"
HR_RAM, HR_DISK = "1.3.6.1.2.1.25.2.1.2", "1.3.6.1.2.1.25.2.1.4"
UCD_MEM = "1.3.6.1.4.1.2021.4"
FORTIGATE = "1.3.6.1.4.1.12356.101.4.1"
SYS_OBJECT = "1.3.6.1.2.1.1.2.0"
# The maker's registered number, found in the device's SNMP identity.
ENTERPRISES = {"12356": "fortinet", "1602": "canon", "6574": "synology", "63": "apple"}
SYNOLOGY = "1.3.6.1.4.1.6574"
DISK_STATES = {1: "normal", 2: "ready but unused", 3: "not initialised", 4: "system partition failed", 5: "crashed"}
RAID_STATES = {1: "normal", 2: "repairing", 3: "migrating", 4: "expanding", 5: "deleting", 6: "creating", 7: "syncing",
               8: "checking parity", 9: "assembling", 10: "cancelling", 11: "degraded", 12: "crashed"}
AIRPORT = "1.3.6.1.4.1.63.501.3"
PRINTER_ERRORS = "1.3.6.1.2.1.25.3.5.1.2"
PRINTER_PAGES = "1.3.6.1.2.1.43.10.2.1.4"
PRINTER_SUPPLIES = "1.3.6.1.2.1.43.11.1.1"

LOOPBACK = 24
OPER = {1: "up", 2: "down", 3: "testing", 4: "unknown", 5: "dormant", 6: "not present", 7: "lower layer down"}
# hrPrinterDetectedErrorState, most significant bit of the first byte first
PRINTER_ERROR_BITS = [
    "Low paper", "Out of paper", "Low toner", "Out of toner", "Door open", "Paper jam", "Offline",
    "Service requested", "Input tray missing", "Output tray missing", "Cartridge missing",
    "Output tray nearly full", "Output tray full", "Input tray empty", "Maintenance overdue",
]
PSEUDO_MOUNTS = ("/dev", "/proc", "/sys", "/run", "/var/run")


class SnmpError(Exception):
    pass


def text(value: Any) -> str:
    if value is None:
        return ""
    raw = value.asOctets() if hasattr(value, "asOctets") else str(value).encode()
    return raw.decode("utf-8", "replace").replace("\x00", "").strip()


def number(value: Any) -> Optional[float]:
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return float(text(value))  # some agents return numbers as strings
        except ValueError:
            return None


def printer_errors(raw: bytes) -> List[str]:
    return [label for i, label in enumerate(PRINTER_ERROR_BITS)
            if i // 8 < len(raw) and raw[i // 8] & (0x80 >> i % 8)]


def duration(seconds: int) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    return f"{days}d {hours}h" if days else f"{hours}h {rest // 60}m"


class Rates:
    """Turn ever-increasing counters into per-second rates."""

    def __init__(self):
        self.last: Dict[str, Tuple[float, float]] = {}

    def update(self, key: str, value: float, now: float) -> Optional[float]:
        previous = self.last.get(key)
        self.last[key] = (value, now)
        # A decrease is a reboot or a 32-bit wrap: skip it rather than graph a false spike.
        if previous is None or value < previous[0] or now <= previous[1]:
            return None
        return (value - previous[0]) / (now - previous[1])


class SnmpCollector(Collector):
    def __init__(self, device, options, config):
        super().__init__(device, options, config)
        cred = config.credentials[options["credential"]]
        self.version = str(cred["version"])
        self.auth = self.make_auth(cred)
        self.bulk = self.version != "1" and options.get("bulk", True)
        # One engine per device: pysnmp keys v3 users by name within an engine, so a shared
        # engine would mix up devices using the same username with different passwords.
        self.engine = hlapi.SnmpEngine()
        self.target = None
        self.rates = Rates()
        self.traffic_interface = options.get("traffic_interface")

    @staticmethod
    def make_auth(cred):
        if str(cred["version"]) != "3":
            return hlapi.CommunityData(str(cred["community"]), mpModel=0 if str(cred["version"]) == "1" else 1)
        kwargs = {}
        for kind, table, default in (("auth", AUTH, "sha"), ("priv", PRIV, "aes")):
            if cred.get(f"{kind}_key"):
                name = str(cred.get(f"{kind}_protocol", default)).lower()
                if name not in table:
                    raise ConfigError(f"{kind}_protocol '{name}' must be one of {', '.join(table)}")
                kwargs[f"{kind}Key"] = str(cred[f"{kind}_key"])
                kwargs[f"{kind}Protocol"] = table[name]
        return hlapi.UsmUserData(str(cred["username"]), **kwargs)

    # --- protocol helpers -------------------------------------------------

    async def _request(self, command, *args):
        if self.target is None:
            try:
                self.target = await hlapi.UdpTransportTarget.create(
                    (self.device.host, int(self.options.get("port", 161))),
                    timeout=self.options.get("timeout", 3), retries=self.options.get("retries", 1))
            except Exception as exc:  # usually a DNS failure
                raise SnmpError(f"cannot resolve {self.device.host}: {exc}")
        error, status, _, binds = await command(
            self.engine, self.auth, self.target, hlapi.ContextData(), *args, lookupMib=False)
        if error:
            raise SnmpError(str(error))
        return int(status), binds

    async def get(self, *oids: str) -> Dict[str, Any]:
        """Values by OID; OIDs the device doesn't have are left out."""
        status, binds = await self._request(
            hlapi.get_cmd, *(hlapi.ObjectType(hlapi.ObjectIdentity(oid)) for oid in oids))
        if status:
            # v1 agents, and some sloppy v2 ones, fail the whole request over one bad OID.
            if len(oids) == 1:
                return {}
            found = {}
            for oid in oids:
                found.update(await self.get(oid))
            return found
        missing = (rfc1905.NoSuchObject, rfc1905.NoSuchInstance, rfc1905.EndOfMibView)
        return {str(oid): value for oid, value in binds if not isinstance(value, missing)}

    async def walk(self, root: str, limit: int = 2000) -> Dict[str, Any]:
        """Column values keyed by row index (the OID part after root)."""
        prefix = tuple(int(part) for part in root.split("."))
        current, rows = prefix, {}
        while len(rows) < limit:
            bind = hlapi.ObjectType(hlapi.ObjectIdentity(".".join(map(str, current))))
            if self.bulk:
                status, binds = await self._request(hlapi.bulk_cmd, 0, 20, bind)
            else:
                status, binds = await self._request(hlapi.next_cmd, bind)
            if status or not binds:
                break
            for oid, value in binds:
                oid = tuple(oid)
                # oid <= current guards against buggy agents that would loop forever.
                if oid[:len(prefix)] != prefix or oid <= current or isinstance(value, rfc1905.EndOfMibView):
                    return rows
                rows[".".join(map(str, oid[len(prefix):]))] = value
                current = oid
        return rows

    # --- polling ----------------------------------------------------------

    async def poll(self) -> CheckResult:
        result = CheckResult(ok=True)
        try:
            await self._system(result)
        except SnmpError as exc:
            return CheckResult(ok=False, error=str(exc))
        # Order matters: it's the order alerts and meters appear in on the dashboard.
        sections = [self._custom, self._interfaces, self._resources]
        if self.device.type == "printer":
            sections.insert(0, self._printer)
        elif self.device.type == "firewall":
            sections.insert(0, self._fortigate)
        elif self.device.type == "nas":
            sections.append(self._synology)
        elif self.device.type == "accesspoint":
            sections.insert(0, self._airport)
        for section in sections:
            try:
                await section(result)
            except SnmpError as exc:
                name = section.__name__.strip("_")
                log.warning("%s: %s section failed: %s", self.device.name, name, exc)
                result.alerts.append(Alert(f"SNMP {name} data incomplete: {exc}"))
        return result

    async def _system(self, result: CheckResult) -> None:
        values = await self.get(SYS_DESCR, SYS_UPTIME, SYS_NAME, SYS_LOCATION, SYS_OBJECT)
        if not values:
            raise SnmpError("device answered but returned no system data (check its SNMP view/permissions)")
        for label, oid in (("System name", SYS_NAME), ("Description", SYS_DESCR), ("Location", SYS_LOCATION)):
            if text(values.get(oid)):
                result.facts[label] = text(values[oid])
        uptime = number(values.get(SYS_UPTIME))
        if uptime is not None:
            result.facts["Uptime"] = duration(uptime / 100)
        result.facts["SNMP"] = f"v{self.version}"
        identity = str(values.get(SYS_OBJECT, "")).strip(".").split(".")
        if identity[:6] == ["1", "3", "6", "1", "4", "1"] and len(identity) > 6:
            result.vendor = ENTERPRISES.get(identity[6])

    async def _interfaces(self, result: CheckResult) -> None:
        descr = await self.walk(f"{IF_TABLE}.2")
        if not descr:
            return
        kinds = await self.walk(f"{IF_TABLE}.3")
        admin = await self.walk(f"{IF_TABLE}.7")
        oper = await self.walk(f"{IF_TABLE}.8")
        names = speeds = octets_in = octets_out = {}
        if self.version != "1":  # 64-bit counters don't exist in v1
            names = await self.walk(f"{IFX_TABLE}.1")
            octets_in = await self.walk(f"{IFX_TABLE}.6")
            octets_out = await self.walk(f"{IFX_TABLE}.10")
            speeds = {i: (number(v) or 0) * 1e6 for i, v in (await self.walk(f"{IFX_TABLE}.15")).items()}
        wide = bool(octets_in and octets_out)
        if not wide:
            octets_in = await self.walk(f"{IF_TABLE}.10")
            octets_out = await self.walk(f"{IF_TABLE}.16")
        if not any(speeds.values()):
            speeds = {i: number(v) or 0 for i, v in (await self.walk(f"{IF_TABLE}.5")).items()}
        now = time.monotonic()

        wanted = self.options.get("interfaces")
        totals = {}
        seen = set()
        for index, raw in descr.items():
            name = text(names.get(index)) or text(raw) or f"if{index}"
            if wanted:
                if name not in wanted and text(raw) not in wanted:
                    continue
            elif number(kinds.get(index)) == LOOPBACK:
                continue
            if name in seen:
                name = f"{name} #{index}"
            seen.add(name)
            state = OPER.get(number(oper.get(index)), "unknown")
            enabled = number(admin.get(index)) != 2
            row = {"name": name, "description": text(raw), "enabled": enabled, "state": state,
                   "speed": speeds.get(index) or None, "in": None, "out": None}
            for direction, table in (("in", octets_in), ("out", octets_out)):
                count = number(table.get(index))
                if count is None:
                    continue
                totals[name] = totals.get(name, 0) + count
                rate = self.rates.update(f"{name}.{direction}.{wide}", count, now)
                if rate is not None:
                    row[direction] = rate * 8
                    if state == "up":
                        result.metrics.append(Metric(
                            f"if.{name}.{direction}", f"{name} {direction}", rate * 8, "bps", "interface"))
            result.interfaces.append(row)
            if wanted and enabled and state != "up":
                result.alerts.append(Alert(f"Interface {name} is {state}"))
        for name in wanted or []:
            if not any(name in (row["name"], row["description"]) for row in result.interfaces):
                result.alerts.append(Alert(f"Interface {name} not found on device"))
        if self.traffic_interface is None and totals:
            # Pick once and stick with it, so the card's graph doesn't jump between ports.
            self.traffic_interface = max(totals, key=totals.get)
        result.traffic_interface = self.traffic_interface

    def _usage(self, result: CheckResult, key: str, label: str, value: float, limit: str, group="general"):
        warn = value >= self.device.thresholds[limit]
        result.metrics.append(Metric(key, label, round(value, 1), "%", group, warn))
        if warn:
            result.alerts.append(Alert(f"{label} at {value:.0f}%"))

    async def _resources(self, result: CheckResult) -> None:
        loads = [n for n in map(number, (await self.walk(HR_CPU)).values()) if n is not None]
        if loads:
            self._usage(result, "cpu", "CPU", sum(loads) / len(loads), "cpu")

        # total, available, buffers, cached
        memory_oids = [f"{UCD_MEM}.{n}.0" for n in (5, 6, 14, 15)]
        found = await self.get(*memory_oids)
        total, *free = (number(found.get(oid)) or 0 for oid in memory_oids)
        has_memory = total > 0 and memory_oids[1] in found
        if has_memory:
            self._usage(result, "memory", "Memory", max(0, 100 * (total - sum(free)) / total), "memory")

        kinds = await self.walk(f"{HR_STORAGE}.2")
        if not kinds:
            return
        labels = await self.walk(f"{HR_STORAGE}.3")
        sizes = await self.walk(f"{HR_STORAGE}.5")
        used = await self.walk(f"{HR_STORAGE}.6")
        for index, kind in kinds.items():
            size, amount = number(sizes.get(index)), number(used.get(index))
            if not size or amount is None:
                continue
            # Negative means the agent overflowed a signed 32-bit value.
            size, amount = (n + 2**32 if n < 0 else n for n in (size, amount))
            percent = 100 * amount / size
            label = text(labels.get(index)) or f"Storage {index}"
            if str(kind) == HR_RAM and not has_memory:
                has_memory = True
                self._usage(result, "memory", "Memory", percent, "memory")
            elif str(kind) == HR_DISK and not any(
                    label == m or label.startswith(m + "/") for m in PSEUDO_MOUNTS):
                self._usage(result, f"storage.{label}", label, percent, "storage", "storage")

    async def _fortigate(self, result: CheckResult) -> None:
        """FortiGates don't fill in the standard CPU/memory tables. Other makes return nothing here."""
        version, cpu, memory, sessions, rate = (f"{FORTIGATE}.{n}.0" for n in (1, 3, 4, 8, 11))
        found = await self.get(version, cpu, memory, sessions, rate)
        if text(found.get(version)):
            result.facts["Firmware"] = text(found[version])
        for key, label, oid in (("cpu", "CPU", cpu), ("memory", "Memory", memory)):
            if number(found.get(oid)) is not None:
                self._usage(result, key, label, number(found[oid]), key)
        for key, label, oid, unit in (("sessions", "Sessions", sessions, ""), ("session_rate", "New sessions", rate, "/s")):
            if number(found.get(oid)) is not None:
                result.metrics.append(Metric(key, label, number(found[oid]), unit))

    async def _airport(self, result: CheckResult) -> None:
        """Wi-Fi clients of an Apple AirPort (802.11n models). Other makes return nothing here."""
        uptime, count = f"{AIRPORT}.1.4.0", f"{AIRPORT}.2.1.0"
        found = await self.get(uptime, count)
        if number(found.get(count)) is None:
            return
        result.vendor = "apple"
        if number(found.get(uptime)):
            result.facts["Uptime"] = duration(number(found[uptime]))  # the standard one is nonsense on these
        result.clients = await self.airport_clients()
        result.metrics.append(Metric("clients", "Wi-Fi clients", len(result.clients)))

    async def airport_clients(self) -> List[Dict[str, Any]]:
        """An AirPort's Wi-Fi clients: MAC, signal (dBm), speed, seconds connected and band."""
        table = f"{AIRPORT}.2.2.1"
        macs, rates, joined, signals, speeds = [await self.walk(f"{table}.{n}") for n in (1, 3, 4, 6, 8)]
        return [{
            "mac": text(mac).lower(), "signal": number(signals.get(index)), "speed": number(speeds.get(index)),
            "connected": number(joined.get(index)),
            # Only 2.4 GHz has the 1-11 Mbps rates.
            "band": "2.4 GHz" if text(rates.get(index)).startswith("1(") or " 11" in text(rates.get(index)) else "5 GHz",
        } for index, mac in macs.items()]

    async def _synology(self, result: CheckResult) -> None:
        """Model, temperature, and the health of disks and volumes. Other makes of NAS return nothing here."""
        system, temperature, power, system_fan, cpu_fan, model, version = (
            f"{SYNOLOGY}.1.{n}.0" for n in ("1", "2", "3", "4.1", "4.2", "5.1", "5.3"))
        found = await self.get(system, temperature, power, system_fan, cpu_fan, model, version)
        if not text(found.get(model)):
            return
        result.vendor = "synology"
        result.facts["Model"] = text(found[model])
        if text(found.get(version)):
            result.facts["Firmware"] = text(found[version])
        if number(found.get(temperature)) is not None:
            result.metrics.append(Metric("temperature", "Temperature", number(found[temperature]), "°C"))
        for label, oid in (("System partition", system), ("Power supply", power), ("System fan", system_fan), ("CPU fan", cpu_fan)):
            if number(found.get(oid)) == 2:
                result.alerts.append(Alert(f"{label} has failed"))

        disks = await self.walk(f"{SYNOLOGY}.2.1.1.2")
        states = await self.walk(f"{SYNOLOGY}.2.1.1.5")
        degrees = await self.walk(f"{SYNOLOGY}.2.1.1.6")
        for index, raw in disks.items():
            name, state = text(raw) or f"Disk {index}", number(states.get(index))
            result.facts[name] = DISK_STATES.get(state, "unknown").capitalize()
            if number(degrees.get(index)):
                result.metrics.append(Metric(f"disk.{index}.temperature", f"{name} temperature", number(degrees[index]), "°C", "disk"))
            if state in (4, 5):
                result.alerts.append(Alert(f"{name}: {DISK_STATES[state]}"))
        volumes = await self.walk(f"{SYNOLOGY}.3.1.1.2")
        states = await self.walk(f"{SYNOLOGY}.3.1.1.3")
        for index, raw in volumes.items():
            name, state = text(raw) or f"Volume {index}", number(states.get(index))
            result.facts[name] = RAID_STATES.get(state, "unknown").capitalize()
            if state in (2, 11, 12):
                result.alerts.append(Alert(f"{name}: {RAID_STATES[state]}"))

    async def _printer(self, result: CheckResult) -> None:
        for raw in (await self.walk(PRINTER_ERRORS)).values():
            for message in printer_errors(raw.asOctets() if hasattr(raw, "asOctets") else b""):
                result.alerts.append(Alert(message))
        pages = [n for n in map(number, (await self.walk(PRINTER_PAGES)).values()) if n is not None and n >= 0]
        if pages:
            result.metrics.append(Metric("pages", "Pages printed", max(pages)))

        labels = await self.walk(f"{PRINTER_SUPPLIES}.6")
        capacity = await self.walk(f"{PRINTER_SUPPLIES}.8")
        levels = await self.walk(f"{PRINTER_SUPPLIES}.9")
        for index, raw in levels.items():
            label = text(labels.get(index)) or f"Supply {index}"
            level, full = number(raw), number(capacity.get(index))
            if level is None:
                continue
            if level == -3:  # "some left", the device can't say how much
                result.facts[label] = "Some remaining"
            elif level >= 0 and full and full > 0:
                percent = min(100.0, 100 * level / full)
                warn = percent <= self.device.thresholds["supply"]
                result.metrics.append(Metric(f"supply.{index}", label, round(percent, 1), "%", "supply", warn))
                if warn:
                    result.alerts.append(Alert(f"{label} at {percent:.0f}%"))

    async def _custom(self, result: CheckResult) -> None:
        for item in self.options.get("metrics") or []:
            oid = str(item["oid"]).lstrip(".")
            value = number((await self.get(oid)).get(oid))
            label = item["label"]
            if value is None:
                result.alerts.append(Alert(f"{label}: no numeric value at {oid}"))
                continue
            if item.get("counter"):
                value = self.rates.update(f"custom.{oid}", value, time.monotonic())
                if value is None:
                    continue
            value *= item.get("scale", 1)
            warn = value > item.get("warn_above", float("inf")) or value < item.get("warn_below", float("-inf"))
            result.metrics.append(Metric(f"custom.{oid}", label, value, item.get("unit", ""), warn=warn))
            if warn:
                result.alerts.append(Alert(f"{label} is {value:g}{item.get('unit', '')}"))

    def close(self) -> None:
        self.engine.close_dispatcher()
