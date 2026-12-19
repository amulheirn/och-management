import os
import stat
import time

import pytest
from fastapi.testclient import TestClient

from homenms.auth import Auth, Locked
from homenms.config import ConfigError, load_config
from homenms.configfile import ConfigEditor
from homenms.db import Store
from homenms.logs import LogManager, LogStore
from homenms.talkers import Talkers
from homenms.web import create_app

CONFIG = """\
# top comment
syslog: {host: 127.0.0.1}
credentials:
  v3:
    version: 3
    username: ${T_USER}
    auth_protocol: sha   # keep me
    auth_key: ${T_AUTH}
    priv_key: ${T_PRIV}
devices:
  - name: fw   # the firewall
    type: firewall
    host: 127.0.0.1
    checks:
      snmp: {credential: v3, port: 1, timeout: 0.1, retries: 0, bulk: false}
  # - name: commented out
"""
ENV = "# secrets\nT_USER=monitor\nT_AUTH=authsecret\nT_PRIV=privsecret\n"
HEADER = {"X-HomeNMS": "1"}


@pytest.fixture
def path(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / ".env").write_text(ENV)
    return tmp_path / "config.yaml"


@pytest.fixture
def client(path):
    Auth(path.parent / "auth.json").set_password("andy", "correct horse")
    with TestClient(create_app(load_config(path), path)) as client:
        yield client


def login(client, password="correct horse"):
    return client.post("/api/session", json={"username": "andy", "password": password}, headers=HEADER)


def credential(**changes):
    return {"name": "v3", "version": "3", "username": "monitor", "auth_protocol": "sha256", "auth_key": "",
            "priv_protocol": "aes", "priv_key": "", **changes}


def device(**changes):
    return {"name": "cam", "type": "camera", "host": "127.0.0.1", "poll_interval": None, "ping": True,
            "airport": None, "snmp": None, "logs": [], **changes}


def test_admin_needs_login_and_own_header(client):
    for method, url in (("GET", "config"), ("POST", "devices"), ("PUT", "devices"), ("DELETE", "devices?name=fw"),
                        ("POST", "devices/test?create=true"), ("POST", "credentials"), ("PUT", "credentials"),
                        ("DELETE", "credentials?name=v3")):
        body = {} if method in ("POST", "PUT") else None
        assert client.request(method, f"/api/admin/{url}", json=body, headers=HEADER).status_code == 401
    assert login(client, "wrong").status_code == 401
    response = login(client)
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/admin/config", headers=HEADER).status_code == 200
    assert client.delete("/api/admin/devices?name=fw").status_code == 403  # a forged cross-site request
    client.delete("/api/session", headers=HEADER)
    assert client.get("/api/admin/config", headers=HEADER).status_code == 401


def test_lockout_and_password_change(tmp_path):
    auth = Auth(tmp_path / "auth.json")
    assert auth.login("andy", "anything", "a") is None  # no account yet
    with pytest.raises(ValueError):
        auth.set_password("andy", "short")
    auth.set_password("andy", "correct horse")
    assert stat.S_IMODE(os.stat(auth.path).st_mode) == 0o600
    assert "correct" not in auth.path.read_text()
    token = auth.login("andy", "correct horse", "b")
    assert auth.user(token) == "andy"
    auth.set_password("andy", "battery staple")
    assert auth.user(token) is None
    for _ in range(5):
        assert auth.login("andy", "nope", "c") is None
    with pytest.raises(Locked):
        auth.login("andy", "battery staple", "c")
    assert auth.login("andy", "battery staple", "d")


def test_require_login_covers_everything(path):
    path.write_text(CONFIG + "server: {require_login: true}\n")
    Auth(path.parent / "auth.json").set_password("andy", "correct horse")
    with TestClient(create_app(load_config(path), path)) as client:
        assert client.get("/api/devices").status_code == client.get("/api/logs/sources").status_code == 401
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        assert client.get("/login").status_code == client.get("/static/common.js").status_code == 200
        login(client)
        assert client.get("/api/devices").status_code == 200


def test_live_changes_through_the_api(client, path):
    login(client)
    reply = client.post("/api/admin/devices", headers=HEADER, json=device(
        snmp={"credential": "v3", "port": None, "interfaces": [], "traffic_interface": ""}))
    assert reply.status_code == 200, reply.text
    assert "secret" not in reply.text
    assert [d["name"] for d in client.get("/api/devices").json()["devices"] if not d["builtin"]] == ["fw", "cam"]
    bad = client.post("/api/admin/devices", headers=HEADER, json=device(name="x", host="-oProxyCommand=id"))
    assert bad.status_code == 400 and "not a valid host" in bad.json()["detail"]
    used = client.delete("/api/admin/credentials?name=v3", headers=HEADER)
    assert used.status_code == 400 and "used by fw, cam" in used.json()["detail"]
    trial = client.post("/api/admin/devices/test?create=false", headers=HEADER, json=device(name="cam"))
    assert trial.json()["checks"][0]["name"] == "ping"
    client.delete("/api/admin/devices?name=cam", headers=HEADER)
    assert [d["name"] for d in client.get("/api/devices").json()["devices"] if not d["builtin"]] == ["fw"]
    assert "cam" not in path.read_text()


def test_editing_keeps_comments_and_hand_set_options(path):
    editor = ConfigEditor(path)
    editor.set_credential(credential(username="other", auth_key='new "key" #1'), create=False)
    current = editor.devices()[0]
    current["snmp"]["interfaces"] = ["wan1"]
    current["logs"] = [{"type": "syslog", "page": "traffic"}]
    editor.set_device(current, create=False)
    config = editor.save()
    text, env = path.read_text(), (path.parent / ".env").read_text()
    for kept in ("# top comment", "# keep me", "# the firewall", "# - name: commented out", "bulk: false", "${T_AUTH}"):
        assert kept in text
    assert "# secrets" in env and "new" not in text
    assert load_config(path) == config
    assert config.credentials["v3"] == {"version": 3, "username": "other", "auth_protocol": "sha256",
                                        "auth_key": 'new "key" #1', "priv_protocol": "aes", "priv_key": "privsecret"}
    assert config.devices[0].checks["snmp"]["interfaces"] == ["wan1"] and config.logs[0].traffic
    assert (path.parent / "config.yaml.bak").read_text() == CONFIG
    assert stat.S_IMODE(os.stat(path.parent / ".env").st_mode) == 0o600


def test_credential_add_and_delete_tidies_env(path):
    editor = ConfigEditor(path)
    editor.set_credential({"name": "my cams", "version": "2c", "community": "hush"}, create=True)
    assert editor.save().credentials["my cams"] == {"version": "2c", "community": "hush"}
    assert "hush" not in path.read_text() and 'NMS_MY_CAMS_COMMUNITY="hush"' in (path.parent / ".env").read_text()
    editor = ConfigEditor(path)
    editor.delete_credential("my cams")
    editor.save()
    assert "hush" not in (path.parent / ".env").read_text()


@pytest.mark.parametrize("changes", [
    {"auth_key": "short"}, {"auth_protocol": "rot13"}, {"username": "${HOME}"}, {"auth_protocol": "none"},
    {"auth_key": "line\nbreak-long"}, {"name": "nope"}])
def test_bad_credential_changes_nothing(path, changes):
    editor = ConfigEditor(path)
    with pytest.raises(ConfigError):
        editor.set_credential(credential(**changes), create=False)
        editor.save()
    assert path.read_text() == CONFIG and (path.parent / ".env").read_text() == ENV


def test_web_cannot_set_or_lose_ssh_commands(path):
    path.write_text(CONFIG.replace("  # - name: commented out", "    logs: [{type: ssh, label: x, command: uptime}]"))
    editor = ConfigEditor(path)
    current = editor.devices()[0]
    editor.set_device({**current, "logs": [{"index": 0, "type": "ssh", "command": "rm -rf /"}]}, create=False)
    assert editor.preview().logs[0].options["command"] == "uptime"
    with pytest.raises(ConfigError):
        editor.set_device({**current, "logs": [{"type": "ssh", "label": "y", "command": "id"}]}, create=False)
        editor.preview()


def test_fortigate_lines_are_sorted_and_deduplicated(path):
    path.write_text(CONFIG.replace("  # - name: commented out",
                                   "    logs: [{type: syslog, page: traffic, port: 1001}, {type: syslog, label: sys, port: 1002}]"))
    config, database = load_config(path), path.parent / "t.db"
    store = LogStore(database)
    manager = LogManager(config, store, Talkers(database))
    manager.by_address = {("10.0.0.1", s.port): s for s in config.logs}
    traffic = b'<189>date=2026-12-17 eventtime=1 type="traffic" subtype="forward" srcip=10.0.0.5 sentbyte=5 rcvdbyte=7'
    event = b'<189>date=2026-12-17 eventtime=2 type="event" logdesc="login"'
    for port in (1001, 1002):
        for line in (traffic, event):
            manager.syslog("10.0.0.1", port, line)
    manager.syslog("10.0.0.1", 1001, b"<13>not fortigate")
    manager.syslog("10.0.0.1", 1001, b"<13>not fortigate")
    manager.syslog("10.9.9.9", 1001, b"<13>stranger")
    manager.flush()
    assert ["type=\"traffic\"" in r["message"] for r in store.query("fw/syslog")] == [True, False, False]
    assert [r["message"][:4] for r in store.query("fw/sys")] == ["date"]
    assert manager.talkers.top("fw", 0)["client"][0]["down"] == 7


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def test_site_name_and_logo(client, path):
    assert client.put("/api/admin/site", json={"name": "x"}, headers=HEADER).status_code == 401
    assert client.put("/api/admin/logo", content=PNG, headers=HEADER).status_code == 401
    login(client)
    assert client.put("/api/admin/site", json={"name": "<b>Coach</b> House"}, headers=HEADER).json()["site"]["name"] == "<b>Coach</b> House"
    page = client.get("/").text
    assert "&lt;b&gt;Coach&lt;/b&gt; House" in page and "<b>Coach" not in page and 'class="logo"' not in page
    assert path.read_text().startswith("# top comment") and "# the firewall" in path.read_text()
    assert client.put("/api/admin/logo", content=b"<html><script>", headers=HEADER).status_code == 400
    assert client.put("/api/admin/logo", content=PNG + b"0" * 1_000_000, headers=HEADER).status_code == 413
    assert client.put("/api/admin/logo", content=b"<svg onload='x'/>", headers=HEADER).json()["site"]["logo"]
    logo = client.get("/logo")
    assert logo.headers["content-type"] == "image/svg+xml" and "sandbox" in logo.headers["content-security-policy"]
    assert 'class="logo"' in client.get("/login").text
    client.delete("/api/admin/logo", headers=HEADER)
    assert client.get("/logo").status_code == 404


def test_rename_keeps_history(client, path):
    login(client)
    config = load_config(path)
    store = Store(config.database)
    now = int(time.time()) // 60 * 60
    store.write("fw", now, {"cpu": 5})
    store.write("fw2", now, {"cpu": 6})
    LogStore(config.database).write([("fw/syslog", now, 6, "mine"), ("fw2/syslog", now, 6, "not mine")])
    current = client.get("/api/admin/config", headers=HEADER).json()["devices"][0]
    reply = client.put("/api/admin/devices", headers=HEADER, json={**current, "original": "fw", "name": "Front wall"})
    assert reply.status_code == 200, reply.text
    assert [d["name"] for d in client.get("/api/devices").json()["devices"] if not d["builtin"]] == ["Front wall"]
    assert store.history("Front wall", ["cpu"], 0, 60)["cpu"] == [[now, 5.0]] and store.history("fw2", ["cpu"], 0, 60)["cpu"]
    logs = LogStore(config.database)
    assert [r["message"] for r in logs.query("Front wall/syslog")] == ["mine"] and len(logs.query("fw2/syslog")) == 1
    assert "# the firewall" in path.read_text()


def test_card_and_vendor(path):
    editor = ConfigEditor(path)
    current = editor.devices()[0]
    assert current["card"] == [] and current["vendor"] == "auto"
    card = [{"graph": "if.eth0"}, {"bar": "storage./volume1"}]
    editor.set_device({**current, "type": "nas", "vendor": "synology", "card": card}, create=False)
    saved = editor.save().devices[0]
    assert (saved.type, saved.vendor, saved.card) == ("nas", "synology", card)
    for bad in ({"card": [{"pie": "cpu"}]}, {"vendor": "acme"}):
        editor = ConfigEditor(path)
        with pytest.raises(ConfigError):
            editor.set_device({**current, **bad}, create=False)
            editor.preview()


def test_web_password_credential(client, path):
    login(client)
    reply = client.post("/api/admin/credentials", headers=HEADER, json={"name": "switches", "version": "web", "password": "hush-hush"})
    assert reply.status_code == 200 and "hush-hush" not in reply.text + path.read_text()
    switch = device(name="sw", type="switch", netgear=True, netgear_credential="switches")
    reply = client.post("/api/admin/devices", headers=HEADER, json=switch)
    assert reply.status_code == 200, reply.text
    assert [d["netgear_credential"] for d in reply.json()["devices"]] == [None, "switches"]
    assert load_config(path).credentials["switches"] == {"version": "web", "password": "hush-hush"}
    assert client.delete("/api/admin/credentials?name=switches", headers=HEADER).status_code == 400
    for wrong in (dict(switch, netgear_credential="v3"), device(name="sw", snmp={"credential": "switches"})):
        assert client.put("/api/admin/devices", headers=HEADER, json=wrong).status_code == 400
