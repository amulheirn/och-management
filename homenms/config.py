"""Load and validate config.yaml, expanding ${VAR} from the environment / .env."""
import os
import re
import shutil
import socket
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml

DEVICE_TYPES = ("firewall", "router", "printer", "camera", "server", "accesspoint", "switch", "nas", "battery", "tv", "alarm", "car", "other")
VENDORS = ("apple", "canon", "fortinet", "foscam", "imou", "lg", "netgear", "raspberrypi", "sigenergy", "synology", "xsense", "fiat")  # the ones with an icon
CARD_STYLES = ("graph", "bar", "number")
# Also keeps a host from being read as a command-line option by ping or ssh.
HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]*$")
MAC = re.compile(r"^[0-9A-Fa-f]{2}([:-]?)[0-9A-Fa-f]{2}(\1[0-9A-Fa-f]{2}){4}$")
DEFAULT_THRESHOLDS = {"cpu": 90, "memory": 90, "storage": 90, "supply": 15}


class ConfigError(Exception):
    pass


@dataclass
class Device:
    name: str
    host: str
    type: str = "other"
    poll_interval: int = 60
    checks: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    thresholds: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    vendor: str = "auto"     # auto | none | one of VENDORS
    card: List[Dict[str, str]] = field(default_factory=list)  # what the dashboard card shows; empty for the usual
    sleeps: bool = False     # often switched off (a photo printer): not answering means off, not a fault
    link: Optional[str] = None  # the device's own web page, opened from its card
    builtin: bool = False    # the computer this app runs on: added by the app, shown on the Server page


@dataclass
class LogSource:
    id: str
    device: str
    label: str
    type: str                # syslog | ssh | fritzbox (read by the FRITZ!Box check)
    host: str
    options: Dict[str, Any]
    traffic: bool = False    # shown on the Traffic page and counted in top talkers
    port: int = 0            # syslog only


@dataclass(frozen=True)
class CloudflareSettings:
    """Reading visitor figures for your domains from Cloudflare's analytics."""
    token: str
    email: Optional[str]                               # only with the older Global API Key
    domains: Tuple[Tuple[str, Optional[str]], ...]     # (domain, its zone ID if given)

    def __repr__(self) -> str:  # never the token, in logs or errors
        return f"CloudflareSettings(domains={self.domains!r})"


@dataclass
class Config:
    devices: List[Device]
    credentials: Dict[str, Dict[str, Any]]
    database: Path
    host: str = "127.0.0.1"
    port: int = 8080
    retention_days: int = 30
    logs: List[LogSource] = field(default_factory=list)
    syslog_host: str = "0.0.0.0"
    syslog_port: int = 5514
    log_retention_days: int = 7
    log_max_lines: int = 200000
    require_login: bool = False
    site_name: str = "Home network"
    site_location: Optional[Tuple[float, float]] = None  # latitude, longitude: for dark pages after sunset
    weather: bool = True  # the home page's forecast, looked up online for the site's place
    slideshow_folder: Optional[Path] = None  # photos for the home page, such as a NAS share mounted here
    slideshow_every: int = 3600  # seconds each photo is shown
    calendars: List[Tuple[str, str]] = field(default_factory=list)  # (name, private iCal link) for the home page's day
    links: List[Dict[str, str]] = field(default_factory=list)  # for the network map: {from, to}, "Device" or "Device:port"
    system_device: Optional[str] = None  # the name the computer running this app goes by, if it's watched
    system_alarm: bool = True
    cloudflare: Optional[CloudflareSettings] = None  # visitor figures for your domains, on the Websites page  # whether its readings over their limits also go on the Home page's alarm
    vpn: List[str] = field(default_factory=list)  # owners or addresses to mark as VPN, besides the well-known ones


def read_env_file(path: Path) -> Dict[str, str]:
    """Minimal .env reader."""
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _expand(node: Any, env: Mapping[str, str]) -> Any:
    # Expanding after YAML parsing means passwords can contain any character.
    if isinstance(node, dict):
        return {k: _expand(v, env) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand(v, env) for v in node]
    if isinstance(node, str):
        def sub(match):
            if match.group(1) not in env:
                raise ConfigError(f"${{{match.group(1)}}} is used in the config but not set in .env")
            return env[match.group(1)]
        return re.sub(r"\$\{(\w+)\}", sub, node)
    return node


def _interval(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 5:
        raise ConfigError(f"{where}: poll_interval must be a whole number of seconds, 5 or more")
    return value


def _vpn(value: Any) -> List[Any]:
    if not isinstance(value or [], list):
        raise ConfigError("vpn must be a list of company names or addresses")
    return value or []


def _port(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ConfigError(f"{where}: port must be a number from 1 to 65535")
    return value


def _check_credential(name: str, cred: Any) -> None:
    if not isinstance(cred, dict):
        raise ConfigError(f"credential '{name}' must be a mapping")
    version = str(cred.get("version", ""))
    if version in ("1", "2c"):
        if not cred.get("community"):
            raise ConfigError(f"credential '{name}': community is required for SNMP v{version}")
    elif version == "3":
        if not cred.get("username"):
            raise ConfigError(f"credential '{name}': username is required for SNMP v3")
        if cred.get("priv_key") and not cred.get("auth_key"):
            raise ConfigError(f"credential '{name}': priv_key needs an auth_key as well")
        for key in ("auth_key", "priv_key"):
            if cred.get(key) is not None and len(str(cred[key])) < 8:
                raise ConfigError(f"credential '{name}': {key} must be at least 8 characters")
    elif version == "web":  # the password for a device's own web pages
        if not cred.get("password"):
            raise ConfigError(f"credential '{name}': password is required")
    else:
        raise ConfigError(f"credential '{name}': version must be 1, 2c, 3 or web")


def _log_sources(device: Device, entries: Any, syslog_port: int) -> List[LogSource]:
    sources = []
    for options in entries or []:
        kind = options.get("type") if isinstance(options, dict) else None
        if kind not in ("syslog", "ssh"):
            raise ConfigError(f"{device.name}: each log needs type: syslog or type: ssh")
        if kind == "ssh" and sum(bool(options.get(k)) for k in ("file", "journal", "command")) != 1:
            raise ConfigError(f"{device.name}: an ssh log needs exactly one of file, journal or command")
        key = str(options.get("label") or options.get("file") or ("journal" if options.get("journal") else kind))
        traffic = options.get("page") == "traffic"
        label = "Traffic" if traffic and not options.get("label") else key
        port = _port(options.get("port", syslog_port), device.name) if kind == "syslog" else 0
        source = LogSource(f"{device.name}/{key}", device.name, label, kind, device.host, options, traffic, port)
        if any(s.id == source.id for s in sources):
            raise ConfigError(f"{device.name}: each log needs a different label")
        if any(s.type == kind == "syslog" and s.port == port for s in sources):
            raise ConfigError(f"{device.name}: each syslog log needs its own port")
        sources.append(source)
    return sources


def website_host(url: str) -> str:
    """The host name in a web address, or ConfigError if it isn't one."""
    parts = urllib.parse.urlsplit(url)
    try:
        parts.port  # noqa: B018 - raises if the port isn't a number
    except ValueError:
        raise ConfigError(f"'{url}' has a port that isn't a number")
    if parts.scheme not in ("http", "https") or not parts.hostname or not HOST.match(parts.hostname):
        raise ConfigError(f"'{url}' is not a web address: it should start with https://")
    return parts.hostname


def _links(entries: Any, devices: List[Device]) -> List[Dict[str, str]]:
    """Links for the network map that it can't work out itself: each end "Device" or "Device:port"."""
    if not isinstance(entries or [], list):
        raise ConfigError("links must be a list, each with from and to")
    names, result = {d.name for d in devices}, []
    for entry in entries or []:
        ends = {side: str((entry or {}).get(side) or "").strip() for side in ("from", "to")}
        for end in ends.values():
            if end.partition(":")[0].strip() not in names:
                raise ConfigError(f"links: '{end}' should be a device's name, optionally with :port")
        result.append(ends)
    return result


def _slideshow(entry: Any, base: Path) -> Tuple[Optional[Path], int]:
    """The home page's photo folder, and how long each photo stays up."""
    if not entry:
        return None, 3600
    if not isinstance(entry, dict) or not str(entry.get("folder") or "").strip():
        raise ConfigError("slideshow needs a folder, such as folder: /Volumes/photo")
    try:
        every = int(entry.get("every", 3600))
    except (TypeError, ValueError):
        raise ConfigError("slideshow: every is a number of seconds, such as 3600 for an hour") from None
    if not 10 <= every <= 7 * 86400:
        raise ConfigError("slideshow: every must be between 10 seconds and a week (604800)")
    return base / Path(str(entry["folder"]).strip()).expanduser(), every


# The computer this app runs on, and the limits its readings are held to: None means no alert.
SYSTEM_DEFAULTS: Dict[str, Optional[float]] = {"cpu": 90, "memory": 90, "disk": 90, "temperature": 80, "traffic": None}
SYSTEM_LIMITS = {"cpu": (1, 100), "memory": (1, 100), "disk": (1, 100), "temperature": (20, 120), "traffic": (0.1, 100000)}


def _system(entry: Any, devices: List[Device], interval: int) -> Tuple[Optional[Device], Optional[LogSource], bool]:
    """The built-in device for this computer, its log, and whether its alerts go on the Home page's alarm."""
    if entry is False:
        return None, None, False
    if not isinstance(entry or {}, dict):
        raise ConfigError("system must be a mapping, such as system: {limits: {disk: 85}}")
    entry = entry or {}
    limits = entry.get("limits") or {}
    if not isinstance(limits, dict) or set(limits) - set(SYSTEM_LIMITS):
        raise ConfigError(f"system: limits can be {', '.join(SYSTEM_LIMITS)}")
    for key, value in limits.items():
        if value is None:
            continue
        low, high = SYSTEM_LIMITS[key]
        try:
            ok = low <= float(value) <= high
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise ConfigError(f"system: the {key} limit must be a number from {low:g} to {high:g}, or left empty for none")
    name = str(entry.get("name") or socket.gethostname().split(".")[0] or "This server").strip()
    taken = {d.name for d in devices}
    if name in taken:  # the computer is also listed as a device (to ping it, say)
        name = f"{name} (this server)"
    options: Dict[str, Any] = {"limits": {k: (None if v is None else float(v)) for k, v in limits.items()}}
    if entry.get("root"):  # a stand-in for /proc and /sys, for trying it out
        options["root"] = str(entry["root"])
    device = Device(name=name, host="localhost", type="server", checks={"system": options}, vendor="auto", builtin=True,
                    poll_interval=_interval(entry.get("poll_interval", min(interval, 30)), name), thresholds=dict(DEFAULT_THRESHOLDS))
    journal = entry.get("journal", True)
    if journal not in (True, False) and not re.match(r"^[\w@.:-]{1,100}$", str(journal)):
        raise ConfigError("system: journal is true (the whole log), false (none) or a service's name, such as homenms")
    log = None
    if journal is not False:
        if shutil.which("journalctl"):  # Linux: the system's own log
            log = LogSource(f"{name}/System log", name, "System log", "local", "localhost",
                            {"journal": True if journal is True else str(journal), "page": "server"})
        else:  # elsewhere: this app's own messages
            log = LogSource(f"{name}/App log", name, "This app's messages", "local", "localhost", {"app": True, "page": "server"})
    return device, log, entry.get("alarm", True) is not False


CALENDAR_SCHEMES = ("https://", "http://", "webcal://")


DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$")
ZONE_ID = re.compile(r"^[0-9a-f]{32}$")


def _cloudflare(entry: Any) -> Optional[CloudflareSettings]:
    """cloudflare: {token, email (only for a Global API Key), domains}. Errors never repeat the token: it's a secret."""
    if entry is None or entry is False:
        return None
    if not isinstance(entry, dict):
        raise ConfigError("cloudflare: give an API token and the domains to read")
    token = str(entry.get("token") or "").strip()
    if not token or len(token) > 200 or not token.isprintable() or " " in token:
        raise ConfigError("cloudflare: the API token is missing, or isn't one (it's a single word of letters and numbers)")
    email = str(entry.get("email") or "").strip() or None
    if email and (len(email) > 200 or "@" not in email or not email.isprintable() or " " in email):
        raise ConfigError("cloudflare: the email should be the Cloudflare account's email address")
    if not isinstance(entry.get("domains"), list) or not entry["domains"]:
        raise ConfigError("cloudflare: list the domains to read, such as [example.com]")
    domains: List[Tuple[str, Optional[str]]] = []
    for item in entry["domains"]:
        name, zone = (item.get("name"), item.get("zone")) if isinstance(item, dict) else (item, None)
        name = str(name or "").strip().lower().rstrip(".")
        if not DOMAIN.match(name):
            raise ConfigError(f"cloudflare: '{name}' isn't a domain name, such as example.com")
        if zone is not None and not ZONE_ID.match(str(zone).lower()):
            raise ConfigError(f"cloudflare: {name}'s zone ID should be 32 letters and numbers, from its Overview page in Cloudflare")
        if any(n == name for n, _ in domains):
            raise ConfigError(f"cloudflare: {name} is listed twice")
        domains.append((name, str(zone).lower() if zone else None))
    return CloudflareSettings(token, email, tuple(domains))


def _calendars(entries: Any) -> List[Tuple[str, str]]:
    """Calendars for the home page, each a name and its private iCal link. Errors never repeat the link: it's a secret."""
    if not isinstance(entries or [], list):
        raise ConfigError("calendars must be a list, each with a name and a url")
    result: List[Tuple[str, str]] = []
    for entry in entries or []:
        name, url = str((entry or {}).get("name") or "").strip(), str((entry or {}).get("url") or "").strip()
        if not name or not url:
            raise ConfigError("each calendar needs a name and a url (its private iCal link)")
        if not url.lower().startswith(CALENDAR_SCHEMES) or not url.isprintable() or " " in url:
            raise ConfigError(f"calendar '{name}': the link should start with https:// or webcal://")
        if any(n == name for n, _ in result):
            raise ConfigError(f"the calendar name '{name}' is used twice")
        result.append((name, url))
    return result


def _location(site: Any) -> Optional[Tuple[float, float]]:
    """The site's latitude and longitude, if both are given."""
    latitude, longitude = site.get("latitude"), site.get("longitude")
    if latitude is None and longitude is None:
        return None
    try:
        latitude, longitude = float(latitude), float(longitude)
    except (TypeError, ValueError):
        raise ConfigError("site: give both latitude and longitude, as numbers such as 51.5 and -0.12") from None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ConfigError("site: latitude must be between -90 and 90, and longitude between -180 and 180")
    return latitude, longitude


def _link(value: Any, name: Any) -> Optional[str]:
    """A device's web page: an http or https address, so the dashboard never links to anything else."""
    if value in (None, ""):
        return None
    try:
        website_host(str(value))
    except ConfigError as exc:
        raise ConfigError(f"{name}: the web page link {exc}") from None
    return str(value)


def _websites(entries: Any, devices: List[Device], default_interval: int) -> List[Device]:
    """Web pages to check, listed under websites: in the config. They are devices of type website."""
    if not isinstance(entries or [], list):
        raise ConfigError("websites must be a list, each with a name and a url")
    result: List[Device] = []
    for entry in entries or []:
        name, url = (entry or {}).get("name"), str((entry or {}).get("url") or "")
        if not name or not url:
            raise ConfigError("each website needs a name and a url")
        if any(d.name == str(name) for d in devices + result):
            raise ConfigError(f"the name '{name}' is used twice (device and website names must differ)")
        expect = entry.get("expect")
        if expect is not None and (isinstance(expect, bool) or not isinstance(expect, int) or not 100 <= expect <= 599):
            raise ConfigError(f"{name}: expect must be an HTTP status code such as 200")
        result.append(Device(name=str(name), host=website_host(url), type="website", vendor="none",
                             poll_interval=_interval(entry.get("poll_interval", max(default_interval, 60)), str(name)),
                             checks={"http": {"url": url, **({"expect": expect} if expect else {})}}))
    return result


def load_config(path: Path) -> Config:
    if not path.exists():
        raise ConfigError(f"{path} not found - copy config.example.yaml to get started")
    base = path.resolve().parent
    # Real environment variables take precedence over .env.
    return parse_config(path.read_text(), {**read_env_file(base / ".env"), **os.environ}, base)


def parse_config(content: str, env: Mapping[str, str], base: Path) -> Config:
    try:
        raw = _expand(yaml.safe_load(content) or {}, env)
    except yaml.YAMLError as exc:
        raise ConfigError(f"the config is not valid YAML: {exc}")
    if not isinstance(raw, dict):
        raise ConfigError("the config must contain a mapping at the top level")

    credentials = raw.get("credentials") or {}
    for name, cred in credentials.items():
        _check_credential(name, cred)

    default_interval = _interval(raw.get("poll_interval", 60), "top level")
    server = raw.get("server") or {}
    syslog = raw.get("syslog") or {}
    syslog_port = _port(syslog.get("port", 5514), "syslog")
    devices: List[Device] = []
    logs: List[LogSource] = []
    for entry in raw.get("devices") or []:
        name, host = entry.get("name"), entry.get("host")
        if not name or not host:
            raise ConfigError("every device needs a name and a host")
        if not HOST.match(str(host)):
            raise ConfigError(f"{name}: '{host}' is not a valid host name or address")
        if any(d.name == name for d in devices):
            raise ConfigError(f"device name '{name}' is used twice")
        kind = entry.get("type", "other")
        if kind not in DEVICE_TYPES:
            raise ConfigError(f"{name}: type must be one of {', '.join(DEVICE_TYPES)}")
        vendor = entry.get("vendor", "auto")
        if vendor not in ("auto", "none", *VENDORS):
            raise ConfigError(f"{name}: vendor must be auto, none, {', '.join(VENDORS)}")
        card = entry.get("card") or []
        if not isinstance(card, list) or len(card) > 12 or not all(
                isinstance(i, dict) and len(i) == 1 and set(i) <= set(CARD_STYLES)
                and isinstance(next(iter(i.values())), str) for i in card):
            raise ConfigError(f"{name}: card must be a list of up to 12 lines like 'graph: cpu' ({', '.join(CARD_STYLES)})")
        checks = {k: (v or {}) for k, v in (entry.get("checks") or {"ping": {}}).items()}
        if "snmp" in checks and checks["snmp"].get("credential") not in credentials:
            raise ConfigError(f"{name}: snmp check needs a credential defined under 'credentials'")
        for check, options in checks.items():
            used = options.get("credential")
            if used and used not in credentials:
                raise ConfigError(f"{name}: there is no credential called '{used}'")
            if used and (str(credentials[used]["version"]) == "web") != (check in ("netgear", "fritzbox")):
                raise ConfigError(f"{name}: '{used}' is the wrong kind of credential for the {check} check")
        devices.append(Device(
            name=str(name), host=str(host), type=kind, checks=checks,
            poll_interval=_interval(entry.get("poll_interval", default_interval), name),
            thresholds={**DEFAULT_THRESHOLDS, **(entry.get("thresholds") or {})},
            vendor=vendor, card=card, sleeps=bool(entry.get("sleeps", False)), link=_link(entry.get("link"), name),
        ))
        if "wifi" in checks and not MAC.match(str((checks["wifi"] or {}).get("mac", ""))):
            raise ConfigError(f"{name}: the wifi check needs the device's mac address, like 00:00:5e:00:53:01")
        logs += _log_sources(devices[-1], entry.get("logs"), syslog_port)
        if (checks.get("fritzbox") or {}).get("credential"):  # its event log, read with the line details
            logs.append(LogSource(f"{name}/Event log", str(name), "Event log", "fritzbox", str(host), {}))
    devices += _websites(raw.get("websites"), devices, default_interval)
    system, system_log, system_alarm = _system(raw.get("system"), devices, default_interval)
    if system:
        devices.append(system)
    if system_log:
        logs.append(system_log)
    slideshow_folder, slideshow_every = _slideshow(raw.get("slideshow"), base)
    return Config(
        devices=devices,
        credentials=credentials,
        database=base / raw.get("database", "homenms.db"),
        host=server.get("host", "127.0.0.1"),
        port=int(server.get("port", 8080)),
        retention_days=int(raw.get("retention_days", 30)),
        logs=logs,
        syslog_host=syslog.get("host", "0.0.0.0"),
        syslog_port=syslog_port,
        vpn=[str(v).strip() for v in _vpn(raw.get("vpn")) if str(v).strip()],
        links=_links(raw.get("links"), devices),
        site_name=str((raw.get("site") or {}).get("name") or "Home network"),
        site_location=_location(raw.get("site") or {}),
        weather=(raw.get("site") or {}).get("weather", True) is not False,
        slideshow_folder=slideshow_folder,
        slideshow_every=slideshow_every,
        calendars=_calendars(raw.get("calendars")),
        cloudflare=_cloudflare(raw.get("cloudflare")),
        system_device=system.name if system else None,
        system_alarm=system_alarm,
        require_login=bool(server.get("require_login", False)),
        log_retention_days=int(raw.get("log_retention_days", 7)),
        log_max_lines=int(raw.get("log_max_lines", 200000)),
    )
