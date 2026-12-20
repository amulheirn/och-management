"""Photos for the home page's slideshow, from a folder: a NAS share mounted on this machine, for instance.

Every screen shows the same photo at the same time. Time is cut into slots (an hour each, unless set otherwise),
and the photos are shuffled once per pass, so each one is shown before any comes round again.
"""
import datetime as dt
import hashlib
import html
import logging
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}
SKIP = (".", "@", "#")  # hidden files, Synology's thumbnails (@eaDir) and its recycle bin (#recycle)
LIMIT = 100_000         # photos, at most
LARGEST = 60_000_000    # bytes: anything bigger is not a photo worth sending to a screen
SEED = 289


def taken(path: Path) -> Optional[str]:
    """The day a JPEG says it was taken (its Exif DateTimeOriginal), as YYYY-MM-DD."""
    return exif(path)[0]


def exif(path: Path) -> Tuple[Optional[str], Optional[Tuple[float, float]]]:
    """The day a JPEG says it was taken (YYYY-MM-DD) and where (latitude, longitude), as far as it says."""
    return metadata(path)[:2]


def metadata(path: Path) -> Tuple[Optional[str], Optional[Tuple[float, float]], Optional[str]]:
    """The day a JPEG was taken, where (latitude, longitude), and the place's name if an app has written one in
    (XMP or IPTC: Lightroom, Apple Photos and the like), each as far as the file says."""
    day, gps, xmp, iptc = None, None, None, None
    try:
        with open(path, "rb") as f:
            data = f.read(512 * 1024)
        if data[:2] != b"\xff\xd8":
            return None, None, None
        i = 2
        while i + 4 <= len(data) and data[i] == 0xFF:
            marker, length = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
            body = data[i + 4:i + 2 + length]
            if marker == 0xE1 and body.startswith(b"Exif\0\0"):
                day, gps = _exif(body[6:])
            elif marker == 0xE1 and body.startswith(XMP):
                xmp = _xmp_place(body[len(XMP):].decode("utf-8", "replace"))
            elif marker == 0xED and body.startswith(b"Photoshop 3.0\0"):
                iptc = _iptc_place(body)
            elif marker == 0xDA:  # the picture itself: nothing more to read before it
                break
            i += 2 + length
    except (OSError, ValueError, IndexError):
        pass
    return day, gps, xmp or iptc


XMP = b"http://ns.adobe.com/xap/1.0/\0"


def _place(where: Optional[str], city: Optional[str], state: Optional[str], country: Optional[str]) -> Optional[str]:
    """The most particular two of them: "Tate Modern, London", "London, England", or just "France"."""
    parts = [p.strip() for p in (where, city, state, country) if p and p.strip()]
    parts = list(dict.fromkeys(parts))[:2]
    return ", ".join(parts) or None


def _xmp_place(xml: str) -> Optional[str]:
    def field(name: str) -> Optional[str]:  # written either as an attribute or as an element
        found = (re.search(rf'{name}="([^"]*)"', xml) or re.search(rf"<{name}>([^<]*)</{name}>", xml))
        return html.unescape(found.group(1)) if found else None
    return _place(field("Iptc4xmpCore:Location"), field("photoshop:City"), field("photoshop:State"),
                  field("photoshop:Country"))


def _iptc_place(block: bytes) -> Optional[str]:
    found: Dict[int, str] = {}
    i = block.find(b"\x1c\x02")
    while 0 <= i and i + 5 <= len(block) and block[i] == 0x1C:
        tag, size = block[i + 2], int.from_bytes(block[i + 3:i + 5], "big")
        if block[i + 1] == 2 and tag in (90, 92, 95, 101) and tag not in found:
            found[tag] = block[i + 5:i + 5 + size].decode("utf-8", "replace")
        i += 5 + size
    return _place(found.get(92), found.get(90), found.get(95), found.get(101))


def _exif(tiff: bytes) -> Tuple[Optional[str], Optional[Tuple[float, float]]]:
    order = {b"II": "little", b"MM": "big"}.get(tiff[:2])
    if not order:
        return None, None
    u16 = lambda at: int.from_bytes(tiff[at:at + 2], order)
    u32 = lambda at: int.from_bytes(tiff[at:at + 4], order)

    def entries(at: int):
        if not 0 < at < len(tiff) - 2:
            return
        for n in range(min(u16(at), 500)):
            entry = at + 2 + 12 * n
            if entry + 12 > len(tiff):
                return
            yield u16(entry), u16(entry + 2), u32(entry + 4), entry + 8

    def text(kind: int, count: int, value: int) -> Optional[str]:
        if kind != 2 or count < 19:
            return None
        start = u32(value)
        return tiff[start:start + 19].decode("ascii", "replace")

    def degrees(kind: int, count: int, value: int) -> Optional[float]:  # three RATIONALs: degrees, minutes, seconds
        if kind != 5 or count != 3:
            return None
        at = u32(value)
        parts = [u32(at + 8 * n) / u32(at + 8 * n + 4) if u32(at + 8 * n + 4) else 0.0 for n in range(3)]
        return parts[0] + parts[1] / 60 + parts[2] / 3600

    found, gps = None, None
    for tag, kind, count, value in entries(u32(4)):
        if tag == 0x8825:  # the GPS directory
            seen: Dict[int, Any] = {}
            for tag2, kind2, count2, value2 in entries(u32(value)):
                if tag2 in (1, 3) and kind2 == 2:  # N/S, E/W: short enough to sit in the entry itself
                    seen[tag2] = tiff[value2:value2 + 1]
                elif tag2 in (2, 4):
                    seen[tag2] = degrees(kind2, count2, value2)
            if seen.get(2) is not None and seen.get(4) is not None:
                lat = -seen[2] if seen.get(1) == b"S" else seen[2]
                lon = -seen[4] if seen.get(3) == b"W" else seen[4]
                if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat, lon) != (0.0, 0.0):
                    gps = (lat, lon)
            continue

        if tag == 0x8769:  # the Exif directory, with the time the shutter went
            for tag2, kind2, count2, value2 in entries(u32(value)):
                if tag2 in (0x9003, 0x9004):
                    found = text(kind2, count2, value2) or found
                    if tag2 == 0x9003 and found:
                        break
        elif tag == 0x0132 and not found:  # when the file was last changed: second best
            found = text(kind, count, value)
    try:
        day = dt.datetime.strptime(found or "", "%Y:%m:%d %H:%M:%S").date().isoformat()
    except ValueError:
        day = None
    return day, gps


class Photos:
    """The photos found in the folder, looked through again from time to time."""

    def __init__(self, places: Optional[Callable[[float, float], Optional[str]]] = None) -> None:
        self.places = places  # (latitude, longitude) -> a place's name, if one is near
        self.folder: Optional[Path] = None
        self.found: List[Tuple[str, str]] = []  # (id, path within the folder), in path order
        self.paths: Dict[str, str] = {}
        self.error: Optional[str] = None
        self.scanned: Optional[float] = None
        self.days: Dict[str, Tuple[Optional[str], Optional[Tuple[float, float]], Optional[str]]] = {}
        self.order: Tuple[int, int, List[int]] = (-1, 0, [])
        self.lock = threading.Lock()

    def scan(self, folder: Optional[Path]) -> None:
        """Look through the folder (slow over a network share: run it on a worker thread)."""
        found: List[Tuple[str, str]] = []
        error = None
        if folder is not None:
            try:
                os.listdir(folder)  # so an unmounted share or a refused folder says so
            except OSError as exc:
                error = f"can't open {folder}: {exc.strerror or exc}. If it's on the NAS, is the share mounted?"
            else:
                found = self._walk(folder)
                if not found:
                    error = f"there are no photos (JPEG, PNG, GIF or WebP) in {folder}"
        with self.lock:
            if folder != self.folder:
                self.days = {}
            self.folder, self.found, self.error, self.scanned = folder, found, error, time.time()
            self.paths = dict(found)
        if error:
            log.warning("slideshow: %s", error)
        elif folder is not None:
            log.info("slideshow: %d photos in %s", len(found), folder)

    @staticmethod
    def _walk(folder: Path) -> List[Tuple[str, str]]:
        found = []
        for root, dirs, files in os.walk(folder):  # doesn't follow links to other folders
            dirs[:] = sorted(d for d in dirs if not d.startswith(SKIP))
            for name in sorted(files):
                if name.startswith(SKIP) or Path(name).suffix.lower() not in TYPES:
                    continue
                path = Path(root, name)
                try:
                    if path.is_symlink() and not path.resolve().is_relative_to(folder.resolve()):
                        continue  # a link to a file elsewhere: never served
                    stat = path.stat()
                except OSError:
                    continue
                if not 0 < stat.st_size <= LARGEST:
                    continue
                relative = path.relative_to(folder).as_posix()
                # The id changes if the file does, so a browser never shows an old copy from its cache.
                key = hashlib.sha256(f"{relative}\0{stat.st_mtime_ns}\0{stat.st_size}".encode()).hexdigest()[:20]
                found.append((key, relative))
                if len(found) >= LIMIT:
                    log.warning("slideshow: stopped looking after %d photos", LIMIT)
                    return found
        return found

    def _pick(self, slot: int, count: int) -> int:
        cycle, place = divmod(slot, count)
        if self.order[:2] != (cycle, count):
            order = list(range(count))
            random.Random(SEED * 1_000_003 + cycle).shuffle(order)
            self.order = (cycle, count, order)
        return self.order[2][place]

    def current(self, every: int, now: Optional[float] = None, offset: int = 0) -> Dict[str, Any]:
        """The photo for now (or offset slots either side of it), and when the next one is due."""
        now = time.time() if now is None else now
        slot = int(now // every)
        result: Dict[str, Any] = {"configured": self.folder is not None, "every": every, "now": now,
                                  "next": (slot + 1) * every, "count": len(self.found), "error": self.error}
        with self.lock:
            if not self.found:
                return result
            key, relative = self.found[self._pick(slot + offset, len(self.found))]
            if key not in self.days:
                self.days[key] = metadata(self.folder / relative) if relative.lower().endswith((".jpg", ".jpeg")) else (None, None, None)
            day, gps, written = self.days[key]
        parent = Path(relative).parent
        place = written or (self.places(*gps) if gps and self.places else None)
        result["photo"] = {"id": key, "album": parent.name if str(parent) != "." else "", "taken": day, "place": place}
        return result

    def file(self, key: str) -> Optional[Tuple[Path, str]]:
        """A photo's file and type, for a photo the scan found: nothing else is ever served."""
        with self.lock:
            relative, folder = self.paths.get(key), self.folder
        if not relative or folder is None:
            return None
        path = folder / relative
        try:
            inside = path.resolve().is_relative_to(folder.resolve())  # not a link out of the folder
        except OSError:
            return None
        if not inside or not path.is_file():
            return None
        return path, TYPES[path.suffix.lower()]
