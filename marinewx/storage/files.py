"""Atomic file writes, JSONL appends and the free-disk floor."""

from __future__ import annotations

import json
import os
import secrets as _secrets
import shutil
import threading
import time
from typing import Any


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: str, data: bytes, fsync: bool = True) -> None:
    """Write to a temp file in the same directory, fsync, then rename."""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{os.path.basename(path)}.tmp-{os.getpid()}-{_secrets.token_hex(4)}")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
        if fsync:
            _fsync_dir(d)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, obj: Any, fsync: bool = True) -> None:
    atomic_write_bytes(path, json.dumps(obj, indent=1, sort_keys=True, default=str).encode("utf-8"), fsync)


def append_jsonl(path: str, obj: Any) -> None:
    """Append one JSON line with a single write() on an O_APPEND descriptor."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    line = (json.dumps(obj, sort_keys=True, default=str, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line  # a torn last line must not swallow this record
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def read_jsonl(path: str):
    """Yield objects from a JSONL file, skipping malformed lines (e.g. a torn tail)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except FileNotFoundError:
        return


def cleanup_temp_files(root: str, max_age_s: float = 3600) -> int:
    """Remove stale '.name.tmp-*' files left by a crash mid-write."""
    n = 0
    now = time.time()
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if fn.startswith(".") and ".tmp-" in fn:
                p = os.path.join(dirpath, fn)
                try:
                    if now - os.path.getmtime(p) > max_age_s:
                        os.unlink(p)
                        n += 1
                except OSError:
                    pass
    return n


class DiskGuard:
    """Answers 'may we save?' using statvfs, cached for a few seconds."""

    def __init__(self, path: str, min_free_mb: int, cache_s: float = 5.0) -> None:
        self.path = path
        self.min_free_mb = min_free_mb
        self.cache_s = cache_s
        self._last = 0.0
        self._ok = True
        self._free_mb = 0.0
        self._lock = threading.Lock()
        self.skipped_saves = 0

    def free_mb(self) -> float:
        try:
            st = os.statvfs(self.path)
            return st.f_bavail * st.f_frsize / 1e6
        except OSError:
            return 0.0

    def ok(self) -> bool:
        with self._lock:
            now = time.monotonic()
            if now - self._last > self.cache_s:
                self._free_mb = self.free_mb()
                self._ok = self._free_mb >= self.min_free_mb
                self._last = now
            return self._ok

    def note_skipped(self) -> None:
        with self._lock:
            self.skipped_saves += 1

    def usage(self) -> dict:
        try:
            du = shutil.disk_usage(self.path)
            total, used, free = du.total, du.used, du.free
        except OSError:
            total = used = free = 0
        return {
            "total_mb": round(total / 1e6, 1),
            "used_mb": round(used / 1e6, 1),
            "free_mb": round(free / 1e6, 1),
            "min_free_mb": self.min_free_mb,
            "low": not self.ok(),
            "skipped_saves": self.skipped_saves,
        }


def dir_size_bytes(root: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total
