import asyncio
import struct

from homenms.collectors.sigenergy import SigenergyCollector
from homenms.config import Device

REGISTERS = {247: {}, 1: {}}


def put(unit, address, kind, value):
    data = struct.pack(f">{kind}", value)
    for i in range(0, len(data), 2):
        REGISTERS[unit][address + i // 2] = data[i:i + 2]


async def serve(reader, writer, refuse):
    while True:
        try:
            transaction, _, _, unit, function, start, count = struct.unpack(">HHHBBHH", await reader.readexactly(12))
        except asyncio.IncompleteReadError:
            return writer.close()
        assert function == 4  # never anything that writes
        if start in refuse:
            body = bytes([function | 0x80, 2])
        else:
            data = b"".join(REGISTERS[unit].get(start + i, b"\0\0") for i in range(count))
            body = bytes([function, len(data)]) + data
        writer.write(struct.pack(">HHHB", transaction, 0, len(body) + 1, unit) + body)


def poll(refuse=()):
    async def run():
        server = await asyncio.start_server(lambda r, w: serve(r, w, refuse), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        result = await SigenergyCollector(Device("b", "127.0.0.1"), {"port": port}, None).poll()
        server.close()
        return result
    return asyncio.run(run())


def test_readings_alarms_and_missing_registers():
    for address, kind, value in ((30004, "H", 1), (30005, "i", -1500), (30009, "H", 1), (30014, "H", 637), (30029, "H", 0b100),
                                 (30035, "i", 4000), (30037, "i", 1900), (30051, "H", 1), (30083, "I", 1808), (30087, "H", 1000),
                                 (30280, "H", 0xFFFF), (30284, "i", 600), (30286, "h", -25)):
        put(247, address, kind, value)
    put(1, 30500, "30s", b"SigenStor")
    result = poll()
    values = {m.key: m.value for m in result.metrics}
    assert result.ok and result.vendor == "sigenergy"
    assert (values["battery.charge"], values["battery.temperature"]) == (63.7, -2.5)
    assert [values[f"power.{k}"] for k in ("solar", "grid", "battery", "home")] == [4000, -1500, 1900, 600]
    assert result.facts["Model"] == "SigenStor" and result.facts["Battery capacity"] == "18.1 kWh"
    assert [a.text for a in result.alerts] == ["Running off-grid: the grid supply has failed", "Battery alarm: too hot"]

    partial = poll(refuse=(30280, 30566))  # older firmware: home use is worked out instead
    values = {m.key: m.value for m in partial.metrics}
    assert partial.ok and values["power.home"] == 600 and "energy.charged" not in values

    assert not poll(refuse=(30000,)).ok
