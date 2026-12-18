from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..config import Config, Device


@dataclass
class Metric:
    key: str                 # stable identifier, used in the database
    label: str
    value: float
    unit: str = ""           # "%", "ms", "bps", ...
    group: str = "general"   # general | supply | storage | interface | power | energy | health
    warn: bool = False
    ways: Optional[List[str]] = None  # what a positive and a negative value mean, e.g. ["importing", "exporting"]


@dataclass
class Alert:
    text: str


@dataclass
class CheckResult:
    ok: bool
    error: Optional[str] = None
    facts: Dict[str, str] = field(default_factory=dict)
    metrics: List[Metric] = field(default_factory=list)
    interfaces: List[Dict[str, Any]] = field(default_factory=list)
    traffic_interface: Optional[str] = None
    alerts: List[Alert] = field(default_factory=list)
    clients: Optional[List[Dict[str, Any]]] = None  # Wi-Fi clients; None if the device can't say
    vendor: Optional[str] = None  # one of config.VENDORS, when the device gives it away
    asleep: bool = False  # answering, but switched off or in standby (a TV, say): shown as off, not a fault


class Collector:
    """One instance exists per device per check, so instances may keep state."""

    def __init__(self, device: Device, options: Dict[str, Any], config: Config):
        self.device = device
        self.options = options

    async def poll(self) -> CheckResult:
        raise NotImplementedError

    def close(self) -> None:
        pass
