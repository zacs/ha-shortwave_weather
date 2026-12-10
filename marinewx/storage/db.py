"""SQLite index (WAL) with corruption recovery.

The database is an index only: images are rebuilt from their JSON sidecars and
NAVTEX from the daily JSONL files. A database that fails `quick_check` at
startup, or reports "malformed" at runtime, is moved aside and rebuilt.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable

log = logging.getLogger("db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
  id TEXT PRIMARY KEY,
  started_at REAL NOT NULL,
  ended_at REAL,
  freq_hz REAL,
  station TEXT,
  product TEXT,
  lpm INTEGER,
  ioc INTEGER,
  width INTEGER,
  height INTEGER,
  quality REAL,
  snr_db REAL,
  partial INTEGER NOT NULL DEFAULT 0,
  end_reason TEXT,
  png TEXT,
  thumb TEXT,
  sidecar TEXT,
  slant_ppm REAL,
  meta TEXT
);
CREATE INDEX IF NOT EXISTS images_started ON images(started_at DESC);

CREATE TABLE IF NOT EXISTS navtex_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  b1 TEXT NOT NULL, b2 TEXT NOT NULL, serial TEXT NOT NULL,
  first_heard REAL NOT NULL, last_heard REAL NOT NULL,
  freq_hz REAL,
  text TEXT NOT NULL,
  errors INTEGER NOT NULL, length INTEGER NOT NULL, error_rate REAL NOT NULL,
  complete INTEGER NOT NULL,
  copies INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS navtex_key ON navtex_messages(b1, b2, serial, last_heard);
CREATE INDEX IF NOT EXISTS navtex_heard ON navtex_messages(last_heard DESC);

CREATE TABLE IF NOT EXISTS navtex_copies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id INTEGER NOT NULL,
  heard_at REAL NOT NULL,
  freq_hz REAL,
  text TEXT NOT NULL,
  errors INTEGER NOT NULL, length INTEGER NOT NULL, error_rate REAL NOT NULL,
  complete INTEGER NOT NULL,
  end_reason TEXT,
  snr_db REAL,
  copy_uid TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS navtex_copies_msg ON navtex_copies(message_id);
CREATE INDEX IF NOT EXISTS navtex_copies_heard ON navtex_copies(heard_at);

CREATE TABLE IF NOT EXISTS navtex_fragments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  heard_at REAL NOT NULL,
  freq_hz REAL,
  text TEXT NOT NULL,
  errors INTEGER NOT NULL, length INTEGER NOT NULL, error_rate REAL NOT NULL,
  end_reason TEXT,
  copy_uid TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS navtex_frag_heard ON navtex_fragments(heard_at DESC);

-- what the radio was on and whether it was receiving (listening.py)
CREATE TABLE IF NOT EXISTS listening (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  start REAL NOT NULL,
  end REAL NOT NULL,
  service TEXT NOT NULL,
  freqs TEXT NOT NULL,
  receiving INTEGER NOT NULL,
  rule TEXT,
  reason TEXT,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS listening_end ON listening(end);

CREATE TABLE IF NOT EXISTS stations_heard (
  letter TEXT PRIMARY KEY,
  first_heard REAL NOT NULL,
  last_heard REAL NOT NULL,
  msg_count INTEGER NOT NULL
);
"""

IMAGE_COLS = ["id", "started_at", "ended_at", "freq_hz", "station", "product", "lpm", "ioc", "width",
              "height", "quality", "snr_db", "partial", "end_reason", "png", "thumb", "sidecar",
              "slant_ppm", "meta"]


class DatabaseCorrupt(Exception):
    pass


class Database:
    def __init__(self, path: str, rebuild: Callable[["Database"], None] | None = None) -> None:
        self.path = path
        self._rebuild_cb = rebuild
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self.recoveries = 0
        self.last_recovery: str | None = None

    # ------------------------------------------------------------ lifecycle
    def open(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        fresh = not os.path.exists(self.path)
        try:
            self._connect()
            ok = self._conn.execute("PRAGMA quick_check").fetchone()[0]
            if ok != "ok":
                raise DatabaseCorrupt(ok)
            self._conn.executescript(SCHEMA)
        except (sqlite3.DatabaseError, DatabaseCorrupt) as e:
            log.error("database unusable (%s); moving it aside and rebuilding", e)
            self._recover(str(e))
            return
        if fresh and self._rebuild_cb:
            self._run_rebuild()

    def _connect(self) -> None:
        self._conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def _recover(self, reason: str) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            for suffix in ("", "-wal", "-shm"):
                p = self.path + suffix
                if os.path.exists(p):
                    try:
                        os.replace(p, f"{self.path}.corrupt-{stamp}{suffix}")
                    except OSError as e:
                        log.error("cannot move %s aside: %s", p, e)
                        try:
                            os.unlink(p)
                        except OSError:
                            pass
            self._connect()
            self._conn.executescript(SCHEMA)
            self.recoveries += 1
            self.last_recovery = f"{stamp}: {reason}"
            self._run_rebuild()

    def _run_rebuild(self) -> None:
        if not self._rebuild_cb:
            return
        t0 = time.monotonic()
        try:
            self._rebuild_cb(self)
            log.info("database rebuilt from files in %.1fs", time.monotonic() - t0)
        except Exception as e:  # keep going with whatever was rebuilt
            log.error("database rebuild incomplete: %s", e)

    # ------------------------------------------------------------ helpers
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            try:
                return self._conn.execute(sql, tuple(params))
            except sqlite3.DatabaseError as e:
                if "malformed" in str(e) or "not a database" in str(e):
                    log.error("database corrupt at runtime (%s); rebuilding", e)
                    self._recover(str(e))
                    return self._conn.execute(sql, tuple(params))
                raise

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        r = self.execute(sql, params).fetchone()
        return dict(r) if r else None

    def transaction(self):
        return _Txn(self)

    # ------------------------------------------------------------ images
    def upsert_image(self, meta: dict) -> None:
        row = {c: meta.get(c) for c in IMAGE_COLS}
        row["partial"] = 1 if meta.get("partial") else 0
        extra = {k: v for k, v in meta.items() if k not in IMAGE_COLS}
        row["meta"] = json.dumps(extra, default=str)
        cols = ",".join(IMAGE_COLS)
        qs = ",".join("?" for _ in IMAGE_COLS)
        upd = ",".join(f"{c}=excluded.{c}" for c in IMAGE_COLS if c != "id")
        self.execute(f"INSERT INTO images ({cols}) VALUES ({qs}) ON CONFLICT(id) DO UPDATE SET {upd}",
                     [row[c] for c in IMAGE_COLS])

    def get_image(self, image_id: str) -> dict | None:
        return self._img(self.one("SELECT * FROM images WHERE id=?", (image_id,)))

    def list_images(self, limit: int = 50, offset: int = 0) -> list[dict]:
        return [self._img(r) for r in self.query(
            "SELECT * FROM images ORDER BY started_at DESC LIMIT ? OFFSET ?", (limit, offset))]

    def latest_image(self, include_partial: bool = False, min_quality: float = 0.0) -> dict | None:
        sql = "SELECT * FROM images WHERE quality >= ?"
        if not include_partial:
            sql += " AND partial = 0"
        sql += " ORDER BY started_at DESC LIMIT 1"
        return self._img(self.one(sql, (min_quality,)))

    def count_images(self) -> int:
        return self.one("SELECT COUNT(*) AS n FROM images")["n"]

    def delete_image(self, image_id: str) -> None:
        self.execute("DELETE FROM images WHERE id=?", (image_id,))

    @staticmethod
    def _img(r: dict | None) -> dict | None:
        if r is None:
            return None
        meta = r.pop("meta", None)
        if meta:
            try:
                r.update({k: v for k, v in json.loads(meta).items() if k not in r})
            except ValueError:
                pass
        r["partial"] = bool(r.get("partial"))
        return r

    # ------------------------------------------------------------ navtex
    def stations_heard(self) -> list[dict]:
        return self.query("SELECT * FROM stations_heard ORDER BY letter")

    def note_station(self, letter: str, heard_at: float, new_message: bool) -> None:
        self.execute(
            "INSERT INTO stations_heard(letter, first_heard, last_heard, msg_count) VALUES (?,?,?,?) "
            "ON CONFLICT(letter) DO UPDATE SET first_heard=min(first_heard, excluded.first_heard), "
            "last_heard=max(last_heard, excluded.last_heard), msg_count=msg_count+?",
            (letter, heard_at, heard_at, 1 if new_message else 0, 1 if new_message else 0))

    def list_messages(self, station: str | None = None, mtype: str | None = None, limit: int = 100,
                      offset: int = 0) -> list[dict]:
        sql = "SELECT * FROM navtex_messages WHERE 1=1"
        p: list[Any] = []
        if station:
            sql += " AND b1=?"
            p.append(station)
        if mtype:
            sql += " AND b2=?"
            p.append(mtype)
        sql += " ORDER BY last_heard DESC LIMIT ? OFFSET ?"
        p += [limit, offset]
        return self.query(sql, p)

    def get_message(self, mid: int) -> dict | None:
        m = self.one("SELECT * FROM navtex_messages WHERE id=?", (mid,))
        if m:
            m["copies_list"] = self.query(
                "SELECT * FROM navtex_copies WHERE message_id=? ORDER BY heard_at", (mid,))
        return m

    def list_fragments(self, limit: int = 50) -> list[dict]:
        return self.query("SELECT * FROM navtex_fragments ORDER BY heard_at DESC LIMIT ?", (limit,))

    def latest_message_per_station_type(self) -> list[dict]:
        return self.query(
            "SELECT m.* FROM navtex_messages m JOIN (SELECT b1, b2, max(last_heard) lh FROM navtex_messages "
            "GROUP BY b1, b2) x ON m.b1=x.b1 AND m.b2=x.b2 AND m.last_heard=x.lh")

    def prune_before(self, cutoff: float) -> None:
        with self.transaction():
            self.execute("DELETE FROM navtex_copies WHERE message_id IN "
                         "(SELECT id FROM navtex_messages WHERE last_heard < ?)", (cutoff,))
            self.execute("DELETE FROM navtex_messages WHERE last_heard < ?", (cutoff,))
            self.execute("DELETE FROM navtex_fragments WHERE heard_at < ?", (cutoff,))


class _Txn:
    def __init__(self, db: Database) -> None:
        self.db = db

    def __enter__(self):
        self.db._lock.acquire()
        self.db._conn.execute("BEGIN")
        return self.db

    def __exit__(self, et, ev, tb):
        try:
            if et is None:
                self.db._conn.execute("COMMIT")
            else:
                self.db._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        finally:
            self.db._lock.release()
        return False
