"""Clocks: monotonic for timeouts, UTC wall time for timestamps and schedules.

Everything that waits or schedules takes a Clock so tests can use FakeClock.
"""

from __future__ import annotations

import datetime as _dt
import threading
import time


UTC = _dt.timezone.utc


class Clock:
    """Real clock."""

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        """Seconds since the epoch (UTC)."""
        return time.time()

    def utcnow(self) -> _dt.datetime:
        return _dt.datetime.fromtimestamp(self.time(), tz=UTC)


class FakeClock(Clock):
    """Manually advanced clock for tests. Monotonic and wall time move together."""

    def __init__(self, start: _dt.datetime | float | None = None) -> None:
        if start is None:
            start = _dt.datetime(2026, 1, 1, tzinfo=UTC)
        if isinstance(start, _dt.datetime):
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            start = start.timestamp()
        self._wall = float(start)
        self._mono = 1000.0
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self._mono

    def time(self) -> float:
        with self._lock:
            return self._wall

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._mono += seconds
            self._wall += seconds

    def set_wall(self, when: _dt.datetime) -> None:
        with self._lock:
            self._wall = when.timestamp()


def iso(ts: float | _dt.datetime | None) -> str | None:
    """UTC ISO-8601 with a trailing Z, second precision."""
    if ts is None:
        return None
    if isinstance(ts, _dt.datetime):
        ts = ts.timestamp()
    return _dt.datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> float:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    d = _dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.timestamp()


def minute_of_day(ts: float) -> float:
    """Minutes since 00:00 UTC (fractional)."""
    d = _dt.datetime.fromtimestamp(ts, tz=UTC)
    return d.hour * 60 + d.minute + d.second / 60.0 + d.microsecond / 60e6


def day_start(ts: float) -> float:
    d = _dt.datetime.fromtimestamp(ts, tz=UTC)
    return _dt.datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()
