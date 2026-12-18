"""LG webOS TVs, over the TV's own local API (a WebSocket on port 3001, or 3000 on older sets).

The TV has to be paired once: it shows a prompt, someone accepts it with the remote, and the TV
hands back a key. Pairing asks only for permissions to read (power, apps, inputs, channel,
software), so the key can't change anything on the TV. A TV that's switched off doesn't answer.
"""
import asyncio
import base64
import json
import os
import ssl
import struct
from typing import Any, Dict, List, Optional, Tuple

from .base import CheckResult, Collector

TIMEOUT = 5
PORTS = ((3001, True), (3000, False))  # newer firmware only allows the encrypted one
# Read-only. The signed part below is LG's own manifest for its remote app; every webOS client
# sends it (from LG's Connect SDK, as used by aiowebostv, Apache 2.0). The TV grants what
# "permissions" asks for, within what the signed part allows.
PERMISSIONS = ["READ_POWER_STATE", "READ_RUNNING_APPS", "READ_APP_STATUS", "READ_INSTALLED_APPS",
               "READ_INPUT_DEVICE_LIST", "READ_CURRENT_CHANNEL", "READ_NETWORK_STATE", "READ_UPDATE_INFO"]
SIGNATURE = (
    "eyJhbGdvcml0aG0iOiJSU0EtU0hBMjU2Iiwia2V5SWQiOiJ0ZXN0LXNpZ25pbm"
    "ctY2VydCIsInNpZ25hdHVyZVZlcnNpb24iOjF9.hrVRgjCwXVvE2OOSpDZ58hR"
    "+59aFNwYDyjQgKk3auukd7pcegmE2CzPCa0bJ0ZsRAcKkCTJrWo5iDzNhMBWRy"
    "aMOv5zWSrthlf7G128qvIlpMT0YNY+n/FaOHE73uLrS/g7swl3/qH/BGFG2Hu4"
    "RlL48eb3lLKqTt2xKHdCs6Cd4RMfJPYnzgvI4BNrFUKsjkcu+WD4OO2A27Pq1n"
    "50cMchmcaXadJhGrOqH5YmHdOCj5NSHzJYrsW0HPlpuAx/ECMeIZYDh6RMqaFM"
    "2DXzdKX9NmmyqzJ3o/0lkk/N97gfVRLW5hA29yeAwaCViZNCP8iC9aO0q9fQoj"
    "oa7NQnAtw=="
)
SIGNED = {
    "appId": "com.lge.test", "created": "20140509", "vendorId": "com.lge", "serial": "2f930e2d2cfe083771f68e4fe7bb07",
    "localizedAppNames": {"": "LG Remote App", "ko-KR": "리모컨 앱", "zxx-XX": "ЛГ Rэмotэ AПП"},
    "localizedVendorNames": {"": "LG Electronics"},
    "permissions": ["TEST_SECURE", "CONTROL_INPUT_TEXT", "CONTROL_MOUSE_AND_KEYBOARD", "READ_INSTALLED_APPS", "READ_LGE_SDX",
                    "READ_NOTIFICATIONS", "SEARCH", "WRITE_SETTINGS", "WRITE_NOTIFICATION_ALERT", "CONTROL_POWER",
                    "READ_CURRENT_CHANNEL", "READ_RUNNING_APPS", "READ_UPDATE_INFO", "UPDATE_FROM_REMOTE_APP",
                    "READ_LGE_TV_INPUT_EVENTS", "READ_TV_CURRENT_TIME"],
}


def registration(key: Optional[str]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "forcePairing": False, "pairingType": "PROMPT",
        "manifest": {"manifestVersion": 1, "appVersion": "1.1", "signed": SIGNED, "permissions": PERMISSIONS,
                     "signatures": [{"signatureVersion": 1, "signature": SIGNATURE}]}}
    if key:
        payload["client-key"] = key
    return {"type": "register", "id": "register", "payload": payload}


class TVError(Exception):
    pass


class WebSocket:
    """Just enough of a WebSocket client for the TV: text messages, pings, close."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader, self.writer = reader, writer

    @classmethod
    async def connect(cls, host: str) -> "WebSocket":
        error: Optional[Exception] = None
        for port, secure in PORTS:
            context = None
            if secure:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE  # the TV's certificate is its own, self-signed
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=context), TIMEOUT)
            except (OSError, asyncio.TimeoutError) as exc:
                error = exc
                continue
            nonce = base64.b64encode(os.urandom(16)).decode()
            writer.write((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), TIMEOUT)
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                writer.close()
                error = TVError(f"port {port} refused the connection")
                continue
            return cls(reader, writer)
        raise error or TVError("no reply")

    async def send(self, message: Dict[str, Any]) -> None:
        await self._frame(1, json.dumps(message).encode())

    async def _frame(self, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        size = len(data)
        head = struct.pack(">B", 0x80 | opcode)
        head += struct.pack(">B", 0x80 | size) if size < 126 else struct.pack(">BH", 0x80 | 126, size) if size < 65536 \
            else struct.pack(">BQ", 0x80 | 127, size)
        self.writer.write(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        await self.writer.drain()

    async def receive(self) -> Dict[str, Any]:
        message = b""
        while True:
            first, second = await self.reader.readexactly(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", await self.reader.readexactly(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", await self.reader.readexactly(8))[0]
            if size > 4 << 20:
                raise TVError("message too large")
            mask = await self.reader.readexactly(4) if second & 0x80 else b""
            data = await self.reader.readexactly(size)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            opcode = first & 0x0F
            if opcode == 8:
                raise TVError("the TV closed the connection")
            if opcode == 9:
                await self._frame(10, data)
                continue
            if opcode in (0, 1):
                message += data
                if first & 0x80:
                    return json.loads(message)

    def close(self) -> None:
        self.writer.close()


class TV:
    def __init__(self, socket: WebSocket):
        self.socket = socket
        self.count = 0

    @classmethod
    async def open(cls, host: str, key: str) -> "TV":
        tv = cls(await WebSocket.connect(host))
        try:
            await tv.socket.send(registration(key))
            while True:
                reply = await asyncio.wait_for(tv.socket.receive(), TIMEOUT)
                if reply.get("type") == "registered":
                    return tv
                if reply.get("type") == "error":
                    raise TVError(f"the TV refused the key ({reply.get('error')}); pair it again")
                if (reply.get("payload") or {}).get("pairingType") == "PROMPT":
                    raise TVError("the TV doesn't know this key and is asking on screen; pair it again")
        except BaseException:
            tv.close()
            raise

    async def ask(self, uri: str, payload: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """The reply, or None if the TV doesn't offer this or won't say."""
        self.count += 1
        ident = f"q{self.count}"
        await self.socket.send({"type": "request", "id": ident, "uri": f"ssap://{uri}", "payload": payload or {}})
        while True:
            reply = await asyncio.wait_for(self.socket.receive(), TIMEOUT)
            if reply.get("id") == ident:
                body = reply.get("payload") or {}
                return body if reply.get("type") == "response" and body.get("returnValue", True) else None

    def close(self) -> None:
        self.socket.close()


async def pair(host: str, wait: float = 60) -> str:
    """Asks the TV to show its pairing prompt and returns the key once it's accepted."""
    socket = await WebSocket.connect(host)
    try:
        await socket.send(registration(None))
        while True:
            reply = await asyncio.wait_for(socket.receive(), wait)
            if reply.get("type") == "registered":
                return str(reply["payload"]["client-key"])
            if reply.get("type") == "error":
                raise TVError(f"pairing refused: {reply.get('error')}")
    finally:
        socket.close()


ASLEEP = ("Active Standby", "Suspend", "Power Off")
STATE_NAMES = {"Active Standby": "Standby", "Screen Off": "Screen off (sound only)", "Screen Saver": "Screen saver", "Power Off": "Off"}
# Apps that aren't in the launcher list under a readable name.
BUILT_IN = {"com.webos.app.home": "Home screen", "com.webos.app.livetv": "Live TV", "com.webos.app.screensaver": "Screen saver"}


def describe(power: Optional[Dict], app: Optional[Dict], apps: Dict[str, str], inputs: Dict[str, str],
             channel: Optional[Dict], system: Optional[Dict], software: Optional[Dict]) -> Tuple[bool, Dict[str, str]]:
    """(screen on, facts) from the TV's replies."""
    state = (power or {}).get("state", "Active")
    # "Screen Saver" and "Screen Off" (sound only) are still on; standby and suspend aren't.
    on = state not in ASLEEP and not str((power or {}).get("processing", "")).startswith(("Request Suspend", "Request Power Off"))
    facts: List[Tuple[str, Optional[str]]] = [("Power", "On" if state == "Active" and on else STATE_NAMES.get(state, state))]
    if on and app:
        app_id = app.get("appId", "")
        showing = inputs.get(app_id) or BUILT_IN.get(app_id) or apps.get(app_id) or app_id or None
        if app_id == "com.webos.app.livetv" and channel:
            number, name = channel.get("channelNumber"), channel.get("channelName")
            showing = f"Live TV · {' '.join(x for x in (number, name) if x)}" if number or name else "Live TV"
        facts.append(("Showing", showing))
    facts.append(("Model", (system or {}).get("modelName") or (software or {}).get("model_name")))
    software = software or {}
    facts.append(("Software", software.get("product_name", "").replace("webOSTV", "webOS").strip() or None))
    facts.append(("Firmware", software.get("major_ver") and f"{software['major_ver']}.{software.get('minor_ver', '')}".rstrip(".")))
    return on, {k: str(v) for k, v in facts if v}


class WebOSCollector(Collector):
    async def poll(self) -> CheckResult:
        key = str(self.options.get("key") or "")
        if not key:
            return CheckResult(ok=False, error=f"not paired: run  python -m homenms pair-tv {self.device.host}")
        for attempt in range(2):  # a TV that's on is sometimes slow to answer; don't call it off for that
            try:
                tv = await asyncio.wait_for(TV.open(self.device.host, key), TIMEOUT * 2)
                break
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                if attempt:
                    return CheckResult(ok=False, error="no reply from the TV (switched off?)")
                await asyncio.sleep(2)
            except TVError as exc:
                return CheckResult(ok=False, error=str(exc))
        try:
            power = await tv.ask("com.webos.service.tvpower/power/getPowerState")
            app = await tv.ask("com.webos.applicationManager/getForegroundAppInfo")
            if not self.__dict__.get("names"):
                listed = await tv.ask("com.webos.applicationManager/listLaunchPoints") or {}
                inputs = await tv.ask("tv/getExternalInputList") or {}
                self.names = {p.get("id"): p.get("title") for p in listed.get("launchPoints", []) if p.get("id")}
                self.inputs = {d.get("appId"): d.get("label") for d in inputs.get("devices", []) if d.get("appId")}
                self.system = await tv.ask("system/getSystemInfo")
                self.software = await tv.ask("com.webos.service.update/getCurrentSWInformation")
            channel = await tv.ask("tv/getCurrentChannel") if (app or {}).get("appId") == "com.webos.app.livetv" else None
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, TVError) as exc:
            return CheckResult(ok=False, error=f"the TV stopped answering: {exc}")
        finally:
            tv.close()
        on, facts = describe(power, app, self.names, self.inputs, channel, self.system, self.software)
        return CheckResult(ok=True, facts=facts, vendor="lg", asleep=not on)
