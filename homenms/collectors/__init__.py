"""Polling methods. To add one, subclass Collector and register it here."""
from .base import Alert, CheckResult, Collector, Metric
from .bonjour import AirportCollector
from .cloud import CloudCollector
from .fritzbox import FritzboxCollector
from .http import HttpCollector
from .ipp import IppCollector
from .wifi import WifiCollector
from .netgear import NetgearCollector
from .ping import PingCollector
from .sigenergy import SigenergyCollector
from .snmp import SnmpCollector
from .system import SystemCollector
from .webos import WebOSCollector

COLLECTORS = {"airport": AirportCollector, "cloud": CloudCollector, "fritzbox": FritzboxCollector, "ipp": IppCollector, "http": HttpCollector, "wifi": WifiCollector, "netgear": NetgearCollector, "ping": PingCollector, "sigenergy": SigenergyCollector,
              "snmp": SnmpCollector, "system": SystemCollector, "webos": WebOSCollector}

__all__ = ["Alert", "CheckResult", "Collector", "Metric", "COLLECTORS"]
