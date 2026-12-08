"""The WEFAX image library on disk: rebuild, reconcile, delete, retention.

Sidecar JSON files are the source of truth; the database is an index of them.
"""

from __future__ import annotations

import json
import logging
import os
import time

log = logging.getLogger("images")


def safe_path(data_dir: str, rel: str | None) -> str | None:
    """Absolute path of a data-relative path, or None if it escapes data_dir."""
    if not rel:
        return None
    root = os.path.realpath(data_dir)
    p = os.path.realpath(os.path.join(root, rel))
    return p if p.startswith(root + os.sep) else None


def day_dirs(data_dir: str) -> list[str]:
    """wefax/YYYY/MM/DD directories, oldest first."""
    base = os.path.join(data_dir, "wefax")
    out = []
    for y in _digits(base, 4):
        for m in _digits(os.path.join(base, y), 2):
            for d in _digits(os.path.join(base, y, m), 2):
                out.append(os.path.join(base, y, m, d))
    return out


def _digits(path: str, n: int) -> list[str]:
    try:
        return sorted(x for x in os.listdir(path) if len(x) == n and x.isdigit())
    except OSError:
        return []


def sidecars(data_dir: str, last_days: int | None = None) -> list[str]:
    dirs = day_dirs(data_dir)
    if last_days is not None:
        dirs = dirs[-last_days:]
    out = []
    for d in dirs:
        try:
            out += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".json") and not f.startswith(".")]
        except OSError:
            continue
    return out


def load_sidecar(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError) as e:
        log.warning("unreadable sidecar %s: %s", path, e)
        return None
    if not isinstance(meta, dict) or not meta.get("id") or not meta.get("png"):
        return None
    return meta


def index_meta(db, meta: dict) -> None:
    m = dict(meta)
    m.setdefault("slant_ppm", meta.get("clock_ppm_measured"))
    db.upsert_image(m)


def rebuild(db, data_dir: str) -> int:
    n = 0
    for p in sidecars(data_dir):
        meta = load_sidecar(p)
        if meta is not None:
            index_meta(db, meta)
            n += 1
    log.info("indexed %d images from sidecars", n)
    return n


def unindexed(db, data_dir: str, last_days: int = 3) -> list[dict]:
    """Sidecars of the last days that are missing from the index (e.g. after a
    crash between saving and post-processing)."""
    out = []
    for p in sidecars(data_dir, last_days):
        meta = load_sidecar(p)
        if meta is not None and db.get_image(meta["id"]) is None:
            out.append(meta)
    return out


def _files(data_dir: str, row: dict) -> list[str]:
    return [p for p in (safe_path(data_dir, row.get(k)) for k in ("png", "thumb", "sidecar")) if p]


def delete(db, data_dir: str, row: dict) -> int:
    freed = 0
    for p in _files(data_dir, row):
        try:
            freed += os.path.getsize(p)
            os.unlink(p)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("cannot delete %s: %s", p, e)
    db.delete_image(row["id"])
    return freed


def _prune_empty_dirs(data_dir: str) -> None:
    for d in reversed(day_dirs(data_dir)):
        for p in (d, os.path.dirname(d), os.path.dirname(os.path.dirname(d))):
            try:
                os.rmdir(p)  # only succeeds when empty
            except OSError:
                break


def retention(db, navtex_store, data_dir: str, max_age_days: float, max_gb: float, now: float | None = None,
              keep_days_today: bool = True) -> dict:
    """Delete images older than max_age_days, then the oldest until the image
    files total at most max_gb; prune NAVTEX older than max_age_days."""
    now = time.time() if now is None else now
    cutoff = now - max_age_days * 86400
    res = {"deleted_age": 0, "deleted_size": 0, "freed_bytes": 0}
    for row in db.query("SELECT id, png, thumb, sidecar FROM images WHERE started_at < ?", (cutoff,)):
        res["freed_bytes"] += delete(db, data_dir, row)
        res["deleted_age"] += 1
    rows = db.query("SELECT id, png, thumb, sidecar, started_at FROM images ORDER BY started_at ASC")
    sizes = []
    total = 0
    for r in rows:
        s = 0
        for p in _files(data_dir, r):
            try:
                s += os.path.getsize(p)
            except OSError:
                pass
        sizes.append(s)
        total += s
    limit = max_gb * 1024 ** 3
    i = 0
    while total > limit and i < len(rows) - 1:  # never delete the newest image for size
        res["freed_bytes"] += delete(db, data_dir, rows[i])
        total -= sizes[i]
        res["deleted_size"] += 1
        i += 1
    res["image_bytes"] = total
    if navtex_store is not None:
        db.prune_before(cutoff)
        res["navtex_files_removed"] = navtex_store.prune_files(cutoff)
    _prune_empty_dirs(data_dir)
    if res["deleted_age"] or res["deleted_size"]:
        log.info("retention: deleted %d images by age, %d by size", res["deleted_age"], res["deleted_size"])
    return res
