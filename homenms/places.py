"""Place names for photos, worked out on this machine: where a photo was taken never leaves the house.

GeoNames' list of towns and cities with at least 1,000 people (free, CC BY 4.0) is fetched once, boiled down to a
small file beside the database, and the nearest town to a photo's GPS position is its place.
"""
import csv
import gzip
import io
import logging
import math
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

TOWNS = "https://download.geonames.org/export/dump/cities1000.zip"
REGIONS = "https://download.geonames.org/export/dump/admin1CodesASCII.txt"
NEAR = 25.0          # km: further than this from any town, a photo has no place
RETRY = 6 * 3600     # seconds to wait after the list couldn't be fetched


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "homenms"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read(60_000_000)


def build(path: Path) -> None:
    """Fetch the list and keep what's needed: name, region, country, latitude, longitude."""
    regions = {}
    for line in _get(REGIONS).decode("utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            regions[parts[0]] = parts[1]
    rows = []
    with zipfile.ZipFile(io.BytesIO(_get(TOWNS))) as archive:
        with archive.open("cities1000.txt") as f:
            for parts in csv.reader(io.TextIOWrapper(f, "utf-8"), delimiter="\t", quoting=csv.QUOTE_NONE):
                if len(parts) < 11:
                    continue
                name, lat, lon, country, region = parts[1], parts[4], parts[5], parts[8], parts[10]
                rows.append("\t".join((name, regions.get(f"{country}.{region}", ""), country, lat, lon)))
    temporary = path.with_suffix(".part")
    with gzip.open(temporary, "wt", encoding="utf-8") as f:
        f.write("\n".join(rows))
    temporary.replace(path)
    log.info("places: kept %d towns in %s", len(rows), path)


class Places:
    """The nearest town to a position, from the list beside the database."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.grid: Dict[Tuple[int, int], List[Tuple[float, float, str]]] = {}
        self.loaded = False
        self.failed = 0.0
        self.lock = threading.Lock()
        self.names: Dict[Tuple[float, float], Optional[str]] = {}

    def prepare(self) -> None:
        """Fetch the list if there isn't one yet, then read it in (slow: run it on a worker thread)."""
        with self.lock:
            if self.loaded or time.time() - self.failed < RETRY:
                return
            try:
                if not self.path.exists():
                    build(self.path)
                grid: Dict[Tuple[int, int], List[Tuple[float, float, str]]] = {}
                with gzip.open(self.path, "rt", encoding="utf-8") as f:
                    for line in f:
                        name, region, country, lat, lon = line.rstrip("\n").split("\t")
                        la, lo = float(lat), float(lon)
                        label = ", ".join(dict.fromkeys(x for x in (name, region) if x)) or country
                        grid.setdefault((math.floor(la), math.floor(lo)), []).append((la, lo, label))
                self.grid, self.loaded = grid, True
            except Exception as exc:  # no network, or a file that isn't what it should be
                self.failed = time.time()
                log.warning("places: couldn't get the list of towns: %s", exc)

    def name(self, latitude: float, longitude: float) -> Optional[str]:
        if not self.loaded:
            return None
        key = (round(latitude, 3), round(longitude, 3))
        if key in self.names:
            return self.names[key]
        best, found = NEAR, None
        cell = (math.floor(latitude), math.floor(longitude))
        for dla in (-1, 0, 1):
            for dlo in (-1, 0, 1):
                for la, lo, label in self.grid.get((cell[0] + dla, (cell[1] + dlo + 180) % 360 - 180), ()):
                    km = distance(latitude, longitude, la, lo)
                    if km < best:
                        best, found = km, label
        if len(self.names) > 10_000:
            self.names.clear()
        self.names[key] = found
        return found


def distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Kilometres between two positions, along the ground."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(min(1.0, a)))
