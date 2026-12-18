"""When each local device last had a connection open to a given port, from the firewall's traffic log.

FortiGates log a long-lived session every few minutes while it's open (interim traffic logs) as well
as when it closes, so a device that holds a connection to its cloud (an alarm hub, say) shows up
regularly while it's connected, and stops showing up when it isn't.
"""
import re
import time
from typing import Dict, Optional, Tuple

SOURCE = re.compile(r'\bsrcip="?([0-9a-fA-F.:]+)')
PORT = re.compile(r'\bdstport="?(\d+)')
MOST = 20000  # (address, port) pairs remembered


class Sessions:
    def __init__(self) -> None:
        self.last: Dict[Tuple[str, int], float] = {}
        self.since = time.time()  # how far back what's here goes

    def record(self, message: str, ts: Optional[float] = None) -> None:
        if "srcip=" not in message or "dstport=" not in message:
            return
        source, port = SOURCE.search(message), PORT.search(message)
        if not source or not port:
            return
        key, when = (source.group(1), int(port.group(1))), time.time() if ts is None else ts
        if when > self.last.get(key, 0):
            self.last[key] = when
        if len(self.last) > MOST:  # forget the stalest half
            for old in sorted(self.last, key=self.last.get)[:MOST // 2]:
                del self.last[old]

    def seen(self, address: str, port: int) -> Optional[float]:
        return self.last.get((address, port))


SESSIONS = Sessions()
