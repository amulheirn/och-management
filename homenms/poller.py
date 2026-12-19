"""Runs every device's checks on its own schedule and keeps the latest state."""
import asyncio
import logging
import time
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from .collectors import COLLECTORS, CheckResult
from .collectors.snmp import SnmpCollector
from .collectors.wifi import WifiCollector
from .config import Config, ConfigError, Device
from .db import Store
from .presence import WIFI

log = logging.getLogger(__name__)

STATUS_VALUE = {"down": 0, "warning": 1, "up": 2, "off": 3}
FOLLOW = 10  # seconds between quick reads of an access point's clients while a watched device (a car) is on it
FOLLOW_FOR = 30 * 60  # then back to the usual polls, in case it stays connected (charging, say)
# Device types that are often switched off: not answering means off, not a fault.
SLEEPERS = ("tv",)


def validate(config: Config) -> None:
    """The checks load_config can't make without knowing about the collectors."""
    for device in config.devices:
        unknown = set(device.checks) - set(COLLECTORS)
        if unknown:
            raise ConfigError(f"{device.name}: unknown check {', '.join(sorted(unknown))}")
    for name, cred in config.credentials.items():
        if cred["version"] == "web":
            continue
        try:
            SnmpCollector.make_auth(cred)
        except ConfigError as exc:
            raise ConfigError(f"credential '{name}': {exc}")


def credentials_for(device: Device, config: Config) -> Dict[str, Any]:
    return {check: config.credentials.get(options.get("credential")) for check, options in device.checks.items()}


class DevicePoller:
    def __init__(self, device: Device, config: Config):
        self.device = device
        self.credentials = credentials_for(device, config)
        self.collectors = {name: COLLECTORS[name](device, options, config)
                           for name, options in device.checks.items()}
        self.state: Dict[str, Any] = {
            "name": device.name, "type": device.type, "host": device.host,
            "poll_interval": device.poll_interval, "status": "pending", "last_poll": None,
            "last_seen": None, "checks": [], "alerts": [], "facts": {}, "metrics": [],
            "interfaces": [], "traffic_interface": None, "card": device.card, "clients": None,
            "vendor": None if device.vendor in ("auto", "none") else device.vendor,
            "url": (device.checks.get("http") or {}).get("url"),  # websites
            "link": device.link,
            "builtin": device.builtin,
        }

    async def _run(self, name: str) -> CheckResult:
        try:
            return await self.collectors[name].poll()
        except Exception as exc:
            log.exception("%s: %s check crashed", self.device.name, name)
            return CheckResult(ok=False, error=f"{type(exc).__name__}: {exc}")

    async def poll(self) -> Dict[str, Any]:
        names = list(self.collectors)
        # Ping goes first, alone: the other checks can keep a small device busy enough to slow its replies.
        results = {"ping": await self._run("ping")} if "ping" in names else {}
        rest = [n for n in names if n not in results]
        results.update(zip(rest, await asyncio.gather(*(self._run(n) for n in rest))))
        results = {n: results[n] for n in names}
        now = int(time.time())
        good = [r for r in results.values() if r.ok]
        alerts = [f"{n} check failed: {r.error}" for n, r in results.items() if not r.ok]
        alerts += [a.text for r in good for a in r.alerts]
        facts: Dict[str, str] = {}
        for r in good or results.values():  # when all fail, what they saw (such as a web page's answer)
            facts.update(r.facts)
        off = any(r.asleep for r in good) or (not good and (self.device.type in SLEEPERS or self.device.sleeps))
        if off:
            alerts = []
        self.state = {
            **self.state,
            "status": "off" if off else "down" if not good else "warning" if alerts else "up",
            "last_poll": now,
            "last_seen": now if good else self.state["last_seen"],
            "checks": [{"name": n, "ok": r.ok, "error": r.error} for n, r in results.items()],
            "alerts": list(dict.fromkeys(alerts)),
            "facts": facts or self.state["facts"],  # keep identity details while down
            "metrics": [asdict(m) for r in good for m in r.metrics],
            "interfaces": [i for r in good for i in r.interfaces],
            "traffic_interface": next((r.traffic_interface for r in good if r.traffic_interface),
                                      self.state["traffic_interface"]),
            "clients": next((r.clients for r in good if r.clients is not None), None),
            "vendor": next((r.vendor for r in good if r.vendor), self.state["vendor"])
            if self.device.vendor == "auto" else self.state["vendor"],
        }
        return self.state

    def samples(self) -> Dict[str, float]:
        return {"status": STATUS_VALUE[self.state["status"]],
                **{m["key"]: m["value"] for m in self.state["metrics"]}}

    def close(self) -> None:
        for collector in self.collectors.values():
            collector.close()


class Poller:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.devices = {d.name: DevicePoller(d, config) for d in config.devices}
        self.tasks: List[asyncio.Task] = []
        self.following: Dict[str, asyncio.Task] = {}  # access point -> its quick reads, while a car is on it
        self.followers: Dict[str, SnmpCollector] = {}  # their own SNMP sessions, apart from the usual polls

    def start(self) -> None:
        self.tasks = [asyncio.create_task(self._loop(d)) for d in self.devices.values()]
        self.tasks.append(asyncio.create_task(self._prune_loop()))

    async def _loop(self, poller: DevicePoller) -> None:
        previous: Optional[str] = None
        while True:
            started = time.monotonic()
            try:
                state = await poller.poll()
                self.store.write(poller.device.name, state["last_poll"], poller.samples())
                if state["clients"] is not None:  # an access point: who is on it, for presence checks
                    WIFI.report(poller.device.name, state["clients"], poller.device.poll_interval)
                    self._signals(state["clients"], state["last_poll"])
                    if WIFI.signals(state["clients"]):
                        self._follow(poller)
                if state["status"] != previous:
                    log.info("%s is %s %s", state["name"], state["status"], "; ".join(state["alerts"]))
                    previous = state["status"]
            except Exception:  # e.g. disk full: keep trying
                log.exception("%s: poll failed", poller.device.name)
            await asyncio.sleep(max(1, poller.device.poll_interval - (time.monotonic() - started)))

    def _signals(self, clients: List[Dict[str, Any]], ts: int) -> None:
        for device, signal in WIFI.signals(clients).items():
            self.store.write(device, ts, {"signal": signal})

    def _follow(self, poller: DevicePoller) -> None:
        """Read the access point's clients every few seconds while a watched device is on it."""
        name = poller.device.name
        if name in self.following and not self.following[name].done():
            return
        if name not in self.followers:
            options = poller.device.checks.get("snmp")
            if not options or options.get("credential") not in self.config.credentials:
                return
            self.followers[name] = SnmpCollector(poller.device, options, self.config)
        task = asyncio.create_task(self._follow_loop(name, self.followers[name]))
        self.following[name] = task
        self.tasks = [t for t in self.tasks if not t.done()] + [task]

    async def _follow_loop(self, ap: str, snmp: SnmpCollector) -> None:
        until = time.monotonic() + FOLLOW_FOR
        while time.monotonic() < until:
            await asyncio.sleep(FOLLOW)
            try:
                clients = await snmp.airport_clients()
            except Exception as exc:  # the usual poll will notice if the access point has gone
                log.debug("%s: quick client read failed: %s", ap, exc)
                return
            WIFI.report(ap, clients, FOLLOW)
            self._signals(clients, int(time.time()))
            if not WIFI.signals(clients):
                return  # it has gone: asleep or away

    async def _prune_loop(self) -> None:
        while True:
            try:
                self.store.prune(int(time.time()) - self.config.retention_days * 86400)
            except Exception:
                log.exception("pruning old samples failed")
            await asyncio.sleep(3600)

    async def reload(self, config: Config) -> None:
        """Switch to a new config, keeping the state of devices it doesn't change."""
        await self._cancel()
        old, self.devices, self.config = self.devices, {}, config
        for device in config.devices:
            same = old.get(device.name)
            if same and same.device == device and same.credentials == credentials_for(device, config):
                self.devices[device.name] = old.pop(device.name)
            else:
                self.devices[device.name] = DevicePoller(device, config)
        for leftover in old.values():
            leftover.close()
        for follower in self.followers.values():
            follower.close()
        self.followers, self.following = {}, {}
        WIFI.watched = {c.mac: name for name, d in self.devices.items() for c in d.collectors.values()
                        if isinstance(c, WifiCollector) and c.mac}  # without devices that have gone
        WIFI.forget(list(self.devices))
        self.start()

    async def _cancel(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def stop(self) -> None:
        await self._cancel()
        for device in self.devices.values():
            device.close()
        for follower in self.followers.values():
            follower.close()
