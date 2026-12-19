"""Edits config.yaml on behalf of the admin page, keeping its comments and layout.

Secrets go to .env, with config.yaml referring to them as ${NAME}. They are never sent back out.
"""
import io
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .auth import write_private
from .config import SYSTEM_DEFAULTS, SYSTEM_LIMITS, Config, ConfigError, parse_config, read_env_file
from .poller import validate

SECRETS = {"1": ("community",), "2c": ("community",), "3": ("auth_key", "priv_key"), "web": ("password",)}
REFERENCE = re.compile(r"^\$\{(\w+)\}$")


def _text(value: Any, what: str) -> str:
    value = str(value if value is not None else "").strip()
    if "${" in value or not value.isprintable():
        raise ConfigError(f"{what} contains characters that aren't allowed")
    return value


class ConfigEditor:
    """One edit: load, change, then preview() or save()."""

    def __init__(self, path: Path):
        self.path = path
        self.env_path = path.resolve().parent / ".env"
        self.yaml = YAML()
        self.yaml.preserve_quotes = True
        self.yaml.width = 4096
        self.yaml.indent(mapping=2, sequence=4, offset=2)
        try:
            self.doc = self.yaml.load(path.read_text()) or {}
        except (OSError, YAMLError) as exc:
            raise ConfigError(f"cannot read {path.name}: {exc}")
        self.env = read_env_file(self.env_path)
        self.env_changes: Dict[str, Optional[str]] = {}

    # --- saving ---

    def _render(self) -> str:
        buffer = io.StringIO()
        self.yaml.dump(self.doc, buffer)
        return buffer.getvalue()

    def preview(self) -> Config:
        """The config as it would be after saving; raises ConfigError if that's invalid."""
        env = {**self.env, **os.environ}
        for name, value in self.env_changes.items():
            if name in os.environ:
                raise ConfigError(f"{name} is set in the app's environment, which overrides .env. Change it there.")
            env.pop(name, None)
            if value is not None:
                env[name] = value
        config = parse_config(self._render(), env, self.path.resolve().parent)
        validate(config)
        return config

    def save(self) -> Config:
        config = self.preview()
        if self.env_changes:
            self._save_env()
        write_private(self.path.with_name(self.path.name + ".bak"), self.path.read_text())
        write_private(self.path, self._render())
        return config

    def _save_env(self) -> None:
        lines = self.env_path.read_text().splitlines() if self.env_path.exists() else []
        changes = dict(self.env_changes)
        result = []
        for line in lines:
            name = line.split("=", 1)[0].strip()
            if "=" in line and name in self.env_changes:
                value = changes.pop(name, None)
                if value is not None:
                    result.append(f'{name}="{value}"')
            else:
                result.append(line)
        result += [f'{name}="{value}"' for name, value in changes.items() if value is not None]
        write_private(self.env_path, "\n".join(result) + "\n")

    # --- credentials ---

    def _section(self, name: str, empty: Any) -> Any:
        if not self.doc.get(name):
            self.doc[name] = empty
        return self.doc[name]

    def _uses(self, credential: str) -> List[str]:
        return [str(d.get("name")) for d in self.doc.get("devices") or []
                if any((options or {}).get("credential") == credential for options in (d.get("checks") or {}).values())]

    def _value(self, raw: Any) -> str:
        match = REFERENCE.match(str(raw))
        return {**self.env, **os.environ}.get(match.group(1), "") if match else str(raw if raw is not None else "")

    def credentials(self) -> List[Dict[str, Any]]:
        result = []
        for name, cred in (self.doc.get("credentials") or {}).items():
            result.append({
                "name": str(name), "version": str(cred.get("version")), "username": self._value(cred.get("username")),
                "auth_protocol": cred.get("auth_protocol", "sha") if cred.get("auth_key") else "none",
                "priv_protocol": cred.get("priv_protocol", "aes") if cred.get("priv_key") else "none",
                "used_by": self._uses(name)})
        return result

    def _store(self, name: str, cred: Any, field: str, value: str) -> None:
        """Put a value in .env, reusing the variable the credential already refers to."""
        if not value.isprintable():
            raise ConfigError(f"{field} contains characters that aren't allowed")
        match = REFERENCE.match(str(cred.get(field, "")))
        if match and self._render().count(match.group(0)) == 1:
            variable = match.group(1)
        else:
            stem = re.sub(r"\W+", "_", f"NMS_{name}_{field}", flags=re.ASCII).upper()
            variable, n = stem, 2
            while variable in self.env or variable in os.environ:
                variable, n = f"{stem}_{n}", n + 1
        self.env_changes[variable] = value
        cred[field] = f"${{{variable}}}"

    def _forget_unused(self, references: List[str]) -> None:
        rendered = self._render()
        for reference in references:
            match = REFERENCE.match(reference)
            if match and reference not in rendered and match.group(1) in self.env:
                self.env_changes[match.group(1)] = None

    def set_credential(self, data: Dict[str, Any], create: bool) -> None:
        name = _text(data.get("name"), "the name")
        if not name:
            raise ConfigError("the credential needs a name")
        credentials = self._section("credentials", {})
        if create and name in credentials:
            raise ConfigError(f"there is already a credential called '{name}'")
        if not create and name not in credentials:
            raise ConfigError(f"there is no credential called '{name}'")
        version = str(data.get("version"))
        if version not in SECRETS:
            raise ConfigError("the type must be SNMP 1, 2c or 3, or a web password")
        cred = credentials.setdefault(name, {})
        before = [str(v) for v in cred.values()]
        cred["version"] = 3 if version == "3" else version
        keep = {"version", *SECRETS[version]}
        if version in ("3", "web"):  # a web password may come with a user name (a FRITZ!Box's does)
            keep |= {"username", "auth_protocol", "priv_protocol"} if version == "3" else {"username"}
            username = _text(data.get("username"), "the username")
            if username != self._value(cred.get("username")):
                if REFERENCE.match(str(cred.get("username", ""))):
                    self._store(name, cred, "username", username)
                else:
                    cred["username"] = username
            if version == "web" and not username:
                keep.discard("username")
            for kind in ("auth", "priv") if version == "3" else ():
                protocol = _text(data.get(f"{kind}_protocol") or "none", "the protocol")
                if protocol == "none":
                    keep -= {f"{kind}_protocol", f"{kind}_key"}
                else:
                    cred[f"{kind}_protocol"] = protocol
        for field in [f for f in cred if f not in keep]:
            del cred[field]
        for field in SECRETS[version]:
            if field not in keep:
                continue
            if data.get(field):  # blank means unchanged
                self._store(name, cred, field, str(data[field]))
            elif field not in cred:
                label = {"community": "community string"}.get(field, field.replace("_key", " password"))
                raise ConfigError(f"enter the {label}")
        self._forget_unused(before)

    def delete_credential(self, name: str) -> None:
        if name not in (self.doc.get("credentials") or {}):
            raise ConfigError(f"there is no credential called '{name}'")
        if self._uses(name):
            raise ConfigError(f"'{name}' is used by {', '.join(self._uses(name))}")
        references = [str(v) for v in self.doc["credentials"].pop(name).values()]
        self._forget_unused(references)

    # --- site ---

    def set_site(self, name: str) -> None:
        name = _text(name, "the name")
        if not name or len(name) > 60:
            raise ConfigError("the site needs a name of up to 60 characters")
        if not self.doc.get("site"):
            # First in the file, above nothing but the opening comment.
            self.doc.insert(0, "site", {"name": name}) if hasattr(self.doc, "insert") else self.doc.update(site={"name": name})
        else:
            self.doc["site"]["name"] = name

    def set_location(self, latitude: Any, longitude: Any) -> None:
        """The site's place, for the Auto theme; both blank to forget it."""
        blank = [v in (None, "") for v in (latitude, longitude)]
        if all(blank):
            for key in ("latitude", "longitude"):
                (self.doc.get("site") or {}).pop(key, None)
            return
        if any(blank):
            raise ConfigError("give both the latitude and the longitude, or neither")
        try:
            latitude, longitude = round(float(latitude), 4), round(float(longitude), 4)
        except (TypeError, ValueError):
            raise ConfigError("the latitude and longitude must be numbers, such as 51.5 and -0.12") from None
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ConfigError("the latitude must be between -90 and 90, and the longitude between -180 and 180")
        if not self.doc.get("site"):
            self.set_site("Home network")
        self.doc["site"]["latitude"], self.doc["site"]["longitude"] = latitude, longitude

    def set_weather(self, on: Any) -> None:
        """Whether the home page looks the forecast up online. On unless switched off."""
        if on in (None, ""):
            return
        if on is True or str(on).lower() in ("true", "on", "1", "yes"):
            (self.doc.get("site") or {}).pop("weather", None)
            return
        if not self.doc.get("site"):
            self.set_site("Home network")
        self.doc["site"]["weather"] = False

    # --- home page photos ---

    def slideshow(self) -> Dict[str, Any]:
        entry = self.doc.get("slideshow") or {}
        return {"folder": str(entry.get("folder") or ""), "every": int(entry.get("every") or 3600)}

    def set_slideshow(self, folder: Any, every: Any) -> None:
        """The folder of photos for the home page; blank to have none."""
        folder = _text(folder, "the folder").strip()
        if not folder:
            self.doc.pop("slideshow", None)
            return
        if len(folder) > 500:
            raise ConfigError("the folder's path is too long")
        found = self.path.resolve().parent / Path(folder).expanduser()
        if not found.is_dir():
            raise ConfigError(f"can't find the folder {found} on this computer. If it's on the NAS, is the share mounted?")
        try:
            every = int(every or 3600)
        except (TypeError, ValueError):
            raise ConfigError("choose how often the photo changes") from None
        entry = {"folder": folder, "every": every}
        if "slideshow" in self.doc:
            self.doc["slideshow"].update(entry)
        elif hasattr(self.doc, "insert"):
            # Just after site:, where it's easy to find.
            keys = list(self.doc)
            self.doc.insert(keys.index("site") + 1 if "site" in keys else 0, "slideshow", entry)
        else:
            self.doc["slideshow"] = entry

    # --- the computer this app runs on ---

    def system(self) -> Dict[str, Any]:
        entry = self.doc.get("system")
        settings = entry if isinstance(entry, dict) else {}
        journal = settings.get("journal", True)
        limits = settings.get("limits") or {}
        return {"enabled": entry is not False, "name": str(settings.get("name") or ""),
                "limits": {k: limits.get(k, default) for k, default in SYSTEM_DEFAULTS.items()},
                "alarm": settings.get("alarm", True) is not False,
                "journal": "all" if journal is True else "off" if journal is False else str(journal)}

    def set_system(self, data: Dict[str, Any]) -> None:
        """Whether to watch this computer, what it's called, its limits (blank for none), and its log."""
        if data.get("enabled") is False:
            self.doc["system"] = False
            return
        entry = self.doc.get("system")
        if not isinstance(entry, dict):
            entry = {}
            if hasattr(self.doc, "insert"):  # near the top, after site: and slideshow:
                keys = [k for k in self.doc if k != "system"]
                after = max([keys.index(k) for k in ("site", "slideshow") if k in keys], default=-1)
                self.doc.pop("system", None)
                self.doc.insert(after + 1, "system", entry)
            else:
                self.doc["system"] = entry
            entry = self.doc["system"]
        name = _text(data.get("name") or "", "the name").strip()
        _set(entry, "name", name or None)
        limits = {}
        for key, (low, high) in SYSTEM_LIMITS.items():
            value = (data.get("limits") or {}).get(key)
            if value in (None, ""):
                limits[key] = None
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ConfigError(f"the {key} limit must be a number") from None
            if not low <= number <= high:
                raise ConfigError(f"the {key} limit must be from {low:g} to {high:g}, or left empty for none")
            limits[key] = int(number) if number.is_integer() else number
        entry["limits"] = limits
        _set(entry, "alarm", None if data.get("alarm", True) else False)
        journal = _text(data.get("journal") or "all", "the log").strip()
        _set(entry, "journal", None if journal == "all" else False if journal == "off" else journal)

    # --- home page calendars ---

    def calendars(self) -> List[Dict[str, Any]]:
        """Each calendar's name and whose it is (Apple, Google...): never its link, which is a secret."""
        result = []
        for entry in self.doc.get("calendars") or []:
            host = urllib.parse.urlsplit(self._value(entry.get("url")).replace("webcal://", "https://", 1)).hostname or ""
            kind = "Apple" if host.endswith("icloud.com") else "Google" if host.endswith("google.com") else host
            result.append({"name": str(entry.get("name")), "kind": kind})
        return result

    def _find_calendar(self, name: str) -> int:
        for i, entry in enumerate(self.doc.get("calendars") or []):
            if str(entry.get("name")) == name:
                return i
        raise ConfigError(f"there is no calendar called '{name}'")

    def set_calendar(self, data: Dict[str, Any], create: bool) -> str:
        """Add a calendar, or change one; a blank link when changing keeps the one saved."""
        name = _text(data.get("name"), "the name")
        url = str(data.get("url") or "").strip()
        if not name or len(name) > 60:
            raise ConfigError("the calendar needs a name of up to 60 characters")
        if create or url:
            if not url:
                raise ConfigError("paste the calendar's private iCal link")
            if not url.lower().startswith(("https://", "http://", "webcal://")) or len(url) > 2000:
                raise ConfigError("the link should start with https:// or webcal://: copy it from the calendar's sharing settings")
        if create:
            if any(str(e.get("name")) == name for e in self.doc.get("calendars") or []):
                raise ConfigError(f"there is already a calendar called '{name}'")
            entry: Any = {"name": name}
            if "calendars" not in self.doc and hasattr(self.doc, "insert"):
                keys = list(self.doc)  # just after the other home page settings, where it's easy to find
                after = max([keys.index(k) for k in ("site", "slideshow") if k in keys], default=-1)
                self.doc.insert(after + 1, "calendars", [])
            self._section("calendars", []).append(entry)
        else:
            entry = self.doc["calendars"][self._find_calendar(str(data.get("original") or name))]
            if name != str(entry.get("name")) and any(str(e.get("name")) == name for e in self.doc["calendars"]):
                raise ConfigError(f"there is already a calendar called '{name}'")
            entry["name"] = name
        if url:
            self._store(f"calendar_{name}", entry, "url", url)
        return name

    def delete_calendar(self, name: str) -> None:
        calendars = self.doc.get("calendars") or []
        entry = calendars[self._find_calendar(name)]
        calendars.remove(entry)
        if not calendars:
            self.doc.pop("calendars", None)
        self._forget_unused([str(entry.get("url"))])

    # --- devices ---

    def devices(self) -> List[Dict[str, Any]]:
        result = []
        for device in self.doc.get("devices") or []:
            checks = device.get("checks")
            checks = {"ping": {}} if checks is None else checks
            snmp, airport = checks.get("snmp"), checks.get("airport")
            result.append({
                "name": str(device.get("name")), "type": device.get("type", "other"), "host": str(device.get("host")),
                "poll_interval": device.get("poll_interval"), "ping": "ping" in checks, "sigenergy": "sigenergy" in checks,
                "fritzbox": "fritzbox" in checks, "fritzbox_credential": (checks.get("fritzbox") or {}).get("credential"),
                "netgear": "netgear" in checks, "webos": "webos" in checks, "cloud": "cloud" in checks, "netgear_credential": (checks.get("netgear") or {}).get("credential"),
                "wifi": None if "wifi" not in checks else {k: str((checks.get("wifi") or {}).get(k) or "") for k in ("mac", "ap", "there", "elsewhere")},
                "vendor": device.get("vendor", "auto"), "card": [dict(i) for i in device.get("card") or []],
                "link": str(device.get("link") or ""),
                "airport": None if "airport" not in checks else str((airport or {}).get("name", device.get("name"))),
                "snmp": None if "snmp" not in checks else {
                    "credential": snmp.get("credential"), "port": snmp.get("port"),
                    "interfaces": [str(i) for i in snmp.get("interfaces") or []],
                    "traffic_interface": snmp.get("traffic_interface")},
                "logs": [{"index": i, **{k: entry.get(k) for k in ("type", "label", "port", "page", "file", "journal", "user")},
                          "command": bool(entry.get("command"))} for i, entry in enumerate(device.get("logs") or [])]})
        return result

    def _find(self, name: str) -> int:
        for i, device in enumerate(self.doc.get("devices") or []):
            if str(device.get("name")) == name:
                return i
        raise ConfigError(f"there is no device called '{name}'")

    def set_device(self, data: Dict[str, Any], create: bool) -> str:
        """Add a device, or change the one called data["original"] (which may give it a new name)."""
        name = _text(data.get("name"), "the name")
        if not name:
            raise ConfigError("the device needs a name")
        if create:
            device: Any = {"name": name}
            self._section("devices", []).append(device)
        else:
            device = self.doc["devices"][self._find(str(data.get("original") or name))]
            _set(device, "name", name)
        device["type"] = _text(data.get("type"), "the type")
        device["host"] = _text(data.get("host"), "the address")
        _set(device, "poll_interval", data.get("poll_interval"))
        if "vendor" in data:
            vendor = _text(data["vendor"], "the vendor")
            _set(device, "vendor", None if vendor == "auto" else vendor)
        if "link" in data:
            link = _text(data["link"], "the web page link")
            _set(device, "link", f"https://{link}" if link and "://" not in link else link)
        if "card" in data:
            card = [{_text(style, "the style"): _text(what, "the graph") for style, what in item.items()} for item in data["card"] or []]
            if card != [dict(i) for i in device.get("card") or []]:
                _set(device, "card", card)

        # Only touch what the form covers; options set by hand in the file are left alone.
        if device.get("checks") is None:
            device["checks"] = {}
        checks = device["checks"]
        for check, wanted in (("ping", data.get("ping")), ("airport", data.get("airport")),
                              ("sigenergy", data.get("sigenergy")), ("netgear", data.get("netgear")), ("snmp", data.get("snmp")),
                              ("fritzbox", data.get("fritzbox"))):
            if not wanted:
                checks.pop(check, None)
            elif checks.get(check) is None:
                checks[check] = {}
        if not checks and not data.get("wifi"):
            raise ConfigError("choose at least one way to check the device")
        if "wifi" in data:
            if not data["wifi"]:
                checks.pop("wifi", None)
            else:
                if checks.get("wifi") is None:
                    checks["wifi"] = {}
                for field in ("mac", "ap", "there", "elsewhere"):
                    _set(checks["wifi"], field, _text(data["wifi"].get(field), f"the Wi-Fi {field}"))
            if not checks:
                raise ConfigError("choose at least one way to check the device")
        if data.get("airport"):
            checks["airport"]["name"] = _text(data["airport"], "the AirPort name")
        if data.get("fritzbox") and "fritzbox_credential" in data:
            _set(checks["fritzbox"], "credential", _text(data["fritzbox_credential"], "the credential"))
        if data.get("netgear") and "netgear_credential" in data:
            _set(checks["netgear"], "credential", _text(data["netgear_credential"], "the credential"))
        if data.get("snmp"):
            for field in ("credential", "port", "traffic_interface"):
                value = data["snmp"].get(field)
                _set(checks["snmp"], field, _text(value, field) if isinstance(value, str) else value)
            interfaces = [_text(i, "an interface name") for i in data["snmp"].get("interfaces") or []]
            if interfaces != [str(i) for i in checks["snmp"].get("interfaces") or []]:
                _set(checks["snmp"], "interfaces", [i for i in interfaces if i])
        self._set_logs(device, data.get("logs") or [])
        return name

    def _set_logs(self, device: Any, rows: List[Dict[str, Any]]) -> None:
        existing = list(device.get("logs") or [])
        result = []
        for row in rows:
            index = row.get("index")
            entry = existing[index] if isinstance(index, int) and 0 <= index < len(existing) else {}
            if not entry.get("command"):  # commands can only be set in the file: they run on your servers
                fields = {"type": row.get("type"), "label": row.get("label")}
                if row.get("type") == "syslog":
                    fields.update(port=row.get("port"), page=row.get("page"), file=None, journal=None, user=None)
                else:
                    fields.update(file=row.get("file"), journal=row.get("journal"), user=row.get("user"), page=None)
                    if entry.get("type") == "syslog":
                        fields["port"] = None
                for field, value in fields.items():
                    _set(entry, field, _text(value, f"the log's {field}") if isinstance(value, str) else value)
            result.append(entry)
        if result != existing:
            _set(device, "logs", result)

    def delete_device(self, name: str) -> None:
        del self.doc["devices"][self._find(name)]

    # --- Cloudflare ---

    def cloudflare(self) -> Dict[str, Any]:
        """The domains and whether a token is saved: never the token itself."""
        entry = self.doc.get("cloudflare")
        if not isinstance(entry, dict):
            return {"enabled": False, "domains": [], "email": "", "token": False}
        domains = [str(d.get("name") if isinstance(d, dict) else d) for d in entry.get("domains") or []]
        return {"enabled": True, "domains": domains, "email": self._value(entry.get("email")), "token": bool(entry.get("token"))}

    def set_cloudflare(self, data: Dict[str, Any]) -> None:
        """Domains (a list, or text with one per line), a token (blank keeps the saved one), and an email only for a Global API Key."""
        entry = self.doc.get("cloudflare")
        if data.get("enabled") is False:
            self.doc.pop("cloudflare", None)
            if isinstance(entry, dict):
                self._forget_unused([str(entry.get("token")), str(entry.get("email"))])
            return
        raw = data.get("domains") or []
        names = re.split(r"[\s,]+", raw) if isinstance(raw, str) else [str(d) for d in raw]
        domains: List[str] = []
        for name in names:
            name = re.sub(r"^[a-z]+://", "", _text(name, "a domain").lower()).split("/")[0].rstrip(".")
            if name and name not in domains:
                domains.append(name)
        if not domains:
            raise ConfigError("list the domains to read, such as example.com")
        token = str(data.get("token") or "").strip()
        if token and not re.match(r"^[A-Za-z0-9_.-]{20,200}$", token):
            raise ConfigError("that doesn't look like a Cloudflare API token or key: paste it again, with nothing around it")
        if not isinstance(entry, dict):
            if not token:
                raise ConfigError("paste the API token")
            entry = {}
            if hasattr(self.doc, "insert"):  # just after the websites, which it's about
                keys = list(self.doc)
                self.doc.insert(keys.index("websites") + 1 if "websites" in keys else len(keys), "cloudflare", entry)
            else:
                self.doc["cloudflare"] = entry
        before = [str(entry.get("token")), str(entry.get("email"))]
        if token:
            self._store("cloudflare", entry, "token", token)
        email = _text(data.get("email"), "the email")
        if email:
            if email != self._value(entry.get("email")):
                self._store("cloudflare", entry, "email", email)
        else:
            entry.pop("email", None)
        zones = {str(d.get("name")): d for d in entry.get("domains") or [] if isinstance(d, dict)}  # keep any zone IDs given
        entry["domains"] = [zones.get(name, name) for name in domains]
        self._forget_unused(before)

    # --- websites ---

    def websites(self) -> List[Dict[str, Any]]:
        return [{"name": str(w.get("name")), "url": str(w.get("url")), "expect": w.get("expect"), "poll_interval": w.get("poll_interval")}
                for w in self.doc.get("websites") or []]

    def _find_website(self, name: str) -> int:
        for i, website in enumerate(self.doc.get("websites") or []):
            if str(website.get("name")) == name:
                return i
        raise ConfigError(f"there is no website called '{name}'")

    def set_website(self, data: Dict[str, Any], create: bool) -> str:
        name, url = _text(data.get("name"), "the name"), _text(data.get("url"), "the address")
        if not name or not url:
            raise ConfigError("a website needs a name and an address")
        if "://" not in url:
            url = f"https://{url}"
        if create:
            website: Any = {"name": name}
            self._section("websites", []).append(website)
        else:
            website = self.doc["websites"][self._find_website(str(data.get("original") or name))]
            _set(website, "name", name)
        website["url"] = url
        expect = data.get("expect")
        _set(website, "expect", int(expect) if expect not in (None, "") else None)
        _set(website, "poll_interval", data.get("poll_interval"))
        return name

    def delete_website(self, name: str) -> None:
        del self.doc["websites"][self._find_website(name)]


def _set(node: Any, key: str, value: Any) -> None:
    """Set a key, or remove it if the value is blank."""
    if value is None or value == "" or value == []:
        node.pop(key, None)
    elif node.get(key) != value:
        node[key] = value
