"""Log collection: a syslog receiver for devices that push, and SSH tails for servers."""
import asyncio
import hashlib
import logging
import re
import shlex
import socket
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import Config, LogSource
from .hosts import Hosts
from .sessions import SESSIONS
from .talkers import Talkers

log = logging.getLogger(__name__)

MAX_LINE = 8192
MAX_BUFFER = 5000      # lines held between flushes (1s); beyond this, lines are dropped
BACKLOG = 100          # lines fetched the first time a server is tailed
RECENT = 5000          # lines remembered for spotting duplicates
RETRY_MIN, RETRY_MAX = 5, 60

PRI = re.compile(r"^<(\d{1,3})>")
RFC5424 = re.compile(r"^1 \S+ \S+ (\S+) (\S+) \S+ (?:-|(?:\[(?:\\.|\"(?:\\.|[^\"\\])*\"|[^\]\"\\])*\])+) ?(.*)$", re.S)
RFC3164_TIME = re.compile(r"^[A-Z][a-z]{2} [ \d]\d (?:\d{4} )?\d\d:\d\d:\d\d(?:\.\d+)?:? ")
FORTI_TYPE = re.compile(r' type="?(\w+)')
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def clean(line: str) -> str:
    return CONTROL.sub(" ", ANSI.sub("", line)).rstrip()[:MAX_LINE]


def parse_syslog(data: bytes) -> Tuple[Optional[int], str]:
    """(severity 0-7 or None, message) with the redundant header removed."""
    line = data[:MAX_LINE].decode("utf-8", "replace").strip("\x00\r\n ")
    severity = None
    pri = PRI.match(line)
    if pri:
        severity = int(pri.group(1)) & 7
        line = line[pri.end():]
    modern = RFC5424.match(line)
    if modern:
        app, pid, message = modern.groups()
        message = message.lstrip("\ufeff")
        if app != "-":
            message = f"{app}{'' if pid == '-' else f'[{pid}]'}: {message}"
        return severity, clean(message)
    return severity, clean(RFC3164_TIME.sub("", line))


def parse_levels(text: Optional[str]) -> Optional[List[int]]:
    """"0,1,4" -> [0, 1, 4]; "none" -> [] (no level shown); missing -> None (all shown)."""
    if text is None or text == "":
        return None
    if text == "none":
        return []
    try:
        levels = sorted({int(part) for part in text.split(",")})
    except ValueError:
        raise ValueError("levels must be numbers 0-7 separated by commas") from None
    if any(not 0 <= level <= 7 for level in levels):
        raise ValueError("levels must be numbers 0-7 separated by commas")
    return levels


def ssh_command(source: LogSource, backlog: int) -> List[str]:
    """Uses the system ssh, so ~/.ssh/config, keys, agent and known_hosts all apply."""
    options = source.options
    if options.get("file"):
        remote = f"tail -n {backlog} -F {shlex.quote(str(options['file']))}"
    elif options.get("journal"):
        remote = f"journalctl -f -n {backlog} -o short --no-pager"
        if options["journal"] is not True:
            remote += f" -u {shlex.quote(str(options['journal']))}"
    else:
        remote = str(options["command"])
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3"]
    if options.get("port"):
        command += ["-p", str(options["port"])]
    if options.get("identity_file"):
        command += ["-i", str(Path(options["identity_file"]).expanduser())]
    if options.get("user"):
        command += ["-l", str(options["user"])]
    return command + ["--", str(options.get("host", source.host)), remote]


class LogStore:
    def __init__(self, path: Path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                          " source TEXT, ts REAL, severity INTEGER, message TEXT)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS logs_source ON logs (source, id)")

    def write(self, rows: List[tuple]) -> None:
        with self.conn:
            self.conn.executemany("INSERT INTO logs (source, ts, severity, message) VALUES (?, ?, ?, ?)", rows)

    def has(self, source: str) -> bool:
        return self.conn.execute("SELECT 1 FROM logs WHERE source = ? LIMIT 1", (source,)).fetchone() is not None

    def query(self, source: str, search: str = "", severity: Optional[int] = None,
              before: Optional[int] = None, after: Optional[int] = None, limit: int = 200,
              levels: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        """Matching lines, oldest first. Every word in search must appear. levels, if given, are the
        severities to show; lines without one are always shown, since they can't be sorted.

        Opens its own connection because it runs on worker threads: a long search
        must not hold up polling or log writes.
        """
        where, args = ["source = ?"], [source]
        for word in search.split():
            where.append("message LIKE ? ESCAPE '\\'")
            args.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
        for clause, value in (("severity <= ?", severity), ("id < ?", before), ("id > ?", after)):
            if value is not None:
                where.append(clause)
                args.append(value)
        if levels is not None:
            where.append(f"(severity IN ({', '.join('?' * len(levels))}) OR severity IS NULL)" if levels else "severity IS NULL")
            args.extend(levels)
        # Following (after) reads forwards so a burst is paged through rather than skipped.
        order = "ASC" if after is not None else "DESC"
        conn = sqlite3.connect(self.path)
        try:
            rows = conn.execute(f"SELECT id, ts, severity, message FROM logs WHERE {' AND '.join(where)}"
                                f" ORDER BY id {order} LIMIT ?", (*args, limit)).fetchall()
        finally:
            conn.close()
        if after is None:
            rows.reverse()
        return [dict(zip(("id", "ts", "severity", "message"), row)) for row in rows]

    def recent(self, source: str, since: float) -> List[Tuple[float, str]]:
        """(ts, message) of a log's lines since then. Its own connection, as it runs on a worker thread."""
        conn = sqlite3.connect(self.path)
        try:
            rows = []
            for ts, message in conn.execute("SELECT ts, message FROM logs WHERE source = ? ORDER BY id DESC", (source,)):
                if ts < since:
                    break
                rows.append((ts, message))
            return rows
        finally:
            conn.close()

    def prune_before(self, before: float) -> None:
        """By age only, so logs of devices since removed go too."""
        with self.conn:
            self.conn.execute("DELETE FROM logs WHERE ts < ?", (before,))

    def prune(self, source: str, keep: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM logs WHERE source = ? AND id <= (SELECT id FROM logs WHERE source = ?"
                " ORDER BY id DESC LIMIT 1 OFFSET ?)", (source, source, keep))

    def close(self) -> None:
        self.conn.close()


class SyslogProtocol(asyncio.DatagramProtocol):
    def __init__(self, manager: "LogManager", port: int):
        self.manager = manager
        self.port = port

    def datagram_received(self, data, addr):
        self.manager.syslog(addr[0], self.port, data)


class LogManager:
    def __init__(self, config: Config, store: LogStore, talkers: Talkers, hosts: Optional[Hosts] = None):
        self.hosts = hosts
        self.config = config
        self.talkers = talkers
        self.store = store
        self.sources = {s.id: s for s in config.logs}
        self.state = {s.id: {"connected": s.type == "fritzbox", "error": None} for s in config.logs}  # the box's is read by its check
        self.by_address: Dict[Tuple[str, int], LogSource] = {}
        self.recent: "OrderedDict[bytes, None]" = OrderedDict()
        self.unknown = set()
        self.buffer: List[tuple] = []
        self.dropped = 0
        self.tasks: List[asyncio.Task] = []
        self.transports: List[asyncio.BaseTransport] = []

    def describe(self) -> List[Dict[str, Any]]:
        return [{"id": s.id, "device": s.device, "label": s.label, "type": s.type, "traffic": s.traffic, **self.state[s.id]}
                for s in self.sources.values()]

    def _recall_sessions(self, hours: float = 1) -> None:
        """Picks up recent connections from stored traffic lines, so a restart doesn't lose them."""
        now = time.time()
        for source in self.sources.values():
            if source.traffic:
                for ts, message in self.store.recent(source.id, now - hours * 3600):
                    SESSIONS.record(message, ts)
        if any(s.traffic for s in self.sources.values()):
            SESSIONS.since = min(SESSIONS.since, now - hours * 3600)

    async def start(self) -> None:
        try:
            await asyncio.get_running_loop().run_in_executor(None, self._recall_sessions)
        except Exception:
            log.exception("reading recent traffic failed")
        syslog = [s for s in self.sources.values() if s.type == "syslog"]
        if syslog:
            await self._listen(syslog)
        self.tasks = [asyncio.create_task(self._tail(s)) for s in self.sources.values() if s.type == "ssh"]
        self.tasks += [asyncio.create_task(self._flush_loop()), asyncio.create_task(self._prune_loop())]

    async def _listen(self, sources: List[LogSource]) -> None:
        loop = asyncio.get_running_loop()
        for source in sources:
            host = str(source.options.get("source_ip", source.host))
            try:
                found = await loop.getaddrinfo(host, None, family=socket.AF_INET)
                self.by_address[(found[0][4][0], source.port)] = source
            except OSError as exc:
                self.state[source.id]["error"] = f"cannot resolve {host}: {exc}"
        for port in sorted({s.port for s in sources}):
            try:
                transport, _ = await loop.create_datagram_endpoint(
                    lambda port=port: SyslogProtocol(self, port), local_addr=(self.config.syslog_host, port))
            except OSError as exc:
                log.error("cannot listen for syslog on UDP %s: %s", port, exc)
                for source in sources:
                    if source.port == port:
                        self.state[source.id]["error"] = f"cannot listen on UDP {port}: {exc}"
                continue
            self.transports.append(transport)
            log.info("listening for syslog on UDP %s:%s", self.config.syslog_host, port)
            for (_, source_port), source in self.by_address.items():
                if source_port == port:
                    self.state[source.id]["connected"] = True

    def _route(self, source: LogSource, message: str) -> Optional[LogSource]:
        """FortiGates can't fully separate events from traffic when sending syslog, so sort the
        lines by what they are. Returns None for a line that already arrived on the other port."""
        kind = FORTI_TYPE.search(message[:400]) if message.startswith("date=") else None
        if not kind:
            return source
        others = [s for s in self.by_address.values() if s.device == source.device and s is not source]
        if not others:
            return source
        digest = hashlib.sha256(message.encode()).digest()  # lines carry a nanosecond timestamp
        if digest in self.recent:
            return None
        self.recent[digest] = None
        if len(self.recent) > RECENT:
            self.recent.popitem(last=False)
        wants_traffic = kind.group(1) != "event"
        if source.traffic == wants_traffic:
            return source
        return next((s for s in others if s.traffic == wants_traffic), source)

    def syslog(self, ip: str, port: int, data: bytes) -> None:
        source = self.by_address.get((ip, port))
        if source:
            severity, message = parse_syslog(data)
            source = self._route(source, message)
            if source:
                if self.hosts:
                    self.hosts.learn_line(message)
                if source.traffic:
                    self.talkers.record(source.device, message)
                    SESSIONS.record(message)
                self.add(source.id, severity, message)
        elif ip not in self.unknown and len(self.unknown) < 100:
            self.unknown.add(ip)
            log.warning("ignoring syslog from %s to port %s: no device with that address has a log on that port", ip, port)

    def add(self, source: str, severity: Optional[int], message: str) -> None:
        if not message:
            return
        if len(self.buffer) >= MAX_BUFFER:
            self.dropped += 1
            return
        self.buffer.append((source, time.time(), severity, message))

    def flush(self) -> None:
        self.talkers.flush()
        if self.hosts:
            self.hosts.flush()
        if self.dropped:
            log.warning("log flood: dropped %d lines", self.dropped)
            self.dropped = 0
        if self.buffer:
            rows, self.buffer = self.buffer, []
            self.store.write(rows)

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                self.flush()
            except Exception:
                log.exception("writing logs failed")

    async def _prune_loop(self) -> None:
        while True:
            try:
                for store in filter(None, (self.talkers, self.hosts)):
                    store.prune(time.time() - self.config.retention_days * 86400)
                self.store.prune_before(time.time() - self.config.log_retention_days * 86400)
            except Exception:
                log.exception("pruning old logs failed")
            for source in self.sources:
                try:
                    self.store.prune(source, self.config.log_max_lines)
                except Exception:
                    log.exception("pruning logs failed")
            await asyncio.sleep(300)

    async def _tail(self, source: LogSource) -> None:
        state, delay = self.state[source.id], RETRY_MIN
        while True:
            started = time.monotonic()
            try:
                # Backlog only on first contact; on reconnects it would duplicate lines.
                state["error"] = await self._tail_once(source, 0 if self.store.has(source.id) else BACKLOG)
            except Exception as exc:
                log.exception("%s: log tail crashed", source.id)
                state["error"] = f"{type(exc).__name__}: {exc}"
            state["connected"] = False
            log.warning("%s: disconnected: %s", source.id, state["error"])
            delay = RETRY_MIN if time.monotonic() - started > 60 else min(delay * 2, RETRY_MAX)
            await asyncio.sleep(delay)

    async def _tail_once(self, source: LogSource, backlog: int) -> str:
        proc = await asyncio.create_subprocess_exec(
            *ssh_command(source, backlog), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=1 << 20)
        errors: List[str] = []

        async def read_errors():
            async for raw in proc.stderr:
                line = clean(raw.decode("utf-8", "replace"))
                if line:
                    errors[:] = [*errors[-4:], line]

        async def mark_connected():
            # ssh gives no "connected" signal; still running past its connect timeout means it is.
            await asyncio.sleep(12)
            self.state[source.id].update(connected=True, error=None)

        helpers = [asyncio.create_task(read_errors()), asyncio.create_task(mark_connected())]
        try:
            async for raw in proc.stdout:
                self.state[source.id].update(connected=True, error=None)
                self.add(source.id, None, clean(raw.decode("utf-8", "replace")))
            code = await proc.wait()
            await helpers[0]
            return errors[-1] if errors else f"ssh exited with status {code}"
        finally:
            for helper in helpers:
                helper.cancel()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def stop(self) -> None:
        for transport in self.transports:
            transport.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.sleep(0)  # lets the closed sockets release their ports
        self.flush()
