"""What the radio was on, and whether it was receiving: a small log in the
database for the past part of the Status timeline ("was the radio on 518 kHz
during Astoria's 15:40 slot, and did it work?").

One row per stretch: start, end, service, frequencies, receiving, and the
rule and reason that chose the plan. A row starts
* at once when the plan changes (a switch), carrying the receiving state of
  the row before: a switch restarts the capture, and those few seconds are
  not an outage;
* when the radio starts or stops delivering samples, once the new state has
  held for DEBOUNCE_S, from the moment it changed.
The open row's end moves forward every HEARTBEAT_S, so after a crash or a
power cut the log overstates the last stretch by at most that much.

Like the rest of the database it is an index of sorts: if the database is
rebuilt after corruption this history is lost (images and NAVTEX are not).
"""

from __future__ import annotations

from typing import Any

DEBOUNCE_S = 20.0
HEARTBEAT_S = 60.0
KEEP_DAYS = 30
TINY_S = 2.0  # a stretch shorter than this is dropped when it closes


def freqs_text(freqs_hz) -> str:
    return ",".join(f"{f / 1000:g}" for f in freqs_hz)


class ListeningLog:
    def __init__(self, db) -> None:
        self.db = db
        self.row: dict[str, Any] | None = None  # the open stretch
        self.pending: tuple[bool, float, str] | None = None  # (receiving, since, detail)
        self.beat = 0.0

    def update(self, now: float, target, receiving: bool, rule: str | None, reason: str | None,
               detail: str = "") -> None:
        """Called about once a second with the plan in force and whether the
        radio is delivering samples for it."""
        if target is None:
            return
        freqs = freqs_text(target.freqs_hz)
        r = self.row
        if r is None or (r["service"], r["freqs"]) != (target.service, freqs):
            # a new plan (or the first one since start): assume it receives until shown otherwise
            carry = r["receiving"] if r is not None else True
            self._close(now)
            self._open(now, target.service, freqs, carry, rule, reason, "")
            self.pending = None if receiving == carry else (receiving, now, detail)
            return
        if receiving == r["receiving"]:
            self.pending = None
        elif self.pending is None or self.pending[0] != receiving:
            self.pending = (receiving, now, detail)
        elif now - self.pending[1] >= DEBOUNCE_S:
            rec, since, det = self.pending
            self.pending = None
            self._close(since)
            self._open(since, r["service"], r["freqs"], rec, r["rule"], r["reason"], "" if rec else det)
            return
        if now - self.beat >= HEARTBEAT_S:
            cur = self.db.execute("UPDATE listening SET end=? WHERE id=?", (now, r["id"]))
            self.beat = now
            if cur.rowcount == 0:  # the database was rebuilt under us: carry on from here
                self._open(now, r["service"], r["freqs"], r["receiving"], r["rule"], r["reason"], "")

    def close(self, now: float) -> None:
        self._close(now)
        self.pending = None

    def rows(self, t0: float, t1: float, now: float) -> list[dict]:
        """Stretches overlapping [t0, t1], oldest first; the open one ends now."""
        out = self.db.query("SELECT * FROM listening WHERE end >= ? AND start <= ? ORDER BY start, id", (t0, t1))
        for x in out:
            x["receiving"] = bool(x["receiving"])
            x["freqs_khz"] = [float(f) for f in x["freqs"].split(",") if f]
            x["open"] = self.row is not None and x["id"] == self.row["id"]
            if x["open"]:
                x["end"] = max(x["end"], now)
        return out

    def prune(self, cutoff: float) -> None:
        self.db.execute("DELETE FROM listening WHERE end < ?", (cutoff,))

    # ------------------------------------------------------------ internals
    def _open(self, t: float, service: str, freqs: str, receiving: bool, rule, reason, detail: str) -> None:
        cur = self.db.execute(
            "INSERT INTO listening(start, end, service, freqs, receiving, rule, reason, detail) "
            "VALUES (?,?,?,?,?,?,?,?)", (t, t, service, freqs, int(receiving), rule, reason, detail or None))
        self.row = {"id": cur.lastrowid, "start": t, "service": service, "freqs": freqs,
                    "receiving": receiving, "rule": rule, "reason": reason}
        self.beat = t

    def _close(self, t: float) -> None:
        r = self.row
        self.row = None
        if r is None:
            return
        if t - r["start"] < TINY_S:
            self.db.execute("DELETE FROM listening WHERE id=?", (r["id"],))
        else:
            self.db.execute("UPDATE listening SET end=? WHERE id=?", (t, r["id"]))
