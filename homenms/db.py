"""SQLite time-series storage."""
import datetime as dt
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Tuple


class Store:
    def __init__(self, path: Path):
        # Only ever used from the event-loop thread; tests open it from another.
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS samples ("
            " device TEXT, metric TEXT, ts INTEGER, value REAL,"
            " PRIMARY KEY (device, metric, ts)) WITHOUT ROWID")

    def write(self, device: str, ts: int, values: Dict[str, float]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO samples VALUES (?, ?, ?, ?)",
                [(device, metric, ts, value) for metric, value in values.items()])

    def history(self, device: str, metrics: List[str], since: int, bucket: int,
                worst: bool = False) -> Dict[str, List[list]]:
        """Per-metric [[ts, value], ...], averaged (or minimum, if worst) per bucket."""
        func = "MIN" if worst else "AVG"
        return {
            metric: [list(row) for row in self.conn.execute(
                f"SELECT ts / ? * ? AS t, {func}(value) FROM samples"
                " WHERE device = ? AND metric = ? AND ts >= ? GROUP BY t ORDER BY t",
                (bucket, bucket, device, metric, since))]
            for metric in metrics
        }

    def availability(self, device: str, since: int) -> Tuple[int, int, Optional[int]]:
        """(checks, how many found it up, the first check's time) since then. Up includes warnings; off isn't counted."""
        checks, up, first = self.conn.execute(
            "SELECT COUNT(*), TOTAL(value IN (1, 2)), MIN(ts) FROM samples"
            " WHERE device = ? AND metric = 'status' AND ts >= ? AND value IN (0, 1, 2)", (device, since)).fetchone()
        return checks, int(up), first

    def daily_increase(self, device: str, metric: str, days: int, today: Optional[dt.date] = None) -> List[Tuple[str, Optional[float]]]:
        """How much a running total (pages printed) went up on each of the last days, by local day.

        None for a day with no readings. A total that went down (the counter was reset) counts from zero.
        """
        today = today or dt.date.today()
        first = today - dt.timedelta(days=days)  # the day before the first one shown, for its closing total
        since = int(dt.datetime.combine(first, dt.time()).timestamp())
        last: Dict[dt.date, Tuple[float, float]] = {}  # day -> (first value, last value)
        for ts, value in self.conn.execute("SELECT ts, value FROM samples WHERE device = ? AND metric = ? AND ts >= ? ORDER BY ts",
                                           (device, metric, since)):
            day = dt.datetime.fromtimestamp(ts).date()
            opening = last[day][0] if day in last else value
            last[day] = (opening, value)
        result: List[Tuple[str, Optional[float]]] = []
        for n in range(days - 1, -1, -1):
            day = today - dt.timedelta(days=n)
            if day not in last:
                result.append((day.isoformat(), None))
                continue
            before = next((last[d][1] for d in sorted(last, reverse=True) if d < day), None)
            start = last[day][0] if before is None else before
            change = last[day][1] - start
            result.append((day.isoformat(), last[day][1] if change < 0 else change))
        return result

    def prune(self, before: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM samples WHERE ts < ?", (before,))

    def close(self) -> None:
        self.conn.close()
