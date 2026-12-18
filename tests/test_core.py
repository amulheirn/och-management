import asyncio
import hashlib
import socket
import time

import pytest
from fastapi.testclient import TestClient

from homenms.collectors.bonjour import parse_airport
from homenms.collectors import CheckResult, netgear
from homenms.collectors.netgear import NetgearCollector
from homenms.collectors.ping import parse_ping
from homenms.collectors.snmp import Rates, printer_errors
from homenms.config import Config, ConfigError, Device, LogSource, load_config
from homenms.db import Store
from homenms.hosts import Hosts
from homenms.logs import LogManager, LogStore, parse_levels, parse_syslog, ssh_command
from homenms.names import Addresses, Names, is_vpn, parse_owner
from homenms.talkers import Talkers
from homenms.web import create_app

CONFIG = """
credentials:
  v3: {version: 3, username: u, auth_key: "${NMS_TEST_KEY}", priv_key: longenough}
devices:
  - name: fw
    host: 127.0.0.1
    type: firewall
    checks: {snmp: {credential: v3, port: 1, timeout: 0.1, retries: 0}}
    logs: [{type: syslog, page: traffic}]
"""


def write(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def test_env_expansion_keeps_special_characters(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_TEST_KEY", 'p: "#{x}$')
    assert load_config(write(tmp_path, CONFIG)).credentials["v3"]["auth_key"] == 'p: "#{x}$'


@pytest.mark.parametrize("old,new,message", [
    ("${NMS_TEST_KEY}", "${NMS_TEST_UNSET}", "NMS_TEST_UNSET"),
    ("${NMS_TEST_KEY}", "short", "8 characters"),
    ("credential: v3", "credential: nope", "credential"),
    ("type: firewall", "type: toaster", "type must be"),
    ("{type: syslog, page: traffic}", "{type: ssh}", "exactly one"),
])
def test_bad_config_is_explained(tmp_path, monkeypatch, old, new, message):
    monkeypatch.setenv("NMS_TEST_KEY", "longenough")
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, CONFIG.replace(old, new)))


def test_rates_skip_first_sample_and_resets():
    rates = Rates()
    assert rates.update("k", 100, 0) is None
    assert rates.update("k", 300, 10) == 20
    assert rates.update("k", 50, 20) is None
    assert rates.update("k", 150, 30) == 10


def test_oversized_integers_decode():
    from pyasn1.codec.ber import decoder
    from pysnmp.proto import rfc1905
    # VarBind 1.3.6 = INTEGER 3804423266, beyond signed 32-bit
    packet = bytes.fromhex("300b06022b06020500e2c2b862")
    bind, _ = decoder.decode(packet, asn1Spec=rfc1905.VarBind())
    assert int(bind[1].getComponent().getComponent().getComponent()) == 0xE2C2B862


def test_printer_error_bits():
    assert printer_errors(b"\x24\x04") == ["Low toner", "Paper jam", "Input tray empty"]
    assert printer_errors(b"\x00") == []


def test_parse_ping():
    mac = "3 packets transmitted, 2 packets received, 33.3% packet loss\nround-trip min/avg/max/stddev = 1.0/2.5/3.0/0.1 ms"
    linux = "3 packets transmitted, 3 received, 0% packet loss, time 402ms\nrtt min/avg/max/mdev = 1.0/2.5/3.0/0.1 ms"
    assert parse_ping(mac).metrics[0].value == parse_ping(linux).metrics[0].value == 2.5
    assert parse_ping(mac).alerts and not parse_ping(linux).alerts
    assert not parse_ping("3 packets transmitted, 0 received, 100% packet loss").ok


def test_parse_syslog():
    assert parse_syslog(b"<134>Dec 17 14:00:00 filterlog[12]: block in\n") == (6, "filterlog[12]: block in")
    assert parse_syslog(b'<11>1 2026-12-17T14:00:00Z fw app 99 - [a b="]"] it broke') == (3, "app[99]: it broke")
    assert parse_syslog(b"<12>1 2026-12-17T14:00:00Z fw app - - - hi") == (4, "app: hi")
    assert parse_syslog(b"no header \x1b[31mred\x1b[0m") == (None, "no header red")


def test_ssh_command_quotes_paths():
    source = LogSource("a/b", "a", "b", "ssh", "box", {"file": "/var/log/x; rm -rf"})
    assert ssh_command(source, 5)[-3:] == ["--", "box", "tail -n 5 -F '/var/log/x; rm -rf'"]


def test_log_query_paging_search_and_prune(tmp_path):
    store = LogStore(tmp_path / "t.db")
    store.write([("s", i, 3 if i == 5 else 6, f"line {i} 100%" if i % 2 else f"Other {i}") for i in range(10)])
    store.write([("x", 1, 6, "line elsewhere")])
    ids = [r["id"] for r in store.query("s", limit=3)]
    assert ids == [8, 9, 10]
    assert [r["id"] for r in store.query("s", before=8, limit=2)] == [6, 7]
    assert [r["id"] for r in store.query("s", after=3, limit=2)] == [4, 5]
    assert len(store.query("s", "LINE 0%")) == 5
    assert store.query("s", "_ine") == []
    assert [r["message"] for r in store.query("s", severity=4)] == ["line 5 100%"]
    store.write([("s", 20, None, "no level")])
    assert [r["message"] for r in store.query("s", levels=[3])] == ["line 5 100%", "no level"]
    assert len(store.query("s", levels=[6])) == 10 and [r["message"] for r in store.query("s", levels=[])] == ["no level"]
    store.query("s", "x", levels=[0, 7])  # placeholders and words together
    store.prune("s", keep=4)
    assert len(store.query("s")) == 4 and len(store.query("x")) == 1


def test_parse_levels():
    assert parse_levels(None) is None and parse_levels("") is None and parse_levels("none") == []
    assert parse_levels("6,1,1,4") == [1, 4, 6]
    for bad in ("8", "-1", "a", "1,,2"):
        with pytest.raises(ValueError):
            parse_levels(bad)


def test_history_buckets(tmp_path):
    store = Store(tmp_path / "t.db")
    for ts, value in ((100, 2), (110, 0), (160, 2)):
        store.write("d", ts, {"status": value})
    assert store.history("d", ["status"], 0, 60)["status"] == [[60, 1.0], [120, 2.0]]
    assert store.history("d", ["status"], 0, 60, worst=True)["status"] == [[60, 0.0], [120, 2.0]]


def test_app_end_to_end(tmp_path, monkeypatch):
    """Unreachable device is reported down; syslog sent over UDP is searchable; no secrets leak."""
    monkeypatch.setenv("NMS_TEST_KEY", "sekrit-key")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = load_config(write(tmp_path, CONFIG + f"syslog: {{host: 127.0.0.1, port: {port}}}\n"))
    with TestClient(create_app(config, tmp_path / "config.yaml")) as client:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(b"<131>blocked <script>", ("127.0.0.1", port))
        deadline = time.time() + 10
        while time.time() < deadline:
            device = client.get("/api/devices").json()["devices"][0]
            rows = client.get("/api/logs", params={"source": "fw/syslog", "q": "BLOCKED"}).json()
            if rows and device["status"] != "pending":
                break
            time.sleep(0.2)
        assert device["status"] == "down" and device["alerts"]
        assert rows[0]["message"] == "blocked <script>" and rows[0]["severity"] == 3
        assert "sekrit" not in client.get("/api/devices").text + client.get("/api/logs/sources").text
        assert client.get("/").status_code == client.get("/static/common.js").status_code == 200
        assert client.get("/api/history", params={"device": "x", "metric": "y"}).status_code == 404


def test_airport_txt_with_comma_in_network_name():
    record = b"waMA=7C-D1,raNm=Our, House,raCh=6,rCh2=108,syVs=7.8.1"
    assert parse_airport(bytes([len(record)]) + record) == {
        "Network name": "Our, House", "2.4 GHz channel": "6", "5 GHz channel": "108", "Firmware": "7.8.1"}


def forti(**fields):
    base = dict(type='"traffic"', subtype='"forward"', srcip="192.168.10.5", srcname='"Den TV"', srcintfrole='"lan"',
                dstip="203.0.113.9", sessionid=1, action='"close"', service='"HTTPS"', sentbyte=0, rcvdbyte=0)
    return "date=2026-12-17 " + " ".join(f"{k}={v}" for k, v in {**base, **fields}.items())


def test_talkers_count_each_byte_once(tmp_path):
    talkers = Talkers(tmp_path / "t.db")
    now = 1000
    # A long session: two running totals, then the close.
    talkers.record("fw", forti(action='"accept"', sentbyte=10, rcvdbyte=100), now)
    talkers.record("fw", forti(action='"accept"', sentbyte=30, rcvdbyte=300), now)
    talkers.flush()
    talkers.record("fw", forti(sentbyte=40, rcvdbyte=400), now)
    # Explicit deltas win over totals.
    talkers.record("fw", forti(sessionid=2, sentbyte=999, rcvdbyte=999, sentdelta=1, rcvddelta=2), now)
    # Inbound port forward: the inside host is the client, and directions flip.
    talkers.record("fw", forti(srcip="203.0.113.7", srcname='""', srcintfrole='"wan"', dstip="192.168.10.4",
                               sessionid=3, sentbyte=5, rcvdbyte=50), now)
    talkers.record("fw", forti(subtype='"local"', sentbyte=10**9), now)
    talkers.flush()
    top = talkers.top("fw", 0)
    assert top["client"] == [{"key": "192.168.10.5", "name": "Den TV", "down": 402, "up": 41},
                             {"key": "192.168.10.4", "name": None, "down": 5, "up": 50}]
    assert [d["key"] for d in top["destination"]] == ["203.0.113.9", "203.0.113.7"]
    assert top["application"] == [{"key": "HTTPS", "name": None, "down": 407, "up": 91}]
    assert talkers.top("fw", 2000)["client"] == []


def test_flows_between_interfaces(tmp_path):
    talkers = Talkers(tmp_path / "t.db")
    lan, wan, lab = ('"lan"', '"wan"', '"lab"')
    talkers.record("fw", forti(srcintf=lan, dstintf=wan, dstip="8.8.8.8", hostname='"example.com"', sentbyte=10, rcvdbyte=100), 1000)
    # Opened from the other side: still the same pair, with directions kept straight.
    talkers.record("fw", forti(srcintf=wan, dstintf=lan, srcip="203.0.113.7", srcname='""', dstip="192.168.10.4",
                               srcintfrole='"wan"', sessionid=2, sentbyte=5, rcvdbyte=50), 1000)
    talkers.record("fw", forti(srcintf=lab, dstintf=lan, srcip="192.168.20.2", srcname='""', dstip="192.168.10.5",
                               sessionid=3, sentbyte=7, rcvdbyte=3), 2000)
    talkers.record("fw", forti(srcintf=lab, dstintf=lab, sessionid=4, sentbyte=1, rcvdbyte=1), 2000)
    talkers.flush()
    assert talkers.pairs("fw", 0) == [{"a": "lan", "b": "wan", "ab": 60, "ba": 105}, {"a": "lab", "b": "lan", "ab": 7, "ba": 3},
                                      {"a": "lab", "b": "lab", "ab": 2, "ba": 0}]
    seen = talkers.between("fw", "wan", "lan", 0, 300)
    assert [(r["key"], r["sent"], r["received"]) for r in seen["near"]] == [("example.com", 100, 10), ("203.0.113.7", 5, 50)]
    assert [(r["key"], r["sent"], r["received"]) for r in seen["far"]] == [("192.168.10.5", 100, 10), ("192.168.10.4", 5, 50)]
    assert seen["series"] == [[900, 105, 60]] and seen["first"] == 900
    everything = talkers.between("fw", "lan", None, 0, 300)
    assert everything["series"] == [[900, 60, 105], [1800, 3, 7]]
    assert [r["sent"] for r in talkers.between("fw", "lab", "lab", 0, 300)["application"]] == [2]
    talkers.prune(1500)
    assert len(talkers.pairs("fw", 0)) == 2


def test_flows_backfilled_once_from_stored_logs(tmp_path):
    path = tmp_path / "t.db"
    LogStore(path).write([("fw/syslog", 1000, 5, forti(srcintf='"lan"', dstintf='"wan"', sentbyte=10, rcvdbyte=100))])
    for _ in range(2):
        talkers = Talkers(path)
        talkers.backfill({"fw/syslog": "fw"})
        assert talkers.pairs("fw", 0) == [{"a": "lan", "b": "wan", "ab": 10, "ba": 100}]
        assert talkers.top("fw", 0)["client"] == []
        talkers.close()


def test_flow_api(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_TEST_KEY", "long-enough-key")
    path = write(tmp_path, CONFIG)
    config = load_config(path)
    LogStore(config.database).write([("fw/syslog", time.time(), 5, forti(srcintf='"lan"', dstintf='"wan"', sentbyte=10, rcvdbyte=100))])
    with TestClient(create_app(config, path)) as client:
        found = client.get("/api/flows").json()[0]
        assert found["pairs"] == [{"a": "lan", "b": "wan", "ab": 10, "ba": 100}]
        assert found["interfaces"] == [{"name": "lan", "state": None}, {"name": "wan", "state": None}]
        detail = client.get("/api/flows/detail", params={"source": "fw/syslog", "a": "wan", "b": "lan"}).json()
        assert detail["total"] == {"sent": 100, "received": 10} and detail["sent"][-1][1] > 0
        assert client.get("/api/flows/detail", params={"source": "fw/syslog", "a": "x"}).json()["total"] == {"sent": 0, "received": 0}
        assert client.get("/api/flows/detail", params={"source": "nope", "a": "x"}).status_code == 404


def test_hosts_are_named_from_logs(tmp_path):
    path = tmp_path / "t.db"
    LogStore(path).write([("fw/syslog", 1000, 5, forti(srcmac='"00:0b:00:00:00:01"', srchwvendor='"Apple"', srcfamily='"iPhone"'))])
    hosts = Hosts(path)
    hosts.backfill(["fw/syslog"])
    assert hosts.describe("0:B:0:0:0:1") == {"ip": "192.168.10.5", "name": "Den TV", "kind": "Apple iPhone"}
    hosts.learn_line(forti(srcmac='"00:0b:00:00:00:01"', srcname='"0eba-random"'), 2000)  # another of its names
    hosts.learn_line(forti(srcmac='"00:0b:00:00:00:02"', srcintfrole='"wan"'), 2000)  # only the next router
    hosts.learn_line('date=2026-12-17 type="event" mac="00:0B:00:00:00:03" ip=192.168.10.7 hostname="N/A"', 2000)
    assert hosts.describe("00:0b:00:00:00:01")["name"] == "Den TV"
    assert hosts.describe("00:0b:00:00:00:02")["ip"] is None
    assert hosts.describe("00:0b:00:00:00:03") == {"ip": "192.168.10.7", "name": None, "kind": None}
    hosts.learn_line(forti(srcmac='"00:0b:00:00:00:01"', srcname='"Attic TV"'), 1000 + 8 * 86400)  # renamed
    hosts.flush()
    assert Hosts(path).describe("00:0b:00:00:00:01")["name"] == "Attic TV"
    hosts.prune(3000)
    assert hosts.describe("00:0b:00:00:00:03")["ip"] is None


def test_netgear_discovery():
    class Switch(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            assert data[1] == 1  # only ever reads
            header = data[:1] + b"\x02" + data[2:32]
            wrong = header[:22] + b"\0\0" + header[24:]
            for start in (wrong, header):
                self.transport.sendto(start + b"\0\x01\0\x06GS908E" + b"\0\x03\0\x04Den\0" + b"\xff\xff\0\0", addr)

    async def run():
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Switch, local_addr=("127.0.0.1", 0))
        port = transport.get_extra_info("sockname")[1]
        result = await NetgearCollector(Device("s", "127.0.0.1"), {"port": port}, None).poll()
        transport.close()
        return result
    result = asyncio.run(run())
    assert result.ok and result.facts == {"Model": "GS908E", "Name on the switch": "Den"}
    assert netgear.parse(b"junk", 1) == {}


def switch_page(number, name, state, speed):
    return (f'<li class="list_item index_li"><span class=" pull-right"><span class="">{state}</span></span>'
            f'<input type="hidden" class="port" value="{number}"><input type="hidden" class="portName" value="{name}">'
            f'<input type="hidden" class="LinkedSpeed" value="{speed}"></li>')


def test_netgear_ports_and_rates():
    page = switch_page(1, "Cam &amp; bell", "UP", "100M full") + switch_page(2, "", "AVAILABLE", "No Speed")
    stats = "".join(f"<li><span>{n}</span><span>{a}</span><span>{b}</span><span>{c}</span></li>" for n, a, b, c in ((1, 10, 20, 3), (2, 0, 0, 0)))
    one, two = netgear.parse_ports(page, stats)
    assert one == {"number": 1, "name": "Cam & bell", "state": "UP", "speed": 1e8, "in": 10, "out": 20, "errors": 3}
    assert two["speed"] is None and two["state"] == "AVAILABLE"

    collector = NetgearCollector(Device("s", "127.0.0.1"), {}, None)
    def at(now, received, sent, speed=1e9):
        return collector.rates([{"number": 1, "speed": speed, "in": received, "out": sent}], now)
    assert at(100, 2**32 - 500, 1000) == {}
    assert at(110, 500, 2000) == {"Port 1.in": 800, "Port 1.out": 800}  # "in" wrapped
    assert at(120, 0, 0) == {}                                          # cleared
    assert at(130, 10**9, 1000, speed=1e8) == {"Port 1.out": 800}       # impossible for a 100 Mbps link


def test_netgear_web_login():
    import http.server
    import threading
    seen = []

    class Web(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, cookie=None):
            self.send_response(200)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            seen.append(("GET", self.path))
            self.reply("<input type=hidden id='rand' value='12345' disabled>" if self.path == "/login.cgi"
                       else switch_page(1, "", "UP", "1000M full"))

        def do_POST(self):
            seen.append(("POST", self.path))
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            good = body == "password=" + hashlib.md5(b"a1b2c345").hexdigest()
            self.reply("" if good else "Invalid Password", "SID=1" if good else None)

    server = http.server.HTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        def ports(password):
            config = Config(devices=[], database=None, credentials={"w": {"version": "web", "password": password}})
            collector = NetgearCollector(Device("s", "127.0.0.1"), {"credential": "w", "web_port": server.server_port}, config)
            async def run():
                result = CheckResult(ok=True)
                errors = 0
                for _ in range(2):
                    try:
                        await collector._ports(result)
                    except netgear.WrongPassword:
                        errors += 1
                return result, errors
            return asyncio.run(run())
        result, errors = ports("abc")
        assert not errors and result.interfaces[0]["speed"] == 1e9
        # The only things ever posted are the login and the logout.
        assert {path for method, path in seen if method == "POST"} == {"/login.cgi", "/logout.cgi"}
        seen.clear()
        assert ports("nope")[1] == 2 and seen.count(("POST", "/login.cgi")) == 1  # a bad password is tried once
    finally:
        server.shutdown()


def test_public_addresses_get_names():
    asked = []
    names = Names(lambda address: asked.append(address) or {"8.8.8.8": "dns.google"}.get(address))
    owners = Names(lambda address: {"8.8.8.8": "Google", "9.9.9.9": "Cato Networks"}.get(address))
    addresses = Addresses(names, owners)
    rows = [{"key": k, "name": n} for k, n in (("8.8.8.8", None), ("9.9.9.9", None), ("1.1.1.1", "known"), ("192.168.1.5", None), ("site.example", None))]
    addresses.label(rows, [])
    deadline = time.time() + 5
    while (len(names.known) < 2 or len(owners.known) < 3) and time.time() < deadline:
        time.sleep(.01)
    found = addresses.label(rows, [])
    assert [r["name"] for r in found] == ["dns.google", None, "known", None, None]
    assert [r["owner"] for r in found] == ["Google", "Cato Networks", None, None, None]
    assert [r["vpn"] for r in found] == [False, True, False, False, False]
    assert sorted(asked) == ["8.8.8.8", "9.9.9.9"]  # each once, and nothing private


def test_whois_owner():
    def owner(text):
        return parse_owner(f"AS | IP | BGP Prefix | CC | Registry | Allocated | AS Name\n1 | 8.8.8.8 | 8.8.8.0/24 | US | arin | 2000-01-01 | {text}\n")
    assert owner("CATON - CATO NETWORKS LTD, IL") == "Cato Networks"
    assert owner("FASTLY - Fastly, Inc., US") == "Fastly"
    assert owner("AMAZON-02 - Amazon.com, Inc., US") == "Amazon.com"
    assert owner("AKAMAI-ASN1 - Akamai International B.V., NL") == "Akamai International"
    assert owner("IONOS-AS - IONOS SE, DE") == "IONOS"
    assert parse_owner("") is None and parse_owner("NA | 8.8.8.8 | NA | | other | | NA") is None
    assert is_vpn("9.9.9.9", None, ["9.9.9.0/24"]) and is_vpn("9.9.9.9", "Acme Remote", ["acme"]) and not is_vpn("9.9.9.9", "Quad9", ["8.8.8.8"])


def test_energy_allocation_and_fit(tmp_path):
    import datetime as dt
    from homenms.energy import allocate, day_bounds, day_energy
    # 555 W of sun: 454 W to the home, 101 W into the battery; the grid's 2 W of export has no source left.
    assert allocate(555, 104, -2, 454) == {("solar", "home"): 454, ("solar", "battery"): 101}
    # Night: the battery serves the home first and the grid makes up the rest.
    assert allocate(0, -300, 200, 500) == {("battery", "home"): 300, ("grid", "home"): 200}
    assert allocate(0, 3000, 3400, 400) == {("grid", "home"): 400, ("grid", "battery"): 3000}

    store = Store(tmp_path / "t.db")
    day = dt.date(2026, 12, 17)
    start, _ = day_bounds(day)
    # Readings for the last six hours only: 1 kW from the grid to the home.
    for ts in range(start + 18 * 3600, start + 24 * 3600, 30):
        store.write("b", ts, {"power.solar": 0, "power.battery": 0, "power.grid": 1000, "power.home": 1000,
                              "energy.solar": 2.0, "energy.home": 20.0, "energy.charged": 10.0, "energy.discharged": 8.0})
    result = day_energy(store.conn, "b", day, now=start + 30 * 3600)
    assert result["covered"] == pytest.approx(0.25, abs=0.01)
    flows = {(f["from"], f["to"]): f["kwh"] for f in result["flows"]}
    # Agrees with the battery's own totals, and the grid balances the rest.
    assert result["sources"]["solar"] == pytest.approx(2.0, abs=0.01)
    assert result["sources"]["battery"] == pytest.approx(8.0, abs=0.01)
    assert result["uses"]["home"] == pytest.approx(20.0, abs=0.01)
    assert result["uses"]["battery"] == pytest.approx(10.0, abs=0.01)
    assert result["sources"]["grid"] - result["uses"]["grid"] == pytest.approx(20 + 10 - 2 - 8, abs=0.02)
    assert flows[("grid", "home")] >= 6 * 0.99 and ("battery", "battery") not in flows
    assert day_energy(store.conn, "b", dt.date(2026, 12, 10))["flows"] == []


def test_tv_facts_and_off_status(tmp_path):
    from homenms.collectors.webos import PERMISSIONS, describe, registration
    from homenms.poller import DevicePoller
    # Pairing only ever asks to read.
    assert all(p.startswith("READ_") for p in PERMISSIONS)
    assert registration("k")["payload"]["client-key"] == "k" and "client-key" not in registration(None)["payload"]
    software = {"product_name": "webOSTV 7.0", "major_ver": "23", "minor_ver": "25.55"}
    on, facts = describe({"state": "Active"}, {"appId": "com.webos.app.hdmi4"}, {"netflix": "Netflix"},
                         {"com.webos.app.hdmi4": "Nintendo Switch"}, None, {"modelName": "OLED48C26LB"}, software)
    assert on and facts == {"Power": "On", "Showing": "Nintendo Switch", "Model": "OLED48C26LB", "Software": "webOS 7.0", "Firmware": "23.25.55"}
    on, facts = describe({"state": "Active"}, {"appId": "com.webos.app.livetv"}, {}, {}, {"channelNumber": "1", "channelName": "BBC ONE"}, None, None)
    assert facts["Showing"] == "Live TV · 1 BBC ONE"
    on, facts = describe({"state": "Active Standby"}, {"appId": "netflix"}, {"netflix": "Netflix"}, {}, None, None, None)
    assert not on and facts == {"Power": "Standby"}
    on, facts = describe({"state": "Screen Saver"}, {"appId": "com.webos.app.home"}, {}, {}, None, None, None)
    assert on and facts == {"Power": "Screen saver", "Showing": "Home screen"}

    config = load_config(write(tmp_path, """
devices:
  - {name: TV, type: tv, host: 192.0.2.1, checks: {webos: {key: k}}}
  - {name: Box, type: other, host: 192.0.2.2, checks: {webos: {key: k}}}
"""))
    results = iter([CheckResult(ok=False, error="no reply from the TV (switched off?)"), CheckResult(ok=True, asleep=True, facts={"Power": "Standby"}),
                    CheckResult(ok=True, facts={"Power": "On"}), CheckResult(ok=False, error="no reply")])

    async def fake_poll():
        return next(results)
    statuses = []
    for device in (config.devices[0], config.devices[0], config.devices[0], config.devices[1]):
        poller = DevicePoller(device, config)
        poller.collectors["webos"].poll = fake_poll
        state = asyncio.run(poller.poll())
        statuses.append((state["status"], state["alerts"]))
    assert statuses == [("off", []), ("off", []), ("up", []), ("down", ["webos check failed: no reply"])]


def test_cloud_link_from_traffic_log(tmp_path):
    import time as clock
    from homenms import sessions
    from homenms.collectors.cloud import CloudCollector
    line = ('date=2026-12-18 time=12:26:17 type="traffic" subtype="forward" srcip=192.168.10.101 srcport=50123 '
            'dstip=18.194.108.132 dstport=8883 proto=6 action="accept" duration=11570')
    s = sessions.Sessions()
    s.record(line, 1000.0)
    s.record(line.replace("dstport=8883", "dstport=443"), 2000.0)
    s.record(line, 900.0)  # older news doesn't win
    s.record("date=x type=event msg=hello")
    assert s.seen("192.168.10.101", 8883) == 1000.0 and s.seen("192.168.10.101", 443) == 2000.0 and s.seen("192.168.10.100", 8883) is None

    with_traffic = load_config(write(tmp_path, """
devices:
  - name: FW
    type: firewall
    host: 192.0.2.254
    logs: [{type: syslog, page: traffic}]
  - {name: Hub, type: alarm, host: 192.0.2.5, checks: {cloud: {service: X-Sense}}}
"""))
    hub = with_traffic.devices[1]
    original = sessions.SESSIONS
    try:
        import homenms.collectors.cloud as cloud
        cloud.SESSIONS = s = sessions.Sessions()
        collector = CloudCollector(hub, hub.checks["cloud"], with_traffic)
        now = clock.time()
        s.since = now  # just started, nothing seen yet
        r = asyncio.run(collector.poll())
        assert r.ok and r.facts == {"Cloud": "Checking…"} and not r.alerts
        s.record(line.replace("192.168.10.101", "192.0.2.5"), now - 60)
        r = asyncio.run(collector.poll())
        assert r.facts == {"Cloud": "Connected to X-Sense"} and not r.alerts
        s.last[("192.0.2.5", 8883)] = now - 25 * 60
        r = asyncio.run(collector.poll())
        assert r.ok and r.facts == {"Cloud": "Not connected for 25 minutes"} and "X-Sense" in r.alerts[0].text
        s.last.clear()
        s.since = now - 3600
        r = asyncio.run(collector.poll())
        assert r.alerts and "in the last 60 minutes" in r.alerts[0].text
    finally:
        cloud.SESSIONS = original

    no_traffic = load_config(write(tmp_path, "devices:\n  - {name: Hub, type: alarm, host: 192.0.2.5, checks: {cloud: {}}}\n"))
    r = asyncio.run(CloudCollector(no_traffic.devices[0], {}, no_traffic).poll())
    assert not r.ok and "traffic log" in r.error

    store = LogStore(tmp_path / "l.db")
    store.write([("t", 100.0, 6, "old"), ("t", 200.0, 6, "new"), ("u", 300.0, 6, "other")])
    assert store.recent("t", 150) == [(200.0, "new")]


def test_pages_per_day(tmp_path):
    import datetime as dt
    store = Store(tmp_path / "t.db")
    today = dt.date(2026, 12, 18)
    at = lambda day, hour: int(dt.datetime.combine(today - dt.timedelta(days=day), dt.time(hour)).timestamp())  # noqa: E731
    for ts, pages in ((at(3, 9), 10), (at(3, 18), 14), (at(1, 9), 20), (at(1, 20), 25), (at(0, 8), 25), (at(0, 9), 3)):
        store.write("p", ts, {"pages": pages})
    days = dict(store.daily_increase("p", "pages", 5, today))
    # 3 days ago: 4 from its own readings (nothing before); 2 days ago: no readings; yesterday: 25 - 14;
    # today the counter was reset to 3, so that's counted from zero.
    assert days == {"2026-12-14": None, "2026-12-15": 4, "2026-12-16": None, "2026-12-17": 11, "2026-12-18": 3}


def test_ipp_printer_attributes():
    import struct
    from homenms.collectors.ipp import attribute, interpret, paper, parse, request, unchunk
    body = request("ipp://192.0.2.1:631/ipp/print")
    assert body[:4] == bytes([2, 0, 0, 0x0B]) and b"requested-attributes" in body and body.endswith(b"\x03")
    reply = struct.pack(">BBHI", 2, 0, 0, 1) + b"\x01" + attribute(0x47, "attributes-charset", "utf-8") + b"\x04"
    reply += struct.pack(">BH", 0x23, 13) + b"printer-state" + struct.pack(">Hi", 4, 3)
    reply += attribute(0x44, "printer-state-reasons", "media-empty-error") + attribute(0x44, "", "toner-low-report")
    reply += attribute(0x42, "marker-names", "Color") + attribute(0x44, "marker-types", "ink-ribbon")
    reply += struct.pack(">BH", 0x21, 13) + b"marker-levels" + struct.pack(">Hi", 4, -2)
    reply += attribute(0x44, "media-ready", "jpn_hagaki_100x148mm") + attribute(0x41, "printer-info", "Canon SELPHY CP1300")
    reply += attribute(0x41, "printer-make-and-model", "Canon SELPHY CP1300 HTTP") + b"\x03"
    status, attrs = parse(reply)
    assert status == 0 and attrs["printer-state-reasons"] == ["media-empty-error", "toner-low-report"]
    result = interpret(attrs)
    assert result.vendor == "canon" and [a.text for a in result.alerts] == ["Out of paper"]
    assert result.facts == {"State": "Idle", "Color ink ribbon": "Fitted (level not reported)", "Paper": "Postcard (100×148 mm)",
                            "Model": "Canon SELPHY CP1300"}
    levels = dict(attrs, **{"marker-levels": [40], "marker-low-levels": [50]})
    metric = interpret(levels).metrics[0]
    assert (metric.key, metric.value, metric.group, metric.warn) == ("supply.ipp.1", 40.0, "supply", True)
    assert paper("iso_a4_210x297mm") == "A4 (210×297 mm)" and paper("na_index-4x6_4x6in") == "4×6 photo (4×6 in)"
    assert unchunk(b"4\r\nabcd\r\n2\r\nef\r\n0\r\n\r\n") == b"abcdef"


def test_sleeping_device_is_off_not_down(tmp_path):
    from homenms.poller import DevicePoller
    config = load_config(write(tmp_path, "devices:\n  - {name: P, type: printer, host: 192.0.2.1, sleeps: true, checks: {ipp: {}}}\n"))
    poller = DevicePoller(config.devices[0], config)

    async def no_reply():
        return CheckResult(ok=False, error="no reply over IPP")
    poller.collectors["ipp"].poll = no_reply
    state = asyncio.run(poller.poll())
    assert state["status"] == "off" and state["alerts"] == []


def test_websites_in_config(tmp_path):
    config = load_config(write(tmp_path, "devices:\n  - {name: R, host: 192.0.2.1}\nwebsites:\n"
                                         "  - {name: Blog, url: 'https://blog.example.com/x'}\n  - {name: App, url: 'http://192.0.2.9:8080/', expect: 200}\n"))
    blog, app = config.devices[1:]
    assert (blog.type, blog.host, blog.checks) == ("website", "blog.example.com", {"http": {"url": "https://blog.example.com/x"}})
    assert app.checks["http"]["expect"] == 200 and app.poll_interval == 60
    for bad in ("  - {name: R, url: 'https://r.example.com'}", "  - {name: X, url: 'ftp://x.example.com'}",
                "  - {name: X, url: 'https://x.example.com', expect: 7}", "  - {name: X, url: 'https://x.example.com:http/'}"):
        with pytest.raises(ConfigError):
            load_config(write(tmp_path, f"devices:\n  - {{name: R, host: 192.0.2.1}}\nwebsites:\n{bad}\n"))


def test_website_check(tmp_path):
    import http.server
    import threading
    from homenms.collectors.http import HttpCollector, IconFinder, Icons

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "https://login.example.com/start")
                self.end_headers()
            elif self.path == "/challenged":
                self.send_response(403)
                self.send_header("cf-mitigated", "challenge")
                self.send_header("Server", "cloudflare")
                self.end_headers()
            elif self.path == "/i.svg":
                body = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b'<html><head><link rel="icon" href="/i.svg"></head></html>')
            else:
                self.send_error(404)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    config = Config(devices=[], credentials={}, database=tmp_path / "t.db")

    def check(name, **options):
        collector = HttpCollector(Device(name, "127.0.0.1", "website"), options, config)
        try:
            return asyncio.run(collector.poll())
        finally:
            collector.close()
    try:
        up = check("home", url=f"{base}/")
        assert up.ok and up.facts["Answer"] == "200 OK" and up.metrics[0].key == "http.latency"
        moved = check("moved", url=f"{base}/moved")  # a sign-in redirect still counts as up
        assert moved.ok and moved.facts["Sends you to"] == "login.example.com/start"
        strict = check("strict", url=f"{base}/moved", expect=200)
        assert not strict.ok and "not 200" in strict.error
        missing = check("missing", url=f"{base}/gone")
        assert not missing.ok and missing.facts["Answer"] == "404 Not Found"  # what it said is kept
        challenged = check("challenged", url=f"{base}/challenged")
        assert not challenged.ok and challenged.error == "stopped by Cloudflare's bot check"
        assert challenged.facts["Server"] == "cloudflare" and "Blocked by" in challenged.facts
    finally:
        server.shutdown()
    icons = Icons(tmp_path / "t.db")
    assert icons.get("home")[0] == "image/svg+xml" and icons.get("moved")[0] == "image/svg+xml"  # from the home page
    icons.close()
    refused = check("refused", url="http://127.0.0.1:9/")
    assert not refused.ok and refused.error == "connection refused"
    finder = IconFinder()
    finder.feed('<link rel="apple-touch-icon" href="/a.png" sizes="180x180"><link rel="icon" href="/f.ico"><link rel="icon" href="/s.svg">')
    assert finder.best[1] == "/s.svg"


def test_car_parking_from_wifi(tmp_path):
    from homenms.collectors.wifi import WifiCollector, when
    from homenms.presence import WIFI
    config = Config(devices=[], credentials={}, database=tmp_path / "t.db")
    car = Device("Car", "192.0.2.5", "car")
    options = {"mac": "00-00-5E-00-53-01", "ap": "Garage", "there": "On the drive", "elsewhere": "On the road"}
    hosts = Hosts(tmp_path / "t.db")
    WIFI.lists, WIFI.hosts = {}, hosts
    collector = WifiCollector(car, options, config)
    try:
        first = asyncio.run(collector.poll())
        assert first.asleep and first.facts["Parked"] == "Not known yet"
        WIFI.report("Lounge", [{"mac": "00:00:5e:00:53:01", "band": "5 GHz", "signal": -70}], 60)
        road = asyncio.run(collector.poll())
        assert not road.asleep and road.facts["Parked"] == "On the road" and road.facts["Last seen"] == "Now"
        WIFI.report("Lounge", [], 60)
        WIFI.report("Garage", [{"mac": "00:00:5e:00:53:01"}], 60)
        assert asyncio.run(collector.poll()).facts["Parked"] == "On the drive"
        WIFI.report("Garage", [], 60)
        hosts.learn("00:00:5e:00:53:01", "192.0.2.5")  # the ARP table: lingers, so it doesn't count
        gone = asyncio.run(collector.poll())
        assert gone.asleep and gone.facts["Parked"] == "On the drive" and gone.facts["Last seen"].endswith("today")
        hosts.learn_line('date=2026-12-18 time=13:25:34 logdesc="DHCP Ack log" mac="00:00:5E:00:53:01" ip=192.0.2.5 hostname="Uconnect-"')
        assert not asyncio.run(collector.poll()).asleep  # the firewall just logged it
    finally:
        collector.close()
        WIFI.lists, WIFI.hosts = {}, None
        hosts.close()
    again = WifiCollector(car, options, config)  # where it was parked survives a restart
    assert asyncio.run(again.poll()).facts["Parked"] == "On the drive"
    again.close()
    assert when(time.time() - 86400 * 3).count(",") == 1
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "devices:\n  - {name: C, host: 192.0.2.5, type: car, checks: {wifi: {mac: nope}}}\n"))


def test_admin_edits_websites_and_car(tmp_path):
    from homenms.configfile import ConfigEditor
    path = write(tmp_path, "devices:\n  - {name: Garage, host: 192.0.2.1, type: accesspoint}\n")
    editor = ConfigEditor(path)
    editor.set_website({"name": "Blog", "url": "blog.example.com", "expect": "", "poll_interval": None}, create=True)
    editor.set_device({"name": "Car", "type": "car", "host": "192.0.2.5", "ping": False,
                       "wifi": {"mac": "00:00:5e:00:53:01", "ap": "Garage", "there": "On the drive", "elsewhere": ""}}, create=True)
    config = editor.save()
    assert [d.name for d in config.devices] == ["Garage", "Car", "Blog"]
    editor = ConfigEditor(path)
    assert editor.websites() == [{"name": "Blog", "url": "https://blog.example.com", "expect": None, "poll_interval": None}]
    assert editor.devices()[1]["wifi"] == {"mac": "00:00:5e:00:53:01", "ap": "Garage", "there": "On the drive", "elsewhere": ""}
    editor.set_website({"original": "Blog", "name": "Blog", "url": "https://blog.example.com", "expect": 200}, create=False)
    assert editor.save().devices[2].checks["http"]["expect"] == 200
    editor = ConfigEditor(path)
    editor.delete_website("Blog")
    assert [d.name for d in editor.save().devices] == ["Garage", "Car"]


def test_device_web_page_link(tmp_path):
    from homenms.configfile import ConfigEditor
    from homenms.poller import DevicePoller
    path = write(tmp_path, "devices:\n  - {name: NAS, host: 192.0.2.1, link: 'https://192.0.2.1:5001/'}\n  - {name: R, host: 192.0.2.2}\n")
    config = load_config(path)
    assert config.devices[0].link == "https://192.0.2.1:5001/" and config.devices[1].link is None
    assert DevicePoller(config.devices[0], config).state["link"] == "https://192.0.2.1:5001/"
    for bad in ("javascript:alert(1)", "ftp://192.0.2.1/", "https://"):  # only web pages can be linked to
        with pytest.raises(ConfigError, match="web page link"):
            load_config(write(tmp_path, f"devices:\n  - {{name: N, host: 192.0.2.1, link: '{bad}'}}\n"))
    path = write(tmp_path, "devices:\n  - {name: R, host: 192.0.2.2}\n")
    editor = ConfigEditor(path)
    editor.set_device({"original": "R", "name": "R", "type": "other", "host": "192.0.2.2", "ping": True, "link": "192.0.2.2:8443"}, create=False)
    assert editor.save().devices[0].link == "https://192.0.2.2:8443"  # https:// added, as for websites
    editor = ConfigEditor(path)
    assert editor.devices()[0]["link"] == "https://192.0.2.2:8443"
    editor.set_device({"original": "R", "name": "R", "type": "other", "host": "192.0.2.2", "ping": True, "link": ""}, create=False)
    assert editor.save().devices[0].link is None and "link" not in path.read_text()


def test_sunset_for_the_auto_theme():
    import datetime as dt
    from homenms.sun import daylight

    def utc(text):
        return dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc).timestamp()
    london = (51.5074, -0.1278)
    for start, up, expected in [("2024-12-21T12:00", True, "2024-12-21T15:53"),   # published: 15:53
                                ("2024-12-21T00:00", False, "2024-12-21T08:04"),  # 08:04
                                ("2024-06-21T12:00", True, "2024-06-21T20:21")]:  # 21:21 BST
        now_up, change = daylight(*london, utc(start))
        assert now_up == up and abs(change - utc(expected)) < 120
    assert daylight(-33.8688, 151.2093, utc("2024-12-21T00:00"))[1] - utc("2024-12-21T09:05") < 120  # Sydney, 20:05 AEDT
    assert daylight(69.65, 18.96, utc("2024-12-21T12:00")) == (False, None)  # Tromsø: polar night


def test_site_place_and_sun_api(tmp_path):
    from homenms.configfile import ConfigEditor
    path = write(tmp_path, "server: {require_login: true}\ndevices: []\n")
    editor = ConfigEditor(path)
    editor.set_location("51.50012345", "-0.12")
    config = editor.save()
    assert config.site_location == (51.5001, -0.12)
    for bad in (("51.5", ""), ("north", "0"), ("95", "0")):
        with pytest.raises(ConfigError):
            ConfigEditor(path).set_location(*bad)
    with pytest.raises(ConfigError, match="latitude"):
        load_config(write(tmp_path, "site: {name: X, latitude: 51.5}\ndevices: []\n"))
    with TestClient(create_app(config, path)) as client:
        sun = client.get("/api/sun").json()  # public, like the login page, even though login is required
        assert sun["located"] is True and isinstance(sun["dark"], bool) and sun["next"] > time.time()
        assert "51.5" not in client.get("/api/sun").text  # says whether it's dark, not where
    editor = ConfigEditor(path)
    editor.set_location(None, "")
    assert editor.save().site_location is None and "latitude" not in path.read_text()
