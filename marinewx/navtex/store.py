"""NAVTEX storage with deduplication.

Every copy and fragment is appended to `navtex/YYYY-MM-DD.jsonl` first (the
source of truth), then indexed in SQLite. The same B1B2B3B4 heard again within
`NAVTEX_DEDUP_HOURS` is one message:

* all copies are kept with their receive times;
* the message text comes from the best copy: complete before incomplete, then
  fewest errors, then longest;
* copies of exactly the same length fill each other's `*` characters;
* serial `00` is never matched by ID alone: the texts must also be at least
  85 % similar (ignoring error characters).
"""

from __future__ import annotations

import difflib
import logging
import os
import uuid
from dataclasses import asdict, is_dataclass

from ..clock import iso
from ..storage.db import Database
from ..storage.files import append_jsonl, read_jsonl

log = logging.getLogger("navtex.store")

SIMILARITY_00 = 0.85


def similarity(a: str, b: str, limit: int = 2000) -> float:
    a2 = a.replace("*", "")[:limit]
    b2 = b.replace("*", "")[:limit]
    if not a2 and not b2:
        return 1.0
    sm = difflib.SequenceMatcher(None, a2, b2, autojunk=False)
    if sm.real_quick_ratio() < SIMILARITY_00 or sm.quick_ratio() < SIMILARITY_00:
        return sm.quick_ratio()
    return sm.ratio()


def _rank(c: dict) -> tuple:
    return (0 if c["complete"] else 1, c["errors"], -c["length"])


def merge_texts(best: str, others: list[str]) -> str:
    """Fill `*` in `best` from copies of exactly the same length."""
    chars = list(best)
    for o in others:
        if len(o) != len(best):
            continue
        for i, ch in enumerate(chars):
            if ch == "*" and o[i] != "*":
                chars[i] = o[i]
    return "".join(chars)


def _length(text: str) -> int:
    return sum(1 for ch in text if ch != "\n")


class NavtexStore:
    def __init__(self, db: Database, data_dir: str, dedup_hours: float = 72.0) -> None:
        self.db = db
        self.root = os.path.join(data_dir, "navtex")
        self.dedup_hours = dedup_hours

    def jsonl_path(self, ts: float) -> str:
        return os.path.join(self.root, iso(ts)[:10] + ".jsonl")

    def add(self, copy, write_file: bool = True) -> dict:
        """Store a NavtexCopy (or record dict). Returns the indexing result."""
        rec = asdict(copy) if is_dataclass(copy) else dict(copy)
        rec.pop("codes", None)
        rec.setdefault("copy_uid", uuid.uuid4().hex)
        rec.setdefault("heard_at", rec.get("started_at"))
        if write_file:
            try:
                append_jsonl(self.jsonl_path(rec["heard_at"]), rec)
            except OSError as e:  # disk trouble: keep the index anyway
                log.error("cannot append NAVTEX record: %s", e)
        return self.index(rec)

    # ------------------------------------------------------------ indexing
    def index(self, rec: dict) -> dict:
        if rec.get("kind") == "fragment":
            self.db.execute(
                "INSERT INTO navtex_fragments(heard_at, freq_hz, text, errors, length, error_rate, end_reason, "
                "copy_uid) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(copy_uid) DO NOTHING",
                (rec["heard_at"], rec.get("freq_hz"), rec["text"], rec["errors"], rec["length"],
                 rec["error_rate"], rec.get("end_reason"), rec["copy_uid"]))
            return {"kind": "fragment", "new": True, "record": rec}
        if self.db.one("SELECT id FROM navtex_copies WHERE copy_uid=?", (rec["copy_uid"],)):
            return {"kind": "message", "new": False, "duplicate_record": True}
        with self.db.transaction():
            mid = self._find_message(rec)
            new = mid is None
            if new:
                cur = self.db.execute(
                    "INSERT INTO navtex_messages(b1, b2, serial, first_heard, last_heard, freq_hz, text, errors, "
                    "length, error_rate, complete, copies) VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                    (rec["b1"], rec["b2"], rec["serial"], rec["heard_at"], rec["heard_at"], rec.get("freq_hz"),
                     rec["text"], rec["errors"], rec["length"], rec["error_rate"], int(bool(rec["complete"]))))
                mid = cur.lastrowid
            self.db.execute(
                "INSERT INTO navtex_copies(message_id, heard_at, freq_hz, text, errors, length, error_rate, "
                "complete, end_reason, snr_db, copy_uid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mid, rec["heard_at"], rec.get("freq_hz"), rec["text"], rec["errors"], rec["length"],
                 rec["error_rate"], int(bool(rec["complete"])), rec.get("end_reason"), rec.get("snr_db"),
                 rec["copy_uid"]))
            self._refresh(mid)
            self.db.note_station(rec["b1"], rec["heard_at"], new)
        msg = self.db.one("SELECT * FROM navtex_messages WHERE id=?", (mid,))
        return {"kind": "message", "new": new, "message_id": mid, "message": msg}

    def _find_message(self, rec: dict) -> int | None:
        window = self.dedup_hours * 3600.0
        cands = self.db.query(
            "SELECT id, text FROM navtex_messages WHERE b1=? AND b2=? AND serial=? AND last_heard >= ? "
            "AND first_heard <= ? ORDER BY last_heard DESC",
            (rec["b1"], rec["b2"], rec["serial"], rec["heard_at"] - window, rec["heard_at"] + window))
        for c in cands:
            if rec["serial"] != "00":
                return c["id"]
            if similarity(c["text"], rec["text"]) >= SIMILARITY_00:
                return c["id"]
        return None

    def _refresh(self, mid: int) -> None:
        copies = self.db.query("SELECT * FROM navtex_copies WHERE message_id=? ORDER BY heard_at", (mid,))
        best = min(copies, key=_rank)
        text = merge_texts(best["text"], [c["text"] for c in copies if c is not best])
        errors = text.count("*")
        length = _length(text)
        self.db.execute(
            "UPDATE navtex_messages SET text=?, errors=?, length=?, error_rate=?, complete=?, copies=?, "
            "first_heard=?, last_heard=?, freq_hz=? WHERE id=?",
            (text, errors, length, round(errors / length, 4) if length else 1.0, best["complete"], len(copies),
             min(c["heard_at"] for c in copies), max(c["heard_at"] for c in copies), best["freq_hz"], mid))

    # ------------------------------------------------------------ files
    def files(self) -> list[str]:
        try:
            names = sorted(n for n in os.listdir(self.root) if n.endswith(".jsonl"))
        except FileNotFoundError:
            return []
        return [os.path.join(self.root, n) for n in names]

    def rebuild(self) -> int:
        """Replay all JSONL records into the (empty) index."""
        n = 0
        for path in self.files():
            for rec in read_jsonl(path):
                if not isinstance(rec, dict) or "copy_uid" not in rec or "text" not in rec:
                    continue
                try:
                    self.index(rec)
                    n += 1
                except (KeyError, TypeError) as e:
                    log.warning("skipping bad NAVTEX record in %s: %s", path, e)
        return n

    def prune_files(self, cutoff_ts: float) -> int:
        """Delete daily files entirely older than the cutoff day."""
        cutoff_day = iso(cutoff_ts)[:10]
        removed = 0
        for path in self.files():
            day = os.path.basename(path)[:10]
            if day < cutoff_day:
                try:
                    os.unlink(path)
                    removed += 1
                except OSError as e:
                    log.warning("cannot remove %s: %s", path, e)
        return removed
