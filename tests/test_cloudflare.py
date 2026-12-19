"""Cloudflare's visitor figures, read from a stand-in for its API."""
import asyncio
import http.server
import json
import re
import threading
import time
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from homenms import cloudflare as module
from homenms.cloudflare import Cloudflare, action_word, device_name
from homenms.config import CloudflareSettings, ConfigError, load_config
from homenms.configfile import ConfigEditor
from homenms.db import Store
from homenms.web import create_app

ZONE = "0123456789abcdef0123456789abcdef"
TOKEN = "good-token-0123456789abcdef"
KEY = "0123456789abcdef0123456789abcdef01234"  # a Global API Key


def stamp(text):
    import datetime as dt
    return int(dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp())


def fake_cloudflare(html_filter=True):
    """Answers as Cloudflare's API does: /zones by name, and GraphQL for one zone's figures."""
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def allowed(self):
            return (self.headers.get("Authorization") == f"Bearer {TOKEN}"
                    or (self.headers.get("X-Auth-Email") == "me@example.com" and self.headers.get("X-Auth-Key") == KEY))

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            asked.append(("GET", url.path, urllib.parse.parse_qs(url.query)))
            if not self.allowed():
                return self.answer(403, {"success": False, "errors": [{"code": 9109, "message": "Unauthorized to access requested resource"}]})
            name = urllib.parse.parse_qs(url.query).get("name", [""])[0]
            return self.answer(200, {"success": True, "result": [{"id": ZONE, "name": name}] if name == "example.com" else []})

        def do_POST(self):
            query = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["query"]
            asked.append(("POST", self.path, query))
            if not self.allowed():
                return self.answer(200, {"data": None, "errors": [{"message": "not authorized for that account", "extensions": {"code": "authz"}}]})
            assert f'zoneTag: "{ZONE}"' in query
            if "settings" in query:
                limits = {"enabled": True, "maxDuration": 86400, "notOlderThan": 2678400, "maxPageSize": 10000}
                return self.zone({"settings": {"httpRequestsAdaptiveGroups": limits, "firewallEventsAdaptive": limits}})
            since, until = (stamp(t) for t in re.findall(r'datetime_(?:geq|lt): "([^"]+)"', query)[:2])
            assert until - since <= 86400 and 'requestSource: "eyeball"' in query.split("firewallEvents")[0] or "firewallEvents" in query
            if "hours:" in query:
                hours = range(since // 3600 * 3600, until, 3600)
                return self.zone({
                    "hours": [row for h in hours for row in (
                        {"count": 30, "sum": {"edgeResponseBytes": 3000, "visits": 4}, "dimensions": {"datetimeHour": iso(h), "cacheStatus": "hit"}},
                        {"count": 10, "sum": {"edgeResponseBytes": 1000, "visits": 1}, "dimensions": {"datetimeHour": iso(h), "cacheStatus": "dynamic"}})],
                    "failed": [{"count": 2, "dimensions": {"datetimeHour": iso(h)}} for h in hours]})
            if "firewallEventsAdaptive" in query:
                return self.zone({"events": [
                    {"datetime": iso(until - 60), "action": "block", "source": "firewallManaged", "clientCountryName": "US",
                     "clientRequestHTTPHost": "www.example.com", "clientRequestPath": "/wp-login.php"},
                    {"datetime": iso(until - 120), "action": "managed_challenge", "source": "securitylevel", "clientCountryName": "CN",
                     "clientRequestHTTPHost": "www.example.com", "clientRequestPath": "/"}]})
            if "edgeResponseContentTypeName" in query and not html_filter:
                return self.answer(200, {"data": None, "errors": [{"message": "unknown field edgeResponseContentTypeName"}]})
            if "clientCountryName }" in query:
                return self.zone({"top": [{"count": 700, "dimensions": {"clientCountryName": "GB"}}, {"count": 200, "dimensions": {"clientCountryName": "US"}}]})
            if "clientRequestPath }" in query:
                return self.zone({"top": [{"count": 50, "dimensions": {"clientRequestHTTPHost": "www.example.com", "clientRequestPath": "/"}}]})
            if "edgeResponseStatus }" in query:
                return self.zone({"top": [{"count": 900, "dimensions": {"edgeResponseStatus": 200}}, {"count": 48, "dimensions": {"edgeResponseStatus": 502}}]})
            return self.answer(200, {"data": None, "errors": [{"message": "unexpected query"}]})

        def zone(self, found):
            return self.answer(200, {"data": {"viewer": {"zones": [found]}}, "errors": None})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/client/v4", asked


def iso(ts):
    return module.iso(ts)


def run(settings, tmp_path, rounds=1, **fake):
    server, api, asked = fake_cloudflare(**fake)
    store = Store(tmp_path / "t.db")

    async def main():
        reader = Cloudflare(settings, store, 30, api=api)
        reader.start()
        await reader.ready(30)
        for _ in range(rounds - 1):
            await reader.read_all()
        await reader.stop()
        return reader
    try:
        return asyncio.run(main()), store, asked
    finally:
        server.shutdown()


def test_reads_a_domains_figures(tmp_path):
    settings = CloudflareSettings(TOKEN, None, (("www.example.com", None),))
    reader, store, asked = run(settings, tmp_path, rounds=2, html_filter=False)
    zone = reader.zones["www.example.com"]
    assert zone.error is None and zone.id == ZONE
    assert [q[2]["name"] for q in asked if q[0] == "GET"] == [["www.example.com"], ["example.com"]]  # found in the domain above
    assert zone.totals["requests"] == 24 * 40 and zone.totals["cached"] == 24 * 30 and zone.totals["visits"] == 24 * 5
    assert zone.totals["errors"] == 48 and zone.totals["bytes"] == 24 * 4000
    now = int(time.time())
    hours = [ts for (ts,) in store.conn.execute("SELECT ts FROM samples WHERE device = ? AND metric = 'requests' ORDER BY ts",
                                                 (device_name("www.example.com"),))]
    assert hours[-1] == now // 3600 * 3600 - 3600  # every finished hour, not the one under way
    assert len(hours) >= 29 * 24 and hours == list(range(hours[0], hours[-1] + 1, 3600))  # a month back, no gaps
    fills = [q for q in asked if q[0] == "POST" and "hours:" in q[2]]
    assert len(fills) <= 2 * 33  # read a day at a time, and the month only once
    lists = zone.lists
    assert lists["countries"]["items"][0] == {"country": "GB", "count": 700}
    assert lists["pages_only"] is False and lists["pages"]["items"][0]["path"] == "/"  # no content-type filter here: all requests
    assert lists["answers"]["items"][1] == {"status": 502, "count": 48}
    assert lists["security"]["count"] == 2 and lists["security"]["kinds"] == {"Blocked": 1, "Challenged": 1}
    assert lists["security"]["recent"][0]["source"] == "Managed rules"
    shown = reader.describe(24)
    assert shown["enabled"] and shown["bucket"] == 3600 and len(shown["zones"][0]["series"]["requests"]) >= 23
    assert reader.describe(720)["bucket"] == 4 * 3600


def test_global_key_and_zone_id(tmp_path):
    settings = CloudflareSettings(KEY, "me@example.com", (("example.com", ZONE),))
    reader, _, asked = run(settings, tmp_path)
    assert reader.zones["example.com"].error is None and not [q for q in asked if q[0] == "GET"]  # the zone ID was given
    assert reader.zones["example.com"].lists["pages_only"] is True


def test_wrong_token_says_what_to_fix(tmp_path):
    bad = "wrong-token-0123456789abcdef"
    reader, _, _ = run(CloudflareSettings(bad, None, (("example.com", None),)), tmp_path)
    error = reader.zones["example.com"].error
    assert "Unauthorized" in error and "Zone · Zone · Read" in error and bad not in error
    reader, _, _ = run(CloudflareSettings(bad, None, (("example.com", ZONE),)), tmp_path)
    error = reader.zones["example.com"].error
    assert "not authorized" in error and "Zone · Analytics · Read" in error
    assert "wrong-token" not in repr(CloudflareSettings(bad, None, ()))


def test_words():
    assert [action_word(a) for a in ("block", "managed_challenge", "challenge_solved", "log", "allow")] == [
        "Blocked", "Challenged", "Let through", "Logged", "Let through"]


def write(tmp_path, text, env=""):
    (tmp_path / "config.yaml").write_text(text)
    (tmp_path / ".env").write_text(env)
    return tmp_path / "config.yaml"


def test_settings_in_the_config(tmp_path):
    for text, words in (("cloudflare: {domains: [example.com]}", "token is missing"),
                        (f"cloudflare: {{token: {TOKEN}, domains: []}}", "list the domains"),
                        (f"cloudflare: {{token: {TOKEN}, domains: ['not a domain']}}", "isn't a domain"),
                        (f"cloudflare: {{token: {TOKEN}, domains: [{{name: example.com, zone: 1234}}]}}", "zone ID"),
                        (f"cloudflare: {{token: {TOKEN}, domains: [example.com, Example.com]}}", "twice")):
        with pytest.raises(ConfigError, match=words) as caught:
            load_config(write(tmp_path, f"devices: []\n{text}\n"))
        assert TOKEN not in str(caught.value)
    config = load_config(write(tmp_path, "devices: []\ncloudflare: {token: '${CF}', domains: [Example.COM, {name: example.org, zone: '%s'}]}\n" % ZONE.upper(),
                               f"CF={TOKEN}\n"))
    assert config.cloudflare == CloudflareSettings(TOKEN, None, (("example.com", None), ("example.org", ZONE)))


def test_admin_saves_the_token_in_env(tmp_path):
    path = write(tmp_path, "site: {name: Home}\ndevices: []\nwebsites:\n  - {name: Blog, url: 'https://www.example.com/'}\n# the end\n")
    editor = ConfigEditor(path)
    assert editor.cloudflare() == {"enabled": False, "domains": [], "email": "", "token": False}
    with pytest.raises(ConfigError, match="paste the API token"):
        editor.set_cloudflare({"domains": "example.com"})
    with pytest.raises(ConfigError, match="doesn't look like"):
        ConfigEditor(path).set_cloudflare({"domains": "example.com", "token": "two words"})
    editor.set_cloudflare({"domains": "https://Example.com/\nexample.org, example.com", "token": TOKEN})
    config = editor.save()
    assert config.cloudflare.domains == (("example.com", None), ("example.org", None))
    text, env = path.read_text(), (tmp_path / ".env").read_text()
    assert TOKEN not in text and "${NMS_CLOUDFLARE_TOKEN}" in text and f'NMS_CLOUDFLARE_TOKEN="{TOKEN}"' in env
    assert list(ConfigEditor(path).doc) == ["site", "devices", "websites", "cloudflare"] and "# the end" in text
    editor = ConfigEditor(path)
    assert editor.cloudflare() == {"enabled": True, "domains": ["example.com", "example.org"], "email": "", "token": True}
    editor.set_cloudflare({"domains": ["example.org"], "token": "", "email": "me@example.com"})  # blank keeps the token
    config = editor.save()
    assert config.cloudflare == CloudflareSettings(TOKEN, "me@example.com", (("example.org", None),))
    editor = ConfigEditor(path)
    editor.set_cloudflare({"enabled": False})
    assert editor.save().cloudflare is None and "NMS_CLOUDFLARE" not in (tmp_path / ".env").read_text()


def test_websites_page_shows_the_figures(tmp_path, monkeypatch):
    server, api, _ = fake_cloudflare()
    monkeypatch.setattr(module, "API", api)
    try:
        path = write(tmp_path, f"devices: []\nsystem: false\ndatabase: {tmp_path / 'nms.db'}\ncloudflare: {{token: '${{CF}}', domains: [example.com]}}\n",
                     f"CF={TOKEN}\n")
        with TestClient(create_app(load_config(path), path)) as client:
            for _ in range(100):
                shown = client.get("/api/cloudflare", params={"hours": 168}).json()
                if shown["zones"][0]["updated"]:
                    break
                time.sleep(0.1)
            zone = shown["zones"][0]
            assert zone["domain"] == "example.com" and zone["error"] is None and zone["totals"]["requests"] == 960
            assert TOKEN not in json.dumps(shown) and len(zone["series"]["visits"]) >= 24 * 6
            assert "cloudflare.js" in client.get("/websites").text
        path = write(tmp_path, "devices: []\nsystem: false\n")
        with TestClient(create_app(load_config(path), path)) as client:
            assert client.get("/api/cloudflare").json()["enabled"] is False
    finally:
        server.shutdown()
