"""HTTP API and pages."""
import asyncio
import datetime as dt
import html
import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .auth import SESSION_SECONDS, Auth, Locked
from .calendars import Calendars
from .cloudflare import Cloudflare
from .collectors.http import Icons
from .config import Config, ConfigError
from .configfile import ConfigEditor
from .db import Store
from .energy import day_energy, solar_top, usage_scale
from .hosts import Hosts, arp_table
from .presence import WIFI, visits
from .photos import Photos
from .places import Places
from .sun import daylight
from .topology import Topology
from .weather import Weather
from .logs import LogManager, LogStore, parse_levels
from .names import Addresses
from .poller import DevicePoller, Poller
from .talkers import BUCKET, Talkers

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
PAGES = {"/": "home.html", "/nerd": "index.html", "/network": "network.html", "/websites": "websites.html", "/traffic": "traffic.html", "/server": "server.html", "/admin": "admin.html", "/login": "login.html"}
PUBLIC = ("/login", "/logo", "/static/", "/api/session", "/api/sun")  # reachable even when require_login is on
TIMELINE_HOURS, TIMELINE_BUCKET = 24, 1800
PHOTO_RESCAN = 3600  # seconds between looks through the photo folder for new photos
COOKIE = "homenms_session"
HEADERS = {
    # Always revalidate, so an upgrade never leaves a browser running old scripts.
    "Cache-Control": "no-cache",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


LOGO_LIMIT = 1_000_000


def image_type(data: bytes) -> Optional[str]:
    """The media type of a logo, judged by its contents."""
    for start, kind in ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif")):
        if data.startswith(start):
            return f"image/{kind}"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    head = data[:2000].decode("utf-8", "ignore").lstrip("\ufeff \r\n\t").lower()
    return "image/svg+xml" if head.startswith(("<svg", "<?xml", "<!--", "<!doctype svg")) and "<svg" in head else None


def rename_history(database: Path, old: str, new: str) -> None:
    """Carry a renamed device's history over. Has its own connection: it runs on a worker thread."""
    conn = sqlite3.connect(str(database), timeout=30)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("samples", "talkers", "flows", "favicons"):
            if table not in tables:
                continue
            with conn:
                conn.execute(f"UPDATE OR REPLACE {table} SET device = ? WHERE device = ?", (new, old))
        with conn:
            conn.execute("UPDATE logs SET source = ? || substr(source, ?) WHERE substr(source, 1, ?) = ?",
                         (new, len(old) + 1, len(old) + 1, f"{old}/"))
    finally:
        conn.close()


class Runtime:
    """The running pollers and log collectors, swapped over when the config changes."""

    def __init__(self, config: Config):
        self.config = config
        self.store = Store(config.database)
        self.log_store = LogStore(config.database)
        self.talkers = Talkers(config.database)
        self.talkers.backfill({s.id: s.device for s in config.logs if s.traffic})
        self.hosts = Hosts(config.database)
        self.topology = Topology(config.database)
        self.hosts.backfill(s.id for s in config.logs if s.type == "syslog")
        WIFI.hosts = self.hosts  # so the car's check can see what the firewall has logged
        self.arp: Optional[asyncio.Task] = None
        self.places = Places(config.database.with_name("places.tsv.gz"))
        self.photos, self.weather, self.calendars = Photos(self.places.name), Weather(), Calendars()
        self.photo_task: Optional[asyncio.Task] = None
        self.scales: Dict[str, Any] = {}  # device: (when worked out, the power gauge's scale)
        self.rescan = asyncio.Event()
        self.poller = Poller(config, self.store)
        self.logs = LogManager(config, self.log_store, self.talkers, self.hosts)
        self.cloudflare = Cloudflare(config.cloudflare, self.store, config.retention_days)
        self.lock = asyncio.Lock()

    async def start(self) -> None:
        self.poller.start()
        self.cloudflare.start()
        await self.logs.start()
        self.arp = asyncio.create_task(self._arp_loop())
        self.photo_task = asyncio.create_task(self._photo_loop())

    async def _photo_loop(self) -> None:
        """Look through the photo folder at the start, hourly, and when it's changed."""
        while True:
            self.rescan.clear()
            try:
                await asyncio.to_thread(self.photos.scan, self.config.slideshow_folder)
                if self.photos.found:
                    await asyncio.to_thread(self.places.prepare)
            except Exception:
                log.exception("looking for photos failed")
            try:
                await asyncio.wait_for(self.rescan.wait(), PHOTO_RESCAN)
            except asyncio.TimeoutError:
                pass

    async def _arp_loop(self) -> None:
        """Addresses for Wi-Fi clients that the firewall's logs haven't mentioned."""
        while True:
            try:
                if any(d.state["clients"] for d in self.poller.devices.values()):
                    for ip, mac in await arp_table():
                        self.hosts.learn(mac, ip)
            except Exception:
                log.exception("reading the ARP table failed")
            await asyncio.sleep(60)

    def clients(self, found: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
        """An access point's clients, with what is known about each."""
        if found is None:
            return None
        names = {d.host: d.name for d in self.config.devices}
        result = [{**c, **self.hosts.describe(c["mac"])} for c in found]
        for client in result:
            client["name"] = names.get(client["ip"]) or client["name"]
        return sorted(result, key=lambda c: (c["name"] is None, (c["name"] or c["ip"] or c["mac"]).lower()))

    async def reload(self, config: Config) -> None:
        old, self.config = self.config, config
        await self.poller.reload(config)
        if old.slideshow_folder != config.slideshow_folder:
            self.rescan.set()
        if (old.cloudflare, old.retention_days) != (config.cloudflare, config.retention_days):
            await self.cloudflare.stop()
            self.cloudflare = Cloudflare(config.cloudflare, self.store, config.retention_days)
            self.cloudflare.start()
        if (old.logs, old.syslog_host) != (config.logs, config.syslog_host):
            await self.logs.stop()
            self.logs = LogManager(config, self.log_store, self.talkers, self.hosts)
            await self.logs.start()

    async def stop(self) -> None:
        for task in (self.arp, self.photo_task):
            if task:
                task.cancel()
        await self.logs.stop()
        await self.cloudflare.stop()
        await self.poller.stop()
        for store in (self.store, self.log_store, self.talkers, self.hosts):
            store.close()


def create_app(config: Config, config_path: Path) -> FastAPI:
    addresses = Addresses()
    auth = Auth(config_path.resolve().parent / "auth.json")
    state: Dict[str, Runtime] = {}

    @asynccontextmanager
    async def lifespan(app):
        state["runtime"] = Runtime(config)
        await state["runtime"].start()
        yield
        await state["runtime"].stop()

    app = FastAPI(title="Home NMS", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def running() -> Runtime:
        return state["runtime"]

    def user(request: Request) -> Optional[str]:
        return auth.user(request.cookies.get(COOKIE))

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if running().config.require_login and not path.startswith(PUBLIC) and not user(request):
            response = (JSONResponse({"detail": "log in first"}, 401) if path.startswith("/api/")
                        else RedirectResponse("/login", 303))
        else:
            response = await call_next(request)
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(ConfigError)
    async def config_error(request: Request, exc: ConfigError):
        return JSONResponse({"detail": str(exc)}, 400)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    logo_path = config_path.resolve().parent / "site-logo"

    def show(page: str) -> HTMLResponse:
        name, logo = html.escape(running().config.site_name), ""
        content = (STATIC / page).read_text(encoding="utf-8")
        if logo_path.exists():
            logo = f'<img class="logo" src="/logo?{int(logo_path.stat().st_mtime)}" alt="">'
        return HTMLResponse(content.replace("<!--site-->", name).replace("<!--logo-->", logo))

    for path, page in PAGES.items():
        app.add_api_route(path, lambda page=page: show(page), methods=["GET"], response_model=None)

    @app.get("/logo")
    def logo():
        if not logo_path.exists():
            raise HTTPException(404, "no logo")
        data = logo_path.read_bytes()
        response = Response(data, media_type=image_type(data))
        # An SVG opened by itself is a document: give it nothing to run or load.
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return response

    # --- login ---

    def own_page(request: Request) -> None:
        # Other sites can't add this header, so they can't act using the admin's cookie.
        if request.headers.get("x-homenms") != "1":
            raise HTTPException(403, "missing X-HomeNMS header")

    @app.get("/api/sun")
    async def sun():
        """Whether it's dark at the site, and when that next changes: for the pages' Auto theme. Not the place itself."""
        where = running().config.site_location
        if not where:
            return {"located": False}
        up, change = daylight(*where)
        return {"located": True, "dark": not up, "next": change}

    # --- home page ---

    @app.get("/api/weather")
    async def weather():
        config = running().config
        if not config.weather:
            return {"enabled": False}
        if not config.site_location:
            return {"enabled": True, "located": False}
        return {"enabled": True, **await running().weather.get(*config.site_location)}

    @app.get("/api/down")
    async def down():
        """What's down just now, for the Home page's alarm: names only, so it stays brief. Also this computer's
        readings over their limits, unless those are kept off the alarm."""
        runtime = running()
        server = runtime.poller.devices.get(runtime.config.system_device or "")
        warnings = [{"name": server.device.name, "alerts": server.state["alerts"]}] \
            if server and runtime.config.system_alarm and server.state["status"] == "warning" else []
        return {"down": [{"name": name, "website": d.state["type"] == "website", "since": d.state["last_seen"]}
                         for name, d in runtime.poller.devices.items() if d.state["status"] == "down"],
                "warnings": warnings}

    @app.get("/api/system")
    async def system():
        """The computer this app runs on, for the Server page: its readings, limits and what else is known."""
        runtime = running()
        poller = runtime.poller.devices.get(runtime.config.system_device or "")
        collector = poller.collectors.get("system") if poller else None
        if not collector:
            return {"enabled": False}
        return {"enabled": True, "name": poller.device.name, "state": poller.state, "limits": collector.limits,
                "alarm": runtime.config.system_alarm, "details": collector.details}

    @app.get("/api/calendar")
    async def calendar():
        calendars = running().config.calendars
        if not calendars:
            return {"enabled": False}
        return {"enabled": True, **await running().calendars.today(calendars)}

    @app.get("/api/power")
    async def power():
        """The house's power use now, from the first home battery that measures it, for the Home page's gauge."""
        runtime, now = running(), int(time.time())
        found = next((p for p in runtime.poller.devices.values()
                      if p.device.type == "battery" and "sigenergy" in p.device.checks), None)
        if not found:
            return {"available": False}
        name = found.device.name
        if name not in runtime.scales or now - runtime.scales[name][0] > 3600:
            runtime.scales[name] = (now, {**usage_scale(runtime.store.conn, name, now),
                                          "solar_top": solar_top(runtime.store.conn, name, now)})
        values = {m["key"]: m["value"] for m in found.state["metrics"]}
        return {"available": True, "device": name, "up": found.state["status"] in ("up", "warning"), "updated": found.state["last_seen"],
                **{key: values.get(f"power.{key}") for key in ("home", "solar", "battery", "grid")},
                "charge": values.get("battery.charge"), "scale": runtime.scales[name][1]}

    @app.get("/api/slideshow")
    async def slideshow(offset: int = Query(0, ge=-100_000, le=100_000)):
        runtime = running()
        return await asyncio.to_thread(runtime.photos.current, runtime.config.slideshow_every, None, offset)

    @app.get("/api/slideshow/photo/{key}")
    async def slideshow_photo(key: str):
        found = await asyncio.to_thread(running().photos.file, key)
        if not found:
            raise HTTPException(404, "no such photo")
        # The address changes when the photo does, so it can be kept a while.
        return FileResponse(found[0], media_type=found[1], headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/session")
    async def session(request: Request):
        return {"user": user(request), "configured": auth.account() is not None,
                "require_login": running().config.require_login}

    @app.post("/api/session", dependencies=[Depends(own_page)])
    async def login(request: Request, response: Response, username: str = Body(max_length=200),
                    password: str = Body(max_length=1000)):
        try:
            token = await asyncio.to_thread(auth.login, username, password, request.client.host)
        except Locked:
            raise HTTPException(429, "Too many attempts. Wait a minute and try again.")
        if not token:
            raise HTTPException(401, "Wrong username or password.")
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
        return {"user": auth.user(token)}

    @app.delete("/api/session", dependencies=[Depends(own_page)])
    async def logout(request: Request, response: Response):
        auth.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE)
        return {}

    # --- monitoring ---

    @app.get("/api/devices")
    async def devices():
        runtime, now = running(), int(time.time())
        return {"now": now, "timeline_bucket": TIMELINE_BUCKET, "devices": [
            {**d.state, "clients": runtime.clients(d.state["clients"]), "timeline": runtime.store.history(
                name, ["status"], now - TIMELINE_HOURS * 3600, TIMELINE_BUCKET, worst=True)["status"]}
            for name, d in runtime.poller.devices.items()]}

    @app.get("/api/topology")
    async def topology():
        runtime = running()
        states = [{**d.state, "clients": runtime.clients(d.state["clients"])} for d in runtime.poller.devices.values()]
        return await asyncio.to_thread(runtime.topology.build, states, runtime.config.links)

    @app.get("/api/history")
    async def history(device: str, metric: List[str] = Query(..., max_length=50),
                      hours: float = Query(24, gt=0, le=24 * 366), worst: List[str] = Query([], max_length=50)):
        """Each metric averaged over buckets of time, or for those in worst (status: was it ever down?) the lowest."""
        runtime = running()
        if device not in runtime.poller.devices:
            raise HTTPException(404, "unknown device")
        # About 200 points per chart, but never finer than the polling interval.
        bucket = max(runtime.poller.devices[device].device.poll_interval, int(hours * 3600 / 200))
        now = int(time.time())
        since = now - int(hours * 3600)
        series = runtime.store.history(device, [m for m in metric if m not in worst], since, bucket)
        series.update(runtime.store.history(device, [m for m in metric if m in worst], since, bucket, worst=True))
        return {"now": now, "since": since, "bucket": bucket, "series": series}

    @app.get("/api/availability")
    async def availability(device: List[str] = Query(..., max_length=100)):
        """How many of their checks devices (websites) answered over the last day, week and 30 days."""
        runtime = running()
        now = int(time.time())
        return {"now": now, "devices": {
            name: {str(hours): dict(zip(("checks", "up", "since"), runtime.store.availability(name, now - hours * 3600)))
                   for hours in (24, 168, 720)}
            for name in device if name in runtime.poller.devices}}

    @app.get("/api/cloudflare")
    async def cloudflare(hours: float = Query(24, gt=0, le=24 * 31)):
        """Visitor figures for your domains, from Cloudflare: the last day's, and each hour's over the time asked for."""
        return running().cloudflare.describe(hours)

    @app.get("/api/visits")
    async def wifi_visits(device: str, days: int = Query(7, ge=1, le=60)):
        """A car's recent spells on the Wi-Fi, newest first, with its signal strength through each."""
        runtime = running()
        if device not in runtime.poller.devices:
            raise HTTPException(404, "unknown device")
        now = int(time.time())
        return {"now": now, "visits": visits(runtime.store.conn, device, now - days * 86400)}

    @app.get("/api/daily")
    async def daily(device: str, metric: str = Query(..., max_length=100), days: int = Query(14, ge=1, le=60)):
        """How much a running total (pages printed) went up each day."""
        runtime = running()
        if device not in runtime.poller.devices:
            raise HTTPException(404, "unknown device")
        return {"days": [{"day": day, "value": value} for day, value in runtime.store.daily_increase(device, metric, days)]}

    @app.get("/api/favicon")
    async def favicon(device: str):
        """A website's icon, as fetched by its check. Served so it can't run anything if opened by itself."""
        runtime = running()
        if device not in runtime.poller.devices:
            raise HTTPException(404, "unknown device")
        icons = Icons(runtime.config.database)
        try:
            found = icons.get(device)
        finally:
            icons.close()
        if not found or not found[0]:
            raise HTTPException(404, "no icon")
        response = Response(found[1], media_type=found[0], headers={"Cache-Control": "max-age=3600"})
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return response

    @app.get("/api/energy")
    async def energy(device: str, day: Optional[str] = Query(None, max_length=10)):
        """Where a home battery's energy came from and went, for one day (default today)."""
        runtime = running()
        if device not in runtime.poller.devices:
            raise HTTPException(404, "unknown device")
        today = dt.date.today()
        try:
            wanted = dt.date.fromisoformat(day) if day else today
        except ValueError:
            raise HTTPException(422, "day must be YYYY-MM-DD") from None
        oldest = today - dt.timedelta(days=runtime.config.retention_days)
        if not oldest <= wanted <= today:
            raise HTTPException(422, f"day must be between {oldest} and {today}")
        return {**day_energy(runtime.store.conn, device, wanted), "today": today.isoformat(), "oldest": oldest.isoformat()}

    @app.get("/api/logs/sources")
    async def log_sources():
        return running().logs.describe()

    # Plain defs, so FastAPI runs these (possibly slow) searches on a worker thread.
    @app.get("/api/logs")
    def log_lines(source: str, q: str = Query("", max_length=200), severity: Optional[int] = Query(None, ge=0, le=7),
                  before: Optional[int] = None, after: Optional[int] = None, limit: int = Query(200, ge=1, le=1000),
                  levels: Optional[str] = Query(None, max_length=40)):
        if source not in running().logs.sources:
            raise HTTPException(404, "unknown log source")
        try:
            wanted = parse_levels(levels)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return running().log_store.query(source, q, severity, before, after, limit, wanted)

    @app.get("/api/talkers")
    def top_talkers(hours: float = Query(24, gt=0, le=24 * 366)):
        """One entry per traffic log; its lists are empty until traffic arrives."""
        since = int(time.time() - hours * 3600)
        result = []
        for source in (s for s in running().config.logs if s.traffic):
            top = running().talkers.top(source.device, since)
            top["destination"] = addresses.label(top["destination"], running().config.vpn)
            result.append({"device": source.device, "source": source.id, **top})
        return result

    @app.get("/api/flows")
    def flows(hours: float = Query(24, gt=0, le=24 * 366)):
        """Traffic between interfaces, per traffic log. Interface state comes from SNMP, if polled."""
        runtime, since = running(), int(time.time() - hours * 3600)
        result = []
        for source in (s for s in runtime.config.logs if s.traffic):
            pairs = runtime.talkers.pairs(source.device, since)
            poller = runtime.poller.devices.get(source.device)
            states = {i["name"]: i["state"] for i in (poller.state["interfaces"] if poller else [])}
            for name in sorted({p[side] for p in pairs for side in "ab"} - set(states)):
                states[name] = None  # carries traffic but isn't polled
            result.append({"device": source.device, "source": source.id, "pairs": pairs,
                           "interfaces": [{"name": n, "state": s} for n, s in states.items()]})
        return result

    @app.get("/api/flows/detail")
    def flow_detail(source: str, a: str = Query(..., max_length=100), b: Optional[str] = Query(None, max_length=100),
                    hours: float = Query(24, gt=0, le=24 * 366)):
        runtime, now = running(), int(time.time())
        found = next((s for s in runtime.config.logs if s.traffic and s.id == source), None)
        if not found:
            raise HTTPException(404, "unknown traffic log")
        since = now - int(hours * 3600)
        bucket = max(1, round(hours * 3600 / 200 / BUCKET)) * BUCKET
        data = runtime.talkers.between(found.device, a, b, since, bucket)
        data.update({side: addresses.label(data[side], runtime.config.vpn) for side in ("near", "far")})
        # Bytes per bucket become average bits per second, with the quiet buckets filled in.
        series, first = {row[0]: row[1:] for row in data.pop("series")}, data.pop("first")
        totals = dict(zip(("sent", "received"), (sum(column) for column in zip(*series.values())))) or {"sent": 0, "received": 0}
        times = range(first // bucket * bucket, now + 1, bucket) if first is not None else []
        rate = lambda t, i: series.get(t, (0, 0))[i] * 8 / min(bucket, max(60, now - t))
        return {**data, "total": totals, "now": now, "since": since, "bucket": bucket,
                "sent": [[t, rate(t, 0)] for t in times], "received": [[t, rate(t, 1)] for t in times]}

    # --- admin ---

    def admin(request: Request) -> None:
        own_page(request)
        if not user(request):
            raise HTTPException(401, "log in first")

    api = APIRouter(prefix="/api/admin", dependencies=[Depends(admin)])

    def listing() -> Dict[str, Any]:
        editor = ConfigEditor(config_path)
        runtime = running()
        photos = runtime.photos
        links = dict(runtime.config.calendars)
        return {"devices": editor.devices(), "websites": editor.websites(), "credentials": editor.credentials(),
                "syslog_port": runtime.config.syslog_port, "site": {"name": runtime.config.site_name, "logo": logo_path.exists(),
                "weather": runtime.config.weather,
                **dict(zip(("latitude", "longitude"), runtime.config.site_location or (None, None)))},
                "slideshow": {**editor.slideshow(), "found": len(photos.found), "error": photos.error,
                              "looked": photos.scanned, "path": str(runtime.config.slideshow_folder or "")},
                "calendars": [{**c, **runtime.calendars.status(links.get(c["name"], ""))} for c in editor.calendars()],
                "system": {**editor.system(), "called": runtime.config.system_device},
                "cloudflare": {**editor.cloudflare(), "status": runtime.cloudflare.status()}}

    async def edit(change) -> Dict[str, Any]:
        async with running().lock:
            editor = ConfigEditor(config_path)
            change(editor)
            await running().reload(editor.save())
            return listing()

    @api.get("/config")
    async def read_config():
        return listing()

    @api.put("/site")
    async def change_site(name: str = Body(embed=True)):
        return await edit(lambda e: e.set_site(name))

    @api.put("/site/location")
    async def change_location(latitude: Any = Body(None), longitude: Any = Body(None), weather: Any = Body(None)):
        def change(editor: ConfigEditor) -> None:
            editor.set_location(latitude, longitude)
            editor.set_weather(weather)
        return await edit(change)

    @api.put("/slideshow")
    async def change_slideshow(folder: Any = Body(""), every: Any = Body(3600)):
        await edit(lambda e: e.set_slideshow(folder, every))
        await asyncio.to_thread(running().photos.scan, running().config.slideshow_folder)  # so the answer says what's there
        return listing()

    @api.put("/logo")
    async def change_logo(request: Request):
        data = b""
        async for chunk in request.stream():
            data += chunk
            if len(data) > LOGO_LIMIT:
                raise HTTPException(413, "The logo must be smaller than 1 MB.")
        if not image_type(data):
            raise HTTPException(400, "The logo must be a PNG, JPEG, WebP, GIF or SVG image.")
        logo_path.write_bytes(data)
        return listing()

    @api.delete("/logo")
    async def remove_logo():
        logo_path.unlink(missing_ok=True)
        return listing()

    @api.put("/cloudflare")
    async def change_cloudflare(data: Dict[str, Any] = Body()):
        """Save, then wait a little for the first reading, so the answer says whether the token works."""
        await edit(lambda e: e.set_cloudflare(data))
        await running().cloudflare.ready(45)
        return listing()

    @api.post("/cloudflare/read")
    async def read_cloudflare():
        await running().cloudflare.read_all(everything=True)
        return listing()

    @api.put("/system")
    async def change_system(data: Dict[str, Any] = Body()):
        return await edit(lambda e: e.set_system(data))

    @api.post("/devices")
    async def add_device(data: Dict[str, Any] = Body()):
        return await edit(lambda e: e.set_device(data, create=True))

    @api.put("/devices")
    async def change_device(data: Dict[str, Any] = Body()):
        old, new = str(data.get("original") or ""), str(data.get("name") or "").strip()
        result = await edit(lambda e: e.set_device(data, create=False))
        if old and old != new:
            await asyncio.to_thread(rename_history, running().config.database, old, new)
        return result

    @api.delete("/devices")
    async def remove_device(name: str):
        return await edit(lambda e: e.delete_device(name))

    @api.post("/devices/test")
    async def test_device(create: bool, data: Dict[str, Any] = Body()):
        """Poll a device once with unsaved settings."""
        editor = ConfigEditor(config_path)
        name = editor.set_device(data, create)
        trial = editor.preview()
        poller = DevicePoller(next(d for d in trial.devices if d.name == name), trial)
        try:
            return await poller.poll()
        finally:
            poller.close()

    @api.post("/websites")
    async def add_website(data: Dict[str, Any] = Body()):
        return await edit(lambda e: e.set_website(data, create=True))

    @api.put("/websites")
    async def change_website(data: Dict[str, Any] = Body()):
        old, new = str(data.get("original") or ""), str(data.get("name") or "").strip()
        result = await edit(lambda e: e.set_website(data, create=False))
        if old and old != new:
            await asyncio.to_thread(rename_history, running().config.database, old, new)
        return result

    @api.delete("/websites")
    async def remove_website(name: str):
        return await edit(lambda e: e.delete_website(name))

    @api.post("/websites/test")
    async def test_website(create: bool, data: Dict[str, Any] = Body()):
        """Check a website once with unsaved settings."""
        editor = ConfigEditor(config_path)
        name = editor.set_website(data, create)
        trial = editor.preview()
        poller = DevicePoller(next(d for d in trial.devices if d.name == name), trial)
        try:
            return await poller.poll()
        finally:
            poller.close()

    async def calendar_saved(change) -> Dict[str, Any]:
        """Save, then read the calendars straight away, so the answer says whether the link works."""
        before = dict(running().config.calendars)
        await edit(change)
        runtime = running()
        for name, url in runtime.config.calendars:
            if before.get(name) != url:
                runtime.calendars.forget(url)
        await runtime.calendars.today(runtime.config.calendars)
        return listing()

    @api.post("/calendars")
    async def add_calendar(data: Dict[str, Any] = Body()):
        return await calendar_saved(lambda e: e.set_calendar(data, create=True))

    @api.put("/calendars")
    async def change_calendar(data: Dict[str, Any] = Body()):
        return await calendar_saved(lambda e: e.set_calendar(data, create=False))

    @api.post("/calendars/test")
    async def test_calendar(data: Dict[str, Any] = Body()):
        """Fetch a calendar's link now and say what came back. A blank link tests the one saved."""
        runtime = running()
        url = str(data.get("url") or "").strip()
        saved = dict(runtime.config.calendars).get(str(data.get("original") or data.get("name") or ""))
        if not url:
            if not saved:
                raise HTTPException(400, "paste the calendar's private iCal link to test it")
            url = saved
        elif not url.lower().startswith(("https://", "http://", "webcal://")):
            raise HTTPException(400, "the link should start with https:// or webcal://: copy it from the calendar's sharing settings")
        report = await runtime.calendars.test(url)
        if url in dict(runtime.config.calendars).values():
            runtime.calendars.forget(url)  # so the Home page reads it afresh too
        return report

    @api.delete("/calendars")
    async def remove_calendar(name: str):
        return await edit(lambda e: e.delete_calendar(name))

    @api.post("/credentials")
    async def add_credential(data: Dict[str, Any] = Body()):
        return await edit(lambda e: e.set_credential(data, create=True))

    @api.put("/credentials")
    async def change_credential(data: Dict[str, Any] = Body()):
        return await edit(lambda e: e.set_credential(data, create=False))

    @api.delete("/credentials")
    async def remove_credential(name: str):
        return await edit(lambda e: e.delete_credential(name))

    app.include_router(api)
    return app
