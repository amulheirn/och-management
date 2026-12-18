"""Sigenergy home batteries (SigenStor), over Modbus TCP. Only ever reads.

The installer has to switch Modbus TCP on. Register numbers are from Sigenergy's Modbus
protocol document: unit 247 is the whole plant, and each inverter has its own unit (usually 1).
"""
import asyncio
import struct
from typing import Dict, List, Optional, Tuple

from .base import Alert, CheckResult, Collector, Metric

READ_INPUT = 4
PLANT = 247
TIMEOUT = 5
PLANT_BLOCKS = ((30000, 52), (30083, 15), (30216, 8), (30272, 2), (30280, 7))
INVERTER_BLOCKS = ((30500, 40), (30566, 8))
MISSING = {"H": 0xFFFF, "h": 0x7FFF, "I": 0xFFFFFFFF, "i": 0x7FFFFFFF, "Q": 0xFFFFFFFFFFFFFFFF}

MODES = {0: "Maximum self-consumption", 1: "AI", 2: "Time of use", 5: "Full feed-in", 6: "VPP", 7: "Remote control", 9: "Custom"}
STATES = {0: "Standby", 1: "Running", 2: "Fault", 3: "Shut down", 7: "Environment outside limits"}
ALARMS = {
    30027: ("Inverter", {0: "software version mismatch", 1: "low insulation resistance", 2: "too hot", 3: "equipment fault",
                         4: "grounding fault", 5: "solar string over-voltage", 6: "solar string connected backwards",
                         7: "solar string back-feeding", 8: "arc fault", 9: "grid power cut", 10: "grid over-voltage",
                         11: "grid under-voltage", 12: "grid over-frequency", 13: "grid under-frequency",
                         14: "grid voltage imbalance", 15: "DC in the output current"}),
    30028: ("Inverter", {0: "leakage current", 1: "communication problem", 2: "internal protection", 3: "arc detector self-test failed",
                         4: "off-grid protection", 5: "manual operation protection", 7: "wrong phase order",
                         8: "short circuit to earth", 9: "soft start failed"}),
    30029: ("Battery", {0: "software version mismatch", 1: "low insulation resistance", 2: "too hot", 3: "equipment fault",
                        4: "too cold", 5: "internal protection", 6: "thermal runaway"}),
    30030: ("Gateway", {0: "software version mismatch", 1: "too hot", 2: "equipment fault", 3: "leakage current while off-grid",
                        4: "neutral grounding fault", 5: "wrong grid phase order", 6: "wrong inverter phase order", 7: "grid phase lost"}),
    30280: ("System", {0: "gateway communication problem", 1: "meter communication problem", 2: "power sensor communication problem",
                       6: "export limit protection", 8: "generator failed to start", 10: "CLS fault"}),
}


class ModbusError(Exception):
    pass


class Registers:
    """Registers read so far, by number."""

    def __init__(self) -> None:
        self.words: Dict[int, bytes] = {}

    def add(self, start: int, data: bytes) -> None:
        for i in range(0, len(data), 2):
            self.words[start + i // 2] = data[i:i + 2]

    def number(self, address: int, kind: str, gain: float = 1) -> Optional[float]:
        """None if it wasn't read or the device marks it as not available."""
        words = [self.words.get(address + i) for i in range(struct.calcsize(f">{kind}") // 2)]
        if None in words:
            return None
        value = struct.unpack(f">{kind}", b"".join(words))[0]
        return None if value == MISSING[kind] else value / gain

    def text(self, address: int, count: int) -> str:
        raw = b"".join(self.words.get(address + i, b"") for i in range(count))
        return "".join(c for c in raw.split(b"\0")[0].decode("ascii", "replace") if c.isprintable()).strip()


async def read_registers(reader, writer, transaction: int, unit: int, start: int, count: int) -> bytes:
    writer.write(struct.pack(">HHHBBHH", transaction, 0, 6, unit, READ_INPUT, start, count))
    await writer.drain()
    got, _, length, _ = struct.unpack(">HHHB", await reader.readexactly(7))
    if got != transaction or not 3 <= length <= 254:
        raise OSError("the reply isn't Modbus")
    body = await reader.readexactly(length - 1)
    if body[0] & 0x80:
        raise ModbusError(f"register {start} refused (code {body[1]})")
    if len(body) != 2 + count * 2:
        raise OSError("the reply has the wrong length")
    return body[2:]


def interpret(plant: Registers, inverter: Registers) -> CheckResult:
    result = CheckResult(ok=True, vendor="sigenergy")

    def metric(key: str, label: str, value: Optional[float], unit: str, **extra) -> None:
        if value is not None:
            result.metrics.append(Metric(key, label, value, unit, **extra))

    solar, grid, battery = (plant.number(a, "i") for a in (30035, 30005, 30037))
    if plant.number(30004, "H") == 0:
        grid = None
        result.alerts.append(Alert("Grid sensor not connected"))
    home = plant.number(30284, "i")
    if home is None and None not in (solar, grid, battery):
        home = solar + grid - battery
    metric("battery.charge", "Battery charge", plant.number(30014, "H", 10), "%")
    metric("power.solar", "Solar", solar, "W", group="power")
    metric("power.home", "Home", home, "W", group="power")
    metric("power.battery", "Battery", battery, "W", group="power", ways=["charging", "discharging"])
    metric("power.grid", "Grid", grid, "W", group="power", ways=["importing", "exporting"])
    metric("energy.solar", "Solar today", plant.number(30272, "I", 100), "kWh", group="energy")
    metric("energy.home", "Used today", plant.number(30092, "I", 100), "kWh", group="energy")
    metric("energy.charged", "Charged today", inverter.number(30566, "I", 100), "kWh", group="energy")
    metric("energy.discharged", "Discharged today", inverter.number(30572, "I", 100), "kWh", group="energy")
    metric("battery.temperature", "Battery temperature", plant.number(30286, "h", 10), "°C")
    metric("battery.health", "Battery health", plant.number(30087, "H", 10), "%", group="health")

    off_grid, state = plant.number(30009, "H"), plant.number(30051, "H")
    facts: List[Tuple[str, Optional[str]]] = [
        ("Model", inverter.text(30500, 15)), ("Firmware", inverter.text(30525, 15)),
        ("State", STATES.get(state)), ("Operating mode", MODES.get(plant.number(30003, "H"))),
        ("Grid", {0: "Connected", 1: "Off-grid (automatic)", 2: "Off-grid (manual)"}.get(off_grid))]
    for label, address, kind in (("Battery capacity", 30083, "I"), ("Imported in total", 30216, "Q"), ("Exported in total", 30220, "Q")):
        value = plant.number(address, kind, 100)
        facts.append((label, None if value is None else f"{value:,.1f} kWh"))
    result.facts = {label: value for label, value in facts if value}

    if off_grid in (1, 2):
        result.alerts.append(Alert("Running off-grid: " + ("the grid supply has failed" if off_grid == 1 else "switched off-grid by hand")))
    if state in (2, 7):
        result.alerts.append(Alert(f"System state: {STATES[state].lower()}"))
    for address, (part, names) in ALARMS.items():
        bits = int(plant.number(address, "H") or 0)
        result.alerts += [Alert(f"{part} alarm: {names.get(bit, f'code {address}.{bit}')}") for bit in range(16) if bits >> bit & 1]
    return result


class SigenergyCollector(Collector):
    async def poll(self) -> CheckResult:
        try:
            return await asyncio.wait_for(self._poll(), TIMEOUT * 3)
        except asyncio.TimeoutError:
            return CheckResult(ok=False, error="no reply over Modbus")
        except asyncio.IncompleteReadError:
            return CheckResult(ok=False, error="the device closed the Modbus connection")
        except (ModbusError, OSError) as exc:
            return CheckResult(ok=False, error=f"Modbus: {exc}")

    async def _poll(self) -> CheckResult:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.device.host, int(self.options.get("port", 502))), TIMEOUT)
        try:
            plant, inverter = Registers(), Registers()
            blocks = [(plant, PLANT, *b) for b in PLANT_BLOCKS]
            blocks += [(inverter, int(self.options.get("inverter", 1)), *b) for b in INVERTER_BLOCKS]
            for n, (registers, unit, start, count) in enumerate(blocks):
                try:
                    registers.add(start, await read_registers(reader, writer, n + 1, unit, start, count))
                except ModbusError:
                    if n == 0:  # older firmware lacks some later registers, but always has these
                        raise
            return interpret(plant, inverter)
        finally:
            writer.close()
