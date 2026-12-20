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


def test_availability(tmp_path):
    store = Store(tmp_path / "t.db")
    now = 1_000_000
    for n, value in enumerate([2, 2, 0, 1, 3, 2]):  # up, up, down, warning (still answering), off (not counted), up
        store.write("site", now - 600 + n * 60, {"status": value})
    store.write("site", now - 10 * 86400, {"status": 0})
    assert store.availability("site", now - 3600) == (5, 4, now - 600)
    assert store.availability("site", now - 30 * 86400) == (6, 4, now - 10 * 86400)
    assert store.availability("nothing", now - 3600) == (0, 0, None)


def test_availability_and_worst_over_the_api(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_TEST_KEY", "sekrit-key")
    config = load_config(write(tmp_path, CONFIG))
    with TestClient(create_app(config, tmp_path / "config.yaml")) as client:
        store = Store(config.database)
        bucket = 96 * 3600 // 200
        t = (int(time.time()) - 2 * 86400) // bucket * bucket
        store.write("fw", t + 10, {"status": 2, "x": 4})
        store.write("fw", t + 20, {"status": 0, "x": 6})  # down once in that stretch of time
        data = client.get("/api/availability", params={"device": ["fw", "nope"]}).json()
        assert set(data["devices"]) == {"fw"} and set(data["devices"]["fw"]) == {"24", "168", "720"}
        assert data["devices"]["fw"]["168"]["checks"] >= 2 and data["devices"]["fw"]["168"]["since"] == t + 10
        series = client.get("/api/history", params={"device": "fw", "metric": ["status", "x"], "worst": ["status"], "hours": 96}).json()["series"]
        assert [t, 0.0] in series["status"] and [t, 5.0] in series["x"]  # the worst status, the average reading
        store.conn.close()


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
    blog, app = [d for d in config.devices if not d.builtin][1:]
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
            elif self.path == "/proxied":
                self.send_response(200)
                self.send_header("CF-RAY", "8f00000000000000-LHR")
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
        assert "Through" not in up.facts
        assert check("proxied", url=f"{base}/proxied").facts["Through"] == "Cloudflare"  # Cloudflare's stamp on its answers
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
        WIFI.lists, WIFI.hosts, WIFI.watched = {}, None, {}
        hosts.close()
    again = WifiCollector(car, options, config)  # where it was parked survives a restart
    assert asyncio.run(again.poll()).facts["Parked"] == "On the drive"
    again.close()
    assert when(time.time() - 86400 * 3).count(",") == 1
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "devices:\n  - {name: C, host: 192.0.2.5, type: car, checks: {wifi: {mac: nope}}}\n"))


def test_car_signal_is_followed_while_connected(tmp_path, monkeypatch):
    """A car on an access point has its signal read every few seconds until it goes, and each visit can be seen."""
    from homenms import poller as polling
    from homenms.presence import WIFI, visits
    store = Store(tmp_path / "t.db")
    config = Config(devices=[], credentials={"ap": {"version": "2c", "community": "public"}}, database=tmp_path / "t.db")
    ap = Device("Garage", "192.0.2.1", "ap", checks={"snmp": {"credential": "ap"}})
    poller = polling.Poller(config, store)
    WIFI.lists, WIFI.watched = {}, {}
    WIFI.watch("00-00-5E-00-53-01", "Car")
    car = {"mac": "00:00:5e:00:53:01", "band": "5 GHz"}
    readings = iter([[{**car, "signal": -60}], [{**car, "signal": -71}], [{**car, "signal": -80}], [], [{**car, "signal": -1}]])

    class Quick:  # stands in for the access point's SNMP session
        async def airport_clients(self):
            return next(readings)

        def close(self):
            pass

    monkeypatch.setattr(polling, "FOLLOW", 0)
    monkeypatch.setattr(polling, "SnmpCollector", lambda *a: Quick())
    try:
        async def run():
            poller._signals([{**car, "signal": -55}, {"mac": "00:00:5e:00:53:99", "signal": -40}], int(time.time()) - 30)
            poller._follow(polling.DevicePoller(ap, config))
            await poller.following["Garage"]  # stops by itself once the car has gone
        asyncio.run(run())
        assert WIFI.find("00:00:5e:00:53:01") is None
        [visit] = visits(store.conn, "Car", 0)
        assert (visit["first"], visit["last"], visit["strongest"], visit["weakest"]) == (-55, -80, -55, -80)
        assert next(readings)[0]["signal"] == -1  # nothing read after it went
        with store.conn:
            store.conn.execute("INSERT INTO samples VALUES ('Car', 'signal', ?, -62)", (visit["start"] - 3600,))
        assert [v["first"] for v in visits(store.conn, "Car", 0)] == [-55, -62]  # newest first; an hour apart is two visits
    finally:
        WIFI.lists, WIFI.watched = {}, {}
        store.close()


def test_admin_edits_websites_and_car(tmp_path):
    from homenms.configfile import ConfigEditor
    path = write(tmp_path, "devices:\n  - {name: Garage, host: 192.0.2.1, type: accesspoint}\n")
    editor = ConfigEditor(path)
    editor.set_website({"name": "Blog", "url": "blog.example.com", "expect": "", "poll_interval": None}, create=True)
    editor.set_device({"name": "Car", "type": "car", "host": "192.0.2.5", "ping": False,
                       "wifi": {"mac": "00:00:5e:00:53:01", "ap": "Garage", "there": "On the drive", "elsewhere": ""}}, create=True)
    config = editor.save()
    assert [d.name for d in config.devices if not d.builtin] == ["Garage", "Car", "Blog"]
    editor = ConfigEditor(path)
    assert editor.websites() == [{"name": "Blog", "url": "https://blog.example.com", "expect": None, "poll_interval": None}]
    assert editor.devices()[1]["wifi"] == {"mac": "00:00:5e:00:53:01", "ap": "Garage", "there": "On the drive", "elsewhere": ""}
    editor.set_website({"original": "Blog", "name": "Blog", "url": "https://blog.example.com", "expect": 200}, create=False)
    assert editor.save().devices[2].checks["http"]["expect"] == 200
    editor = ConfigEditor(path)
    editor.delete_website("Blog")
    assert [d.name for d in editor.save().devices if not d.builtin] == ["Garage", "Car"]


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


def test_network_map(tmp_path):
    import math
    import sqlite3
    from homenms.topology import Topology
    now = 1_800_000_000
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE samples (device TEXT, metric TEXT, ts INTEGER, value REAL, PRIMARY KEY (device, metric, ts))")
    conn.execute("CREATE TABLE flows (device TEXT, ts INTEGER, kind TEXT, a TEXT, b TEXT, key TEXT, name TEXT, ab INTEGER, ba INTEGER)")
    rows = []
    for step in range(0, 24 * 3600, 300):
        ts = now - 24 * 3600 + step
        busy = 5e6 + 4e6 * math.sin(step / 3000)        # what the access point does, varying through the day
        quiet = 1.0e5 + 5e3 * math.sin(step / 700)      # broadcasts only: the same on every port
        for device, port, inbound, outbound in [
                ("Switch", "Port 1", 2e6 + busy / 2, 1.5e6 + busy / 3),  # to the firewall
                ("Firewall", "internal", 1.5e6 + busy / 3, 2e6 + busy / 2),
                ("Switch", "Port 2", busy * 0.3, busy),                  # to the access point
                ("AP", "eth1", busy, busy * 0.3),
                ("Switch", "Port 3", 0, quiet), ("Switch", "Port 4", quiet, 0),  # alike, but only broadcasts
                ("Firewall", "wan1", 3e6, 1e6)]:
            rows += [(device, f"if.{port}.in", ts, inbound), (device, f"if.{port}.out", ts, outbound)]
    conn.executemany("INSERT INTO samples VALUES (?, ?, ?, ?)", rows)
    conn.execute("INSERT INTO flows VALUES ('Firewall', ?, 'a', 'internal', 'wan1', '192.0.2.40', '', 1, 1)", (now,))
    conn.commit()
    conn.close()

    def port(name, inbound, outbound, description="", speed=1e9):
        return {"name": name, "description": description or name, "state": "up", "speed": speed, "in": inbound, "out": outbound}
    states = [
        {"name": "Firewall", "type": "firewall", "host": "192.0.2.1", "status": "up", "interfaces": [
            port("wan1", 3e6, 1e6), port("internal", 4e6, 5e6), port("guest", 0, 0)]},
        {"name": "Switch", "type": "switch", "host": "192.0.2.2", "status": "up", "interfaces": [
            port("Port 1", 5e6, 4e6, "Uplink"), port("Port 2", 1e6, 6e6, speed=1e8), port("Port 3", 0, 1e5, "Camera"),
            port("Port 4", 1e5, 0)]},
        {"name": "AP", "type": "accesspoint", "host": "192.0.2.3", "status": "up", "interfaces": [port("eth1", 6e6, 1e6), port("wlan0", 1, 1)],
         "clients": [{"mac": "00:00:5e:00:53:01", "ip": "192.0.2.30", "name": "Phone", "signal": -50, "speed": 72, "band": "5 GHz"},
                     {"mac": "00:00:5e:00:53:02", "ip": "192.0.2.31", "name": None, "signal": -60, "speed": 24, "band": "2.4 GHz"}]},
        {"name": "Phone", "type": "other", "host": "192.0.2.30", "status": "up", "interfaces": []},
        {"name": "NAS", "type": "nas", "host": "192.0.2.40", "status": "up", "interfaces": []},
        {"name": "Printer", "type": "printer", "host": "192.0.2.50", "status": "down", "interfaces": []},
        {"name": "Blog", "type": "website", "host": "blog.example.com", "status": "up", "interfaces": []},
    ]
    top = Topology(db).build(states, [], now)
    pairs = {(l["nodes"][0], l["nodes"][1]): l for l in top["links"]}
    cable = pairs[("device:Firewall", "device:Switch")]
    assert cable["how"] == "traffic" and cable["ends"] == [("Firewall", "internal"), ("Switch", "Port 1")] and cable["match"] > 0.9
    assert cable["meter"]["device"] == "Firewall" and cable["down"] == 5e6  # measured nearer the internet: its out is down
    ap = pairs[("device:Switch", "device:AP")]
    assert ap["how"] == "traffic" and ap["speed"] == 1e8 and ap["down"] == 6e6
    assert pairs[("internet", "device:Firewall")]["down"] == 3e6                         # from the internet: wan1 in
    assert pairs[("device:AP", "device:Phone")]["how"] == "wifi" and pairs[("device:AP", "device:Phone")]["rate"] == 72
    assert ("device:AP", "client:00:00:5e:00:53:02") in pairs
    assert pairs[("device:Firewall", "network:Firewall:guest")]["how"] == "network"
    # Broadcast-only ports look alike but aren't joined; they're shown as ports, by description
    assert not any(set(l["nodes"]) == {"port:Switch:Port 3", "port:Switch:Port 4"} for l in top["links"])
    assert {n["label"] for n in top["nodes"] if n["kind"] == "port"} == {"Camera", "Port 4"}
    # The NAS is only in the firewall's log: on the switch behind that port, its own port not known
    assert ("device:Switch", "somewhere:device:Switch") in pairs and ("somewhere:device:Switch", "device:NAS") in pairs
    nodes = {n["id"]: n for n in top["nodes"]}
    assert nodes["device:Printer"]["unplaced"] and "device:Blog" not in nodes
    assert nodes["internet"]["depth"] == 0 and nodes["device:Firewall"]["depth"] == 1 and nodes["device:AP"]["depth"] == 3
    # Set by hand: wins, and the device is placed
    top = Topology(db).build(states, [{"from": "Switch:Port 3", "to": "Printer"}], now)
    assert any(l["how"] == "config" and l["nodes"] == ["device:Switch", "device:Printer"] for l in top["links"])
    assert not any(n.get("unplaced") for n in top["nodes"])
    with pytest.raises(ConfigError, match="links"):
        load_config(write(tmp_path, "devices:\n  - {name: R, host: 192.0.2.1}\nlinks:\n  - {from: R, to: Nowhere}\n"))


def jpeg_taken(day):
    """A tiny JPEG whose Exif says when it was taken."""
    import struct
    text = day.encode() + b"\0"
    tiff = b"II*\0" + struct.pack("<I", 8)
    tiff += struct.pack("<H", 1) + struct.pack("<HHII", 0x8769, 4, 1, 26) + struct.pack("<I", 0)
    tiff += struct.pack("<H", 1) + struct.pack("<HHII", 0x9003, 2, len(text), 44) + struct.pack("<I", 0) + text
    app1 = b"Exif\0\0" + tiff
    return b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda\0\x02" + b"\0" * 10 + b"\xff\xd9"


def photo_folder(tmp_path):
    folder = tmp_path / "photos"
    (folder / "2019-06-12 Cornwall").mkdir(parents=True)
    (folder / "2019-06-12 Cornwall" / "beach.JPG").write_bytes(jpeg_taken("2019:06:12 10:30:00"))
    (folder / "garden.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 20)
    for skipped in ("@eaDir/beach.JPG/SYNOPHOTO_THUMB_XL.jpg", "#recycle/old.jpg", ".hidden.jpg", "notes.txt", "clip.mov"):
        (folder / skipped).parent.mkdir(parents=True, exist_ok=True)
        (folder / skipped).write_bytes(b"\xff\xd8 not shown")
    (folder / "empty.jpg").write_bytes(b"")
    (tmp_path / "secret.jpg").write_bytes(b"\xff\xd8 outside")
    (folder / "link.jpg").symlink_to(tmp_path / "secret.jpg")
    return folder


def test_photos_for_the_home_page(tmp_path):
    from homenms.photos import Photos, taken
    folder = photo_folder(tmp_path)
    assert taken(folder / "2019-06-12 Cornwall" / "beach.JPG") == "2019-06-12"
    assert taken(folder / "garden.png") is None
    photos = Photos()
    photos.scan(folder)
    assert sorted(p for _, p in photos.found) == ["2019-06-12 Cornwall/beach.JPG", "garden.png"] and photos.error is None
    # Each photo once per pass, the same for every screen, changing at the end of each slot.
    seen = [photos.current(3600, now=t)["photo"]["id"] for t in (0, 1800, 3600, 7200, 10800)]
    assert seen[0] == seen[1] and len(set(seen[:2] + seen[2:3])) == 2 and len(set(seen[3:])) == 2
    assert photos.current(3600, now=0, offset=1)["photo"]["id"] == seen[2]
    shown = photos.current(3600, now=1800)
    assert shown["next"] == 3600 and shown["count"] == 2
    beach = next(photos.current(3600, now=t * 3600)["photo"] for t in range(2)
                 if photos.current(3600, now=t * 3600)["photo"]["album"])
    assert beach == {"id": beach["id"], "album": "2019-06-12 Cornwall", "taken": "2019-06-12", "place": None}
    assert photos.file(beach["id"])[1] == "image/jpeg" and photos.file("../secret.jpg") is None
    photos.scan(tmp_path / "not-mounted")
    assert photos.found == [] and "is the share mounted" in photos.error
    assert "photo" not in photos.current(3600) and photos.current(3600)["configured"]
    photos.scan(None)
    assert photos.current(3600)["configured"] is False and photos.error is None


OPEN_METEO = {
    "current": {"time": "2026-12-18T14:15", "temperature_2m": 6.6, "apparent_temperature": 3.2, "weather_code": 61,
                "is_day": 1, "wind_speed_10m": 12.4},
    "hourly": {"time": [f"2026-12-{d}T{h:02d}:00" for d in (18, 19) for h in range(24)],
               "temperature_2m": [float(h % 24) for h in range(48)], "weather_code": [3] * 48,
               "precipitation_probability": [70] * 24 + [10] * 24, "is_day": [int(8 <= h % 24 < 16) for h in range(48)]},
    "daily": {"time": ["2026-12-18", "2026-12-19", "2026-12-20", "2026-12-21"], "weather_code": [61, 0, 71, 3],
              "temperature_2m_max": [8.4, 9, 2, 5], "temperature_2m_min": [2.6, 1, -1, 0],
              "precipitation_probability_max": [80, 10, 60, 20],
              "sunrise": [f"2026-12-{d}T08:04" for d in (18, 19, 20, 21)], "sunset": [f"2026-12-{d}T15:53" for d in (18, 19, 20, 21)]},
}


def test_weather_summary():
    from homenms.weather import summarise
    w = summarise(OPEN_METEO, now=1000)
    assert w["now"] == {"temp": 7, "feels": 3, "wind": 12, "day": True, "rain": 70, "code": 61, "text": "Light rain", "icon": "🌦️"}
    assert [h["time"] for h in w["hours"][:3]] == ["15:00", "16:00", "17:00"] and len(w["hours"]) == 12
    assert w["hours"][0]["icon"] == "☁️" and w["hours"][1]["temp"] == 16
    assert w["today"]["high"] == 8 and w["today"]["sunset"] == "15:53"
    assert [(d["date"], d["text"], d["low"]) for d in w["days"]] == [
        ("2026-12-19", "Sunny", 1), ("2026-12-20", "Light snow", -1), ("2026-12-21", "Cloudy", 0)]
    assert summarise({})["now"]["temp"] is None  # an odd answer doesn't break the page


def fake_open_meteo():
    """A local stand-in for Open-Meteo: the tests never go online."""
    import http.server
    import json
    import threading
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            body = json.dumps(OPEN_METEO).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1/forecast", asked


def test_home_page_api(tmp_path, monkeypatch):
    import homenms.weather
    from homenms.configfile import ConfigEditor
    server, url, asked = fake_open_meteo()
    monkeypatch.setattr(homenms.weather, "URL", url)
    folder = photo_folder(tmp_path)
    path = write(tmp_path, "site: {name: Home, latitude: 51.50123, longitude: -0.12}\ndevices: []\n")
    editor = ConfigEditor(path)
    with pytest.raises(ConfigError, match="mounted"):
        editor.set_slideshow(str(tmp_path / "nowhere"), 3600)
    editor.set_slideshow(str(folder), "60")
    config = editor.save()
    assert (config.slideshow_folder, config.slideshow_every, config.weather) == (folder, 60, True)
    assert list(load_config(path).__dict__) and "slideshow:" in path.read_text().split("devices:")[0]  # near the top
    for bad in ("slideshow: {every: 60}", f"slideshow: {{folder: {folder}, every: 5}}", f"slideshow: {{folder: {folder}, every: soon}}"):
        with pytest.raises(ConfigError, match="slideshow"):
            load_config(write(tmp_path, bad + "\ndevices: []\n"))
    try:
        with TestClient(create_app(config, path)) as client:
            assert "Nerd Zone" in client.get("/").text and 'id="tiles"' in client.get("/nerd").text
            shown = client.get("/api/slideshow").json()
            for _ in range(50):  # the first look through the folder runs in the background
                if shown["count"]:
                    break
                time.sleep(0.05)
                shown = client.get("/api/slideshow").json()
            assert shown["count"] == 2 and shown["every"] == 60
            photo = client.get(f"/api/slideshow/photo/{shown['photo']['id']}")
            assert photo.status_code == 200 and photo.content[:2] in (b"\xff\xd8", b"\x89P")
            assert client.get("/api/slideshow/photo/nope").status_code == 404
            assert client.get("/api/slideshow/photo/..%2F..%2Fsecret.jpg").status_code == 404
            weather = client.get("/api/weather").json()
            assert weather["enabled"] and weather["now"]["text"] == "Light rain" and "51.5" not in str(weather)
            client.get("/api/weather")
            assert len(asked) == 1 and "latitude=51.5&longitude=-0.12" in asked[0]  # kept, and the place rounded
    finally:
        server.shutdown()
    editor = ConfigEditor(path)
    editor.set_weather(False)
    editor.set_slideshow("", None)
    config = editor.save()
    assert config.weather is False and config.slideshow_folder is None and "slideshow" not in path.read_text()
    with TestClient(create_app(config, path)) as client:
        assert client.get("/api/weather").json() == {"enabled": False}
        assert client.get("/api/slideshow").json()["configured"] is False


def test_power_gauge_learns_what_is_usual(tmp_path):
    from homenms.energy import SCALE_DEFAULT, usage_scale
    store = Store(tmp_path / "t.db")
    now = 1_800_000_000
    assert usage_scale(store.conn, "Battery", now) == SCALE_DEFAULT  # nothing learned yet
    # A day of readings: mostly 400-700 W, with a kettle (3 kW) now and then.
    for i in range(2880):
        watts = 3000 if i % 50 == 0 else 400 + (i * 37) % 300
        store.write("Battery", now - i * 30, {"power.home": watts})
    store.write("Other", now, {"power.home": 9000})
    scale = usage_scale(store.conn, "Battery", now)
    assert scale["learned"] and 500 <= scale["low"] <= 560 and 620 <= scale["high"] <= 700 and scale["top"] == 4000
    store.close()


def test_power_api(tmp_path):
    path = write(tmp_path, "devices:\n  - {name: Battery, type: battery, host: 127.0.0.1, checks: {sigenergy: {port: 1}}}\n")
    with TestClient(create_app(load_config(path), path)) as client:
        power = client.get("/api/power").json()
        assert power["available"] and power["device"] == "Battery" and power["home"] is None
        assert power["scale"]["low"] < power["scale"]["high"] < power["scale"]["top"]
    path = write(tmp_path, "devices: []\n")
    with TestClient(create_app(load_config(path), path)) as client:
        assert client.get("/api/power").json() == {"available": False}


FAMILY_ICS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
X-WR-CALNAME:Family\r
BEGIN:VTIMEZONE\r
TZID:Europe/London\r
X-LIC-LOCATION:Europe/London\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
UID:swim\r
SUMMARY:Swimming\\, Lily\r
DTSTART;TZID=Europe/London:20260106T170000\r
DTEND;TZID=Europe/London:20260106T180000\r
RRULE:FREQ=WEEKLY;BYDAY=TU,SA\r
EXDATE;TZID=Europe/London:20261212T170000\r
BEGIN:VALARM\r
SUMMARY:Not an event\r
TRIGGER:-PT15M\r
END:VALARM\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:swim\r
RECURRENCE-ID;TZID=Europe/London:20261219T170000\r
SUMMARY:Swimming (moved)\r
DTSTART;TZID=Europe/London:20261219T183000\r
DTEND;TZID=Europe/London:20261219T193000\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:bins\r
SUMMARY:Bins out\r
DTSTART;VALUE=DATE:20260103\r
DTEND;VALUE=DATE:20260104\r
RRULE:FREQ=WEEKLY;INTERVAL=2;UNTIL=20271231\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:visit\r
SUMMARY:Granny visiting\r
DTSTART;VALUE=DATE:20261218\r
DTEND;VALUE=DATE:20261222\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:party\r
SUMMARY:Party\r
LOCATION:12 High St\r
DTSTART:20261219T150000Z\r
DURATION:PT3H\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:off\r
SUMMARY:Cancelled thing\r
STATUS:CANCELLED\r
DTSTART:20261219T100000Z\r
DTEND:20261219T110000Z\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:folded\r
SUMMARY:A long name that is folded\r
  onto a second line\r
DTSTART;TZID=/mozilla.org/20050126_1/Europe/London:20261219T080000\r
DTEND;TZID=GMT Standard Time:20261219T083000\r
END:VEVENT\r
END:VCALENDAR\r
"""


def test_calendar_events_on_a_day(monkeypatch):
    import datetime as dt
    from homenms.calendars import local_zone, on_day, parse, web_address
    monkeypatch.setenv("TZ", "Europe/London")
    time.tzset()
    local_zone.cache_clear()
    try:
        events = parse(FAMILY_ICS)

        def day(text):
            return [("all day" if e["all_day"] else dt.datetime.fromtimestamp(e["start"]).strftime("%H:%M"), e["title"])
                    for e in on_day(events, dt.date.fromisoformat(text))]
        assert day("2026-12-19") == [("all day", "Granny visiting"), ("all day", "Bins out"),
                                     ("08:00", "A long name that is folded onto a second line"), ("15:00", "Party"), ("18:30", "Swimming (moved)")]
        assert day("2026-12-12") == []                                   # skipped that week, and no bins
        assert day("2026-06-16") == [("17:00", "Swimming, Lily")]        # the same time in summer
        assert day("2026-12-22") == [("17:00", "Swimming, Lily")]        # Granny has gone: the end date is the day after
        party = next(e for e in on_day(events, dt.date(2026, 12, 19)) if e["title"] == "Party")
        assert party["end"] - party["start"] == 3 * 3600 and party["location"] == "12 High St"
        assert web_address("webcal://p01-caldav.icloud.com/published/2/x") == "https://p01-caldav.icloud.com/published/2/x"
        broken = parse(FAMILY_ICS.replace("RRULE:FREQ=WEEKLY;BYDAY=TU,SA", "RRULE:FREQ=WEEKLY;BYDAY=XX"))
        assert ("18:30", "Swimming (moved)") in [(dt.datetime.fromtimestamp(e["start"]).strftime("%H:%M"), e["title"])
                                                 for e in on_day(broken, dt.date(2026, 12, 19))]  # one bad rule doesn't blank the day
        assert parse("not a calendar") == [] and parse("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:no start\r\nEND:VEVENT\r\nEND:VCALENDAR") == []
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
        local_zone.cache_clear()


def fake_calendar_server():
    """Local stand-ins for an Apple and a Google calendar link: the tests never go online."""
    import http.server
    import threading
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            if self.path.startswith("/gone"):
                self.send_error(404)
                return
            if self.path.startswith("/page"):
                body = b"<!DOCTYPE html>\n<html><body>Sign in</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            today = time.strftime("%Y%m%d")
            body = (FAMILY_ICS if self.path.startswith("/family") else
                    f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:a\r\nSUMMARY:Football\r\nDTSTART;VALUE=DATE:{today}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", asked


def test_calendars_on_the_home_page(tmp_path):
    from homenms.auth import Auth
    from homenms.configfile import ConfigEditor
    server, base, asked = fake_calendar_server()
    path = write(tmp_path, "site: {name: Home}\ndevices: []\n")
    editor = ConfigEditor(path)
    with pytest.raises(ConfigError, match="https:// or webcal://"):
        editor.set_calendar({"name": "Family", "url": "ftp://example.com/x.ics"}, create=True)
    editor.set_calendar({"name": "Family", "url": f"{base}/family/private-secret.ics"}, create=True)
    config = editor.save()
    assert config.calendars == [("Family", f"{base}/family/private-secret.ics")]
    assert "private-secret" not in path.read_text() and "private-secret" in (tmp_path / ".env").read_text()  # the link is a secret
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, "calendars: [{name: A, url: 'gopher://x/private-secret'}]\ndevices: []\n"))
    assert "private-secret" not in str(caught.value)  # errors never repeat the link
    path = write(tmp_path, f"site: {{name: Home}}\ncalendars:\n  - {{name: Family, url: '${{NMS_CALENDAR_FAMILY_URL}}'}}\ndevices: []\n")
    Auth(tmp_path / "auth.json").set_password("admin", "a-long-test-password")
    try:
        with TestClient(create_app(load_config(path), path)) as client:
            client.headers["X-HomeNMS"] = "1"
            today = client.get("/api/calendar").json()
            assert today["enabled"] and today["calendars"] == ["Family"] and today["date"] == time.strftime("%Y-%m-%d")
            assert [d["date"] for d in today["days"]] == [time.strftime("%Y-%m-%d"), time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))]
            client.get("/api/calendar")
            assert len(asked) == 1  # kept: fetched at most every quarter of an hour
            assert client.post("/api/session", json={"username": "admin", "password": "a-long-test-password"}).status_code == 200
            listing = client.post("/api/admin/calendars", json={"name": "Kids' clubs", "url": f"{base}/clubs.ics"}).json()
            assert [c["name"] for c in listing["calendars"]] == ["Family", "Kids' clubs"] and listing["calendars"][1]["events"] == 1
            assert "clubs.ics" not in str(listing) and "private-secret" not in str(listing)
            today = client.get("/api/calendar").json()
            football = next(e for e in today["events"] if e["title"] == "Football")
            assert football["all_day"] and football["calendar"] == "Kids' clubs" and football["colour"] == 1
            listing = client.put("/api/admin/calendars", json={"original": "Family", "name": "Family", "url": f"{base}/gone.ics"}).json()
            assert "no calendar at that link" in listing["calendars"][0]["error"]
            assert client.get("/api/calendar").json()["problems"][0]["calendar"] == "Family"
            listing = client.put("/api/admin/calendars", json={"original": "Kids' clubs", "name": "Clubs", "url": ""}).json()
            assert [c["name"] for c in listing["calendars"]] == ["Family", "Clubs"]  # renamed, link kept
            report = client.post("/api/admin/calendars/test", json={"original": "Clubs", "name": "Clubs", "url": ""}).json()
            assert report["ok"] and report["answer"]["status"] == 200 and report["answer"]["type"] == "text/calendar"
            assert report["events"] == 1 and report["today"][0]["title"] == "Football" and "clubs.ics" not in str(report)
            report = client.post("/api/admin/calendars/test", json={"name": "New", "url": f"{base}/gone.ics"}).json()
            assert not report["ok"] and report["answer"]["status"] == 404 and "no calendar at that link" in report["error"]
            report = client.post("/api/admin/calendars/test", json={"name": "New", "url": f"{base}/page.html"}).json()
            assert not report["ok"] and "text/html" in report["error"] and report["starts"] == "<!DOCTYPE html>"
            report = client.post("/api/admin/calendars/test", json={"name": "New", "url": "http://127.0.0.1:1/x.ics"}).json()
            assert not report["ok"] and "couldn't reach" in report["error"]
            assert client.post("/api/admin/calendars/test", json={"name": "New", "url": ""}).status_code == 400
            client.delete("/api/admin/calendars", params={"name": "Family"})
            listing = client.delete("/api/admin/calendars", params={"name": "Clubs"}).json()
            assert listing["calendars"] == [] and client.get("/api/calendar").json() == {"enabled": False}
    finally:
        server.shutdown()
    assert "calendars" not in path.read_text() and "CALENDAR" not in (tmp_path / ".env").read_text()  # links forgotten too


def test_down_alarm_lists_what_is_down(tmp_path, monkeypatch):
    import homenms.web
    made = []

    async def quiet(self):  # no polling: the states are set by hand
        made.append(self)
    monkeypatch.setattr(homenms.web.Runtime, "start", quiet)
    path = write(tmp_path, "devices:\n  - {name: Switch, host: 192.0.2.1}\n  - {name: TV, host: 192.0.2.2}\n"
                           "websites:\n  - {name: Forum, url: 'https://127.0.0.1:9/'}\n")
    with TestClient(create_app(load_config(path), path)) as client:
        assert client.get("/api/down").json() == {"down": [], "warnings": []}  # nothing checked yet
        devices = made[0].poller.devices
        devices["Switch"].state.update(status="down", last_seen=123)
        devices["Forum"].state["status"] = "down"
        devices["TV"].state["status"] = "off"  # switched off isn't down
        assert client.get("/api/down").json()["down"] == [{"name": "Switch", "website": False, "since": 123},
                                                          {"name": "Forum", "website": True, "since": None}]
        assert 'id="alarm"' in client.get("/").text


FRITZ_LOG = "19.12.26 11:22:33 Internet connection established successfully.\n19.12.26 11:22:01 DSL synchronization failed.\n18.12.26 09:00:00 FRITZ!Box started."


def fake_fritzbox(password="right-pass", settings=True):
    """A stand-in FRITZ!Box: UPnP status for anyone, TR-064 behind digest login as the real one does."""
    import hashlib as h
    import http.server
    import re as regex
    import threading
    calls = {"secret": 0, "bytes": 1_000_000}
    md5 = lambda text: h.md5(text.encode()).hexdigest()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            action = self.headers["SoapAction"].split("#")[1]
            if self.path.startswith("/upnp/"):
                calls["secret"] += 1
                auth = dict(regex.findall(r'(\w+)="?([^",]*)"?', self.headers.get("Authorization", "")))
                expected = md5(":".join([md5(f"homenms:F!Box SOAP-Auth:{password}"), "n0nce", auth.get("nc", ""),
                                         auth.get("cnonce", ""), "auth", md5(f"POST:{self.path}")]))
                if auth.get("username") != "homenms" or auth.get("response") != expected:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Digest realm="F!Box SOAP-Auth", nonce="n0nce", qop="auth", algorithm=MD5')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            if self.path.startswith("/upnp/") and action != "X_AVM-DE_GetCurrentUser" and not settings:
                fault = (b'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>'
                         b'<detail><UPnPError><errorCode>606</errorCode><errorDescription>Action Not Authorized</errorDescription>'
                         b'</UPnPError></detail></s:Fault></s:Body></s:Envelope>')
                self.send_response(500)
                self.send_header("Content-Length", str(len(fault)))
                self.end_headers()
                self.wfile.write(fault)
                return
            calls["bytes"] += 7_500_000
            rights = "<rights><path>BoxAdmin</path><access>none</access><path>HomeAuto</path><access>readwrite</access></rights>"
            values = {
                "X_AVM-DE_GetCurrentUser": {"X_AVM-DE_CurrentUsername": "homenms",
                                            "X_AVM-DE_CurrentUserRights": rights.replace("<", "&lt;").replace(">", "&gt;")},
                "GetCommonLinkProperties": {"WANAccessType": "DSL", "PhysicalLinkStatus": "Up",
                                            "Layer1UpstreamMaxBitRate": 14380000, "Layer1DownstreamMaxBitRate": 78136000},
                "GetAddonInfos": {"X_AVM_DE_TotalBytesReceived64": calls["bytes"], "X_AVM_DE_TotalBytesSent64": calls["bytes"] // 10},
                "GetStatusInfo": {"ConnectionStatus": "Connected", "Uptime": 1003126, "LastConnectionError": "ERROR_NONE"},
                "GetInfo": {"ModelName": "FRITZ!Box 7530", "SoftwareVersion": "164.08.26", "UpTime": 90000, "DeviceLog": FRITZ_LOG}
                if "deviceinfo" in self.path else {"DownstreamNoiseMargin": 60, "UpstreamNoiseMargin": 75, "DownstreamAttenuation": 180,
                                                   "UpstreamAttenuation": 120, "DownstreamMaxRate": 95000, "UpstreamMaxRate": 30000},
                "GetStatisticsTotal": {"CRCErrors": 10 + calls["secret"], "FECErrors": 500, "ATUCCRCErrors": 3},
            }[action]
            reply = ("<?xml version=\"1.0\"?><s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body>"
                     f"<u:{action}Response xmlns:u=\"x\">" + "".join(f"<New{k}>{v}</New{k}>" for k, v in values.items())
                     + f"</u:{action}Response></s:Body></s:Envelope>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, calls


def test_fritzbox_line_traffic_and_log(tmp_path, monkeypatch):
    from homenms.collectors.fritzbox import FritzboxCollector, log_lines
    from homenms.logs import LogStore
    monkeypatch.setenv("NMS_FRITZ_PASSWORD", "right-pass")
    server, calls = fake_fritzbox()
    port = server.server_address[1]
    try:
        config = load_config(write(tmp_path, f"""
credentials:
  fritz: {{version: web, username: homenms, password: "${{NMS_FRITZ_PASSWORD}}"}}
devices:
  - name: FRITZ!Box
    type: router
    host: 127.0.0.1
    checks: {{fritzbox: {{credential: fritz, port: {port}}}}}
"""))
        assert [(s.id, s.type) for s in config.logs if s.type != "local"] == [("FRITZ!Box/Event log", "fritzbox")]
        logs = LogStore(config.database)
        box = config.devices[0]
        collector = FritzboxCollector(box, box.checks["fritzbox"], config)
        first = asyncio.run(collector.poll())
        assert first.ok and not first.alerts, first.alerts
        metrics = {m.key: m.value for m in first.metrics}
        assert metrics["sync.down"] == 78136000 and metrics["margin.down"] == 6.0 and metrics["attenuation.down"] == 18.0
        assert metrics["attainable.up"] == 30_000_000 and "if.DSL.in" not in metrics  # traffic needs two readings
        assert first.facts["Firmware"] == "FRITZ!OS 164.08.26" and first.facts["Connected for"] == "11 d 14 h"
        second = asyncio.run(collector.poll())
        metrics = {m.key: m.value for m in second.metrics}
        assert metrics["if.DSL.in"] > metrics["if.DSL.out"] > 0 and metrics["errors.crc"] > 0
        assert second.traffic_interface == "DSL"
        rows = logs.query("FRITZ!Box/Event log")
        lines = rows["lines"] if isinstance(rows, dict) else rows
        assert len(lines) == 3  # read twice, stored once
        assert [m for _, m in log_lines(FRITZ_LOG)][0] == "FRITZ!Box started."
        collector.close()
        logs.close()

        monkeypatch.setenv("NMS_FRITZ_PASSWORD", "wrong-pass")  # turned down: says so, and stops trying
        wrong = FritzboxCollector(box, box.checks["fritzbox"], load_config(write(tmp_path, (tmp_path / "config.yaml").read_text())))
        before = calls["secret"]
        result = asyncio.run(wrong.poll())
        assert result.ok and any("turned down" in a.text for a in result.alerts)
        assert "sync.down" in {m.key for m in result.metrics}  # the line speed needs no password
        tried = calls["secret"] - before
        asyncio.run(wrong.poll())
        assert calls["secret"] - before == tried
        wrong.close()

        monkeypatch.setenv("NMS_FRITZ_PASSWORD", "right-pass")
        server.shutdown()
        server, calls = fake_fritzbox(settings=False)  # signed in, but without the FRITZ!Box Settings right
        limited = FritzboxCollector(box, {**box.checks["fritzbox"], "port": server.server_address[1]}, config)
        result = asyncio.run(limited.poll())
        [alert] = [a.text for a in result.alerts]
        assert "model and event log or line details" in alert and "signed in as homenms, who may use: Smart Home." in alert
        assert "tick \"FRITZ!Box Settings\"" in alert and "sync.down" in {m.key for m in result.metrics}
        limited.close()
        port = server.server_address[1]

        no_password = FritzboxCollector(box, {"port": port}, config)
        result = asyncio.run(no_password.poll())
        assert result.ok and "Model" not in result.facts and {m.key for m in result.metrics} == {"sync.down", "sync.up"}
    finally:
        server.shutdown()
    unreachable = FritzboxCollector(box, {"port": 9}, config)
    result = asyncio.run(unreachable.poll())
    assert not result.ok and "UPnP" in result.error


def test_admin_sets_up_a_fritzbox(tmp_path):
    from homenms.configfile import ConfigEditor
    path = write(tmp_path, "devices: []\n")
    editor = ConfigEditor(path)
    editor.set_credential({"name": "fritz", "version": "web", "username": "homenms", "password": "box-pass-123"}, create=True)
    editor.set_device({"name": "FRITZ!Box", "type": "router", "host": "192.168.1.1", "ping": True,
                       "fritzbox": True, "fritzbox_credential": "fritz"}, create=True)
    editor.save()
    assert "box-pass-123" not in path.read_text() and "box-pass-123" in (tmp_path / ".env").read_text()
    [cred] = ConfigEditor(path).credentials()
    assert cred["username"] == "homenms" and cred["version"] == "web"
    [device] = ConfigEditor(path).devices()
    assert device["fritzbox"] and device["fritzbox_credential"] == "fritz" and device["type"] == "router"
    assert load_config(path).logs[0].id == "FRITZ!Box/Event log"



def fake_proc(root, busy=1000, idle=4000, received=10_000, sent=5_000, mounts=()):
    """A stand-in for a Raspberry Pi's /proc and /sys."""
    files = {
        "proc/stat": f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\n" + "".join(f"cpu{n} 1 2 3 4\n" for n in range(4)),
        "proc/meminfo": "MemTotal:        4000000 kB\nMemFree:          500000 kB\nMemAvailable:    1000000 kB\n"
                        "SwapTotal:        100000 kB\nSwapFree:          75000 kB\n",
        "proc/loadavg": "0.42 0.30 0.25 1/300 1234\n",
        "proc/uptime": "93784.5 300000.0\n",
        "proc/net/dev": "Inter-|   Receive\n face |bytes\n    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n"
                        f"  eth0: {received} 10 0 0 0 0 0 0 {sent} 8 0 0 0 0 0 0\n"
                        "docker0: 5000 1 0 0 0 0 0 0 5000 1 0 0 0 0 0 0\n",
        "proc/mounts": "".join(f"{dev} {where} {kind} rw 0 0\n" for dev, where, kind in mounts) + "proc /proc proc rw 0 0\n",
        "proc/device-tree/model": "Raspberry Pi 4 Model B Rev 1.4\x00",
        "etc/os-release": 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\n',
        "sys/class/thermal/thermal_zone0/type": "cpu-thermal\n",
        "sys/class/thermal/thermal_zone0/temp": "52500\n",
        "sys/class/net/eth0/speed": "1000\n",
        "sys/class/net/eth0/operstate": "up\n",
        "sys/class/net/docker0/operstate": "up\n",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    (root / "sys/class/net/eth0/device").mkdir(exist_ok=True)  # a real network card; docker0 has none


def test_server_readings_and_limits(tmp_path, monkeypatch):
    import threading
    from homenms.collectors import system as module
    from homenms.collectors.system import SystemCollector
    disk, bound, share = tmp_path / "disk", tmp_path / "disk" / "bound", tmp_path / "share"
    for d in (disk, bound, share):
        d.mkdir(parents=True)
    root = tmp_path / "root"
    mounts = [("/dev/root", str(disk), "ext4"), ("/dev/root", str(bound), "ext4"),  # the same disk twice: shown once
              ("//nas/photo", str(share), "cifs")]
    fake_proc(root, mounts=mounts)
    config = load_config(write(tmp_path, f"devices: []\nsystem: {{name: Pi, root: '{root}', limits: {{cpu: 70, memory: 80, disk: 1, traffic: 0.1}}}}\n"))
    [pi] = [d for d in config.devices if d.builtin]
    assert pi.name == "Pi" and pi.type == "server" and pi.poll_interval == 30 and config.system_device == "Pi"

    release, asked = threading.Event(), []
    real = module.os.statvfs

    def statvfs(where):
        if where == str(share):  # the NAS is away: the share hangs
            asked.append(where)
            release.wait(10)
        return real(where)
    monkeypatch.setattr(module.os, "statvfs", statvfs)
    monkeypatch.setattr(module, "SHARE_TIMEOUT", 0.2)
    collector = SystemCollector(pi, pi.checks["system"], config)
    try:
        first = asyncio.run(collector.poll())
        metrics = {m.key: m for m in first.metrics}
        assert "cpu" not in metrics and "if.eth0.in" not in metrics  # these need two readings
        assert metrics["memory"].value == 75.0 and metrics["swap"].value == 25.0 and metrics["temperature"].value == 52.5
        assert metrics["load"].value == 0.42 and [i["name"] for i in first.interfaces] == ["eth0"]
        assert collector.details["cores"] == 4  # the Pi's, from /proc/stat
        assert [d["where"] for d in collector.details["disks"]] == [str(disk), str(share)]
        assert collector.details["disks"][1]["error"] == "not answering"
        assert collector.details["about"]["Model"] == "Raspberry Pi 4 Model B Rev 1.4" and first.facts["Uptime"] == "1 d 2 h"
        texts = [a.text for a in first.alerts]
        assert any(t.startswith(f"Disk {disk} ") and "(limit 1%)" in t for t in texts) and metrics[f"storage.{disk}"].warn
        assert any("isn't answering" in t for t in texts) and not any(t.startswith("Memory") for t in texts)

        fake_proc(root, busy=1300, idle=4100, received=10_000_000, sent=5_000, mounts=mounts)  # 75% busy since; lots received
        second = asyncio.run(collector.poll())
        metrics = {m.key: m for m in second.metrics}
        assert metrics["cpu"].value == 75.0 and metrics["cpu"].warn and metrics["if.eth0.in"].value > metrics["if.eth0.out"].value
        texts = [a.text for a in second.alerts]
        assert "CPU at 75% (limit 70%)" in texts and any(t.startswith("eth0 receiving") for t in texts)
        assert asked == [str(share)]  # the hung share isn't asked again while it hangs
    finally:
        release.set()
        collector.close()


def test_server_settings(tmp_path, monkeypatch):
    from homenms import config as settings
    from homenms.configfile import ConfigEditor
    with pytest.raises(ConfigError, match="cpu limit"):
        load_config(write(tmp_path, "devices: []\nsystem: {limits: {cpu: 150}}\n"))
    with pytest.raises(ConfigError, match="limits can be"):
        load_config(write(tmp_path, "devices: []\nsystem: {limits: {fans: 3}}\n"))
    with pytest.raises(ConfigError, match="journal"):
        load_config(write(tmp_path, "devices: []\nsystem: {journal: 'x; rm -rf /'}\n"))
    off = load_config(write(tmp_path, "devices: []\nsystem: false\n"))
    assert not any(d.builtin for d in off.devices) and off.system_device is None and not off.logs
    clash = load_config(write(tmp_path, "devices:\n  - {name: Pi, host: 192.0.2.4}\nsystem: {name: Pi}\n"))
    assert [d.name for d in clash.devices] == ["Pi", "Pi (this server)"]
    monkeypatch.setattr(settings.shutil, "which", lambda name: None)  # a Mac: this app's own messages
    assert [(s.label, s.type, s.options) for s in load_config(write(tmp_path, "devices: []\n")).logs] == [
        ("This app's messages", "local", {"app": True, "page": "server"})]
    monkeypatch.setattr(settings.shutil, "which", lambda name: "/usr/bin/journalctl")  # Linux: the system log
    [log] = load_config(write(tmp_path, "devices: []\nsystem: {journal: homenms}\n")).logs
    assert (log.label, log.options) == ("System log", {"journal": "homenms", "page": "server"})

    path = write(tmp_path, "site: {name: Home}\ndevices: []\n")
    editor = ConfigEditor(path)
    assert editor.system() == {"enabled": True, "name": "", "journal": "all", "alarm": True,
                               "limits": {"cpu": 90, "memory": 90, "disk": 90, "temperature": 80, "traffic": None}}
    editor.set_system({"enabled": True, "name": "Pi", "journal": "off", "alarm": False,
                       "limits": {"cpu": 85, "memory": None, "disk": "95", "temperature": 75.5, "traffic": 40}})
    config = editor.save()
    [pi] = [d for d in config.devices if d.builtin]
    assert pi.name == "Pi" and not config.system_alarm and not config.logs
    assert pi.checks["system"]["limits"] == {"cpu": 85, "memory": None, "disk": 95, "temperature": 75.5, "traffic": 40}
    assert list(ConfigEditor(path).doc)[:2] == ["site", "system"]
    with pytest.raises(ConfigError, match="disk limit"):
        ConfigEditor(path).set_system({"limits": {"disk": 0}})
    editor = ConfigEditor(path)
    editor.set_system({"enabled": False})
    assert editor.save().system_device is None and ConfigEditor(path).system()["enabled"] is False


def test_server_journal_lines():
    from homenms.logs import journal_line, local_command
    from homenms.config import LogSource
    line = journal_line(b'{"__REALTIME_TIMESTAMP":"1797698254123456","PRIORITY":"3","SYSLOG_IDENTIFIER":"sshd","_PID":"812","MESSAGE":"Failed password"}')
    assert line == (1797698254.123456, 3, "sshd[812]: Failed password")
    assert journal_line(b'{"MESSAGE":[104,105,255],"_COMM":"kernel"}')[1:] == (None, "kernel: hi�")
    assert journal_line(b"not json") is None and journal_line(b'{"MESSAGE":""}') is None
    source = LogSource("Pi/System log", "Pi", "System log", "local", "localhost", {"journal": "homenms"})
    assert local_command(source, 100)[:4] == ["journalctl", "-f", "-n", "100"] and local_command(source, 0)[-2:] == ["-u", "homenms"]


def test_server_page_and_alarm(tmp_path, monkeypatch):
    import homenms.web
    made = []

    async def quiet(self):
        made.append(self)
    monkeypatch.setattr(homenms.web.Runtime, "start", quiet)
    root = tmp_path / "root"
    fake_proc(root)
    path = write(tmp_path, f"devices: []\nsystem: {{name: Pi, root: '{root}'}}\n")
    with TestClient(create_app(load_config(path), path)) as client:
        reply = client.get("/api/system").json()
        assert reply["enabled"] and reply["name"] == "Pi" and reply["limits"]["disk"] == 90
        assert "Server" in client.get("/server").text
        pi = made[0].poller.devices["Pi"]
        pi.state.update(status="warning", alerts=["Disk / 93% full (limit 90%)"])
        assert client.get("/api/down").json()["warnings"] == [{"name": "Pi", "alerts": ["Disk / 93% full (limit 90%)"]}]
        assert client.get("/api/topology").status_code == 200
    path = write(tmp_path, f"devices: []\nsystem: {{name: Pi, root: '{root}', alarm: false}}\n")
    made.clear()
    with TestClient(create_app(load_config(path), path)) as client:
        made[0].poller.devices["Pi"].state.update(status="warning", alerts=["CPU at 99% (limit 90%)"])
        assert client.get("/api/down").json()["warnings"] == []  # kept off the Home page


def test_photo_place_from_gps(tmp_path):
    import gzip, struct
    from homenms.photos import exif
    from homenms.places import Places
    # Exif with a GPS directory only: 50° 12' 36" N, 5° 28' 48" W (St Ives).
    entries = [(1, 2, 2, int.from_bytes(b"N\0\0\0", "big")), (2, 5, 3, 0), (3, 2, 2, int.from_bytes(b"W\0\0\0", "big")), (4, 5, 3, 0)]
    gps_at = 8 + 2 + 12 + 4
    data_at = gps_at + 2 + 12 * len(entries) + 4
    lat, lon = data_at, data_at + 24
    entries[1], entries[3] = (2, 5, 3, lat), (4, 5, 3, lon)
    tiff = b"MM\0\x2a" + struct.pack(">I", 8) + struct.pack(">H", 1) + struct.pack(">HHII", 0x8825, 4, 1, gps_at) + b"\0" * 4
    tiff += struct.pack(">H", len(entries)) + b"".join(struct.pack(">HHII", *e) for e in entries) + b"\0" * 4
    tiff += struct.pack(">6I", 50, 1, 12, 1, 36, 1) + struct.pack(">6I", 5, 1, 28, 1, 48, 1)
    app1 = b"Exif\0\0" + tiff
    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + b"\xff\xda\0\2")
    day, gps = exif(photo)
    assert day is None and abs(gps[0] - 50.21) < 1e-6 and abs(gps[1] + 5.48) < 1e-6
    path = tmp_path / "places.tsv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("St Ives\tEngland\tGB\t50.2108\t-5.4808\nPenzance\tEngland\tGB\t50.1186\t-5.5371")
    places = Places(path)
    places.prepare()
    assert places.name(*gps) == "St Ives, England"
    assert places.name(10.0, 10.0) is None


def test_photo_place_written_in(tmp_path):
    import struct
    from homenms.photos import metadata
    xmp = (b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta><rdf:Description photoshop:City=\"St Ives\" "
           b"photoshop:State=\"Cornwall\" photoshop:Country=\"United Kingdom\"/></x:xmpmeta>")
    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe1" + struct.pack(">H", len(xmp) + 2) + xmp + b"\xff\xda\0\2")
    assert metadata(photo) == (None, None, "St Ives, Cornwall")
    record = lambda tag, text: b"\x1c\x02" + bytes([tag]) + struct.pack(">H", len(text)) + text
    iptc = b"Photoshop 3.0\0" + b"8BIM\x04\x04\0\0\0\0\0\0" + record(92, b"Harbour") + record(90, b"Mousehole")
    photo.write_bytes(b"\xff\xd8\xff\xed" + struct.pack(">H", len(iptc) + 2) + iptc + b"\xff\xda\0\2")
    assert metadata(photo)[2] == "Harbour, Mousehole"
