"""Logging: one line per event, secret redaction, rate limiting of repeats.

* Every record is rendered on one line (tracebacks are folded with " | ").
* Registered secrets (the HA token, the web password) are replaced by "***"
  in the final text, which covers messages, arguments and exception text.
* WARNING and above are rate limited per (logger, message template): the first
  occurrence in a 10-minute window is logged, repeats are counted, and the next
  occurrence after the window says "(same error ×N in the last 10 min)".
"""

from __future__ import annotations

import logging
import sys
import threading
import time

_secrets: set[str] = set()
_secrets_lock = threading.Lock()

RATE_WINDOW_S = 600.0


def register_secret(value: str | None) -> None:
    """Redact this value from every log line from now on (min. 4 chars)."""
    if value and len(value) >= 4:
        with _secrets_lock:
            _secrets.add(value)


def secrets_snapshot() -> list[str]:
    with _secrets_lock:
        return sorted(_secrets, key=len, reverse=True)


def redact(text: str) -> str:
    for s in secrets_snapshot():
        if s in text:
            text = text.replace(s, "***")
    return text


class OneLineRedactingFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s %(levelname)s %(processName)s/%(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
        self.converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        text = redact(text)
        if "\n" in text:
            text = " | ".join(line.rstrip() for line in text.splitlines() if line.strip())
        return text


class RateLimitFilter(logging.Filter):
    """Suppress repeats of the same WARNING+ message template within a window."""

    def __init__(self, window_s: float = RATE_WINDOW_S, clock=time.monotonic) -> None:
        super().__init__()
        self.window_s = window_s
        self.clock = clock
        self._state: dict[tuple, list] = {}  # key -> [window_start, suppressed]
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING:
            return True
        key = (record.name, record.levelno, str(record.msg))
        now = self.clock()
        with self._lock:
            st = self._state.get(key)
            if st is None or now - st[0] >= self.window_s:
                suppressed = st[1] if st else 0
                self._state[key] = [now, 0]
                if suppressed:
                    record.msg = f"{record.msg} (same error ×{suppressed + 1} in the last {int(self.window_s // 60)} min)"
                if len(self._state) > 2000:  # bound memory
                    for k in list(self._state)[:1000]:
                        del self._state[k]
                return True
            st[1] += 1
            return False


_configured = False


def setup_logging(level: str | int = "INFO") -> None:
    """Configure the root logger (idempotent; safe in child processes)."""
    global _configured
    root = logging.getLogger()
    if isinstance(level, str):
        level = logging.getLevelName(level.upper())
        if not isinstance(level, int):
            level = logging.INFO
    root.setLevel(level)
    if _configured:
        return
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(OneLineRedactingFormatter())
    handler.addFilter(RateLimitFilter())
    root.addHandler(handler)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    _configured = True


def set_level(level: str) -> None:
    lv = logging.getLevelName(str(level).upper())
    if isinstance(lv, int):
        logging.getLogger().setLevel(lv)
