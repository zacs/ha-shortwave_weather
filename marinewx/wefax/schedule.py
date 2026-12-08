"""Radiofax station schedules: parse NOAA's text layout, look up product labels.

The same parser builds the bundled table (`tools/build_station_tables.py`,
from NOAA's "Worldwide Marine Radiofacsimile Broadcast Schedules" and the
per-station `hf*.txt` files) and reads files fetched by the optional online
refresh. A station block starts at a "CALL SIGN ... FREQUENCIES" header; its
frequency rows follow, then schedule rows like `0143/1403  PRODUCT  120/576`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache

log = logging.getLogger("wefax.schedule")

DATA_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "wefax_stations.json")
UNKNOWN = "Unknown product"

_HEADER_RE = re.compile(r"CALL\s*SIGNS?\b.*FREQUENC|FREQUENC\w*\s+CALL\s*SIGN", re.I)
_NUM = r"\d{2,5}(?:[.,]\d+)?"
_FREQ_RE = re.compile(rf"^\s*(?:(?P<call>[A-Z][A-Z0-9]{{1,6}}(?: \d{{1,2}})?)\s+)?(?P<star0>\*)?(?P<khz>{_NUM})\s*kHz"
                      rf"\s*(?P<star>\*)?(?P<rest>.*)$")
_FREQ_FIRST_RE = re.compile(rf"^\s*(?P<khz>{_NUM})\s*kHz\s+(?!ALL\b)(?P<call>[A-Z]{{3}}\d?)\b(?P<rest>.*)$")
_DOT_TIME_RE = re.compile(r"^\s*(?P<t>\d{2})\.(?P<m>\d{2})\s+(?P<text>\S.*)$")
_NAME_RE = re.compile(r"^[A-Z0-9 .,'/()&\-]+$")
_FREQ_LINE_RE = re.compile(r"^\s*Frequency\s*-\s*(?P<khz>\d{2,5}(?:\.\d+)?)\s*kHz", re.I)
_RANGE_RE = re.compile(r"(\d{4})Z?\s*-\s*(\d{4})Z?")
_TIME_TOKEN = r"(?:\d{4}|-{2,})"
_SCHED_RE = re.compile(rf"^\s*(?P<times>{_TIME_TOKEN}(?:\s*/\s*{_TIME_TOKEN})*)\s+(?P<text>\S.*)$")
_SPAN_RE = re.compile(r"^\s*(?P<a>\d{4})\s*-\s*(?P<b>\d{4})\s+(?P<text>\S.*)$")
_MODE_RE = re.compile(r"\b(60|90|100|120|240)\s*/\s*(288|576)\b")
_LEAD_COLS_RE = re.compile(r"^(?:\s*(?:\d{1,2}|\d{2}\.\d{2}|\d{4}|-+))+\s+")
_PAGE_RE = re.compile(r"^\s*[IVX]+-\d+\s*$|^\s*\d+\s*$")


def _minutes(hhmm: str) -> int | None:
    if not hhmm.isdigit() or len(hhmm) != 4:
        return None
    h, m = int(hhmm[:2]), int(hhmm[2:])
    if h > 24 or m > 59:
        return None
    return (h % 24) * 60 + m


@dataclass
class Station:
    id: str
    name: str
    callsigns: list = field(default_factory=list)
    frequencies: list = field(default_factory=list)  # {"khz", "times": "all" | [[start, end] minutes], "note"}
    schedule: list = field(default_factory=list)  # {"minute", "product", "lpm", "ioc", "freq_khz"}
    source: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "callsigns": self.callsigns, "frequencies": self.frequencies,
                "schedule": self.schedule, "source": self.source}


def _clean_name(line: str) -> str:
    return re.sub(r"\s+", " ", line).strip(" -")


def parse_schedule_text(text: str, source: str = "") -> list[Station]:
    """Parse one NOAA schedule text (pdftotext -layout or hf*.txt)."""
    lines = text.splitlines()
    stations: list[Station] = []
    cur: Station | None = None
    in_freqs = False
    cur_freq: float | None = None  # "Frequency - X kHz" sub-schedules
    last_entries: list[dict] = []
    prev_lines: list[str] = []
    for raw in lines:
        line = raw.rstrip()
        if _HEADER_RE.search(line):
            cands = [p.strip() for p in reversed(prev_lines[-14:])
                     if p.strip() and not _PAGE_RE.match(p) and not p.strip().startswith("(")]
            named = [c for c in cands if "," in c and _NAME_RE.match(c)]
            name = _clean_name(named[0] if named else (cands[0] if cands else ""))
            cur = Station(id="", name=name, source=source)
            stations.append(cur)
            in_freqs = True
            cur_freq = None
            last_entries = []
            prev_lines = []
            continue
        prev_lines.append(line)
        if cur is None:
            continue
        m = (_FREQ_FIRST_RE.match(line) or _FREQ_RE.match(line)) if in_freqs else None
        if m:
            khz = float(m.group("khz").replace(",", "."))
            call = (m.group("call") or "").replace(" ", "")
            if call and call not in cur.callsigns:
                cur.callsigns.append(call)
            rest = m.group("rest")
            times: object = "all"
            r = _RANGE_RE.search(rest)
            if r and "ALL" not in rest.upper():
                a, b = _minutes(r.group(1)), _minutes(r.group(2))
                if a is not None and b is not None:
                    times = [[a, b]]
            entry = {"khz": khz, "times": times}
            if m.groupdict().get("star") or m.groupdict().get("star0"):
                entry["note"] = "may be the carrier frequency (assigned = carrier + 1.9 kHz)"
            if not any(f["khz"] == khz for f in cur.frequencies):
                cur.frequencies.append(entry)
            continue
        if in_freqs and line.strip() and len(cur.frequencies) and not _FREQ_RE.match(line):
            in_freqs = False
        fm = _FREQ_LINE_RE.match(line)
        if fm:
            cur_freq = float(fm.group("khz"))
            if not any(f["khz"] == cur_freq for f in cur.frequencies):
                cur.frequencies.append({"khz": cur_freq, "times": "all"})
            continue
        dm = _DOT_TIME_RE.match(line)
        if dm and not in_freqs:
            mnt = _minutes(dm.group("t") + dm.group("m"))
            mode = _MODE_RE.search(dm.group("text"))
            if mnt is not None and mode:
                product = _clean_name(_LEAD_COLS_RE.sub("", dm.group("text")[mode.end():]))
                if product:
                    e = {"minute": mnt, "product": product, "lpm": int(mode.group(1)), "ioc": int(mode.group(2))}
                    cur.schedule.append(e)
                    last_entries = [e]
                continue
        sm = _SPAN_RE.match(line) or _SCHED_RE.match(line)
        if sm:
            text_part = sm.group("text")
            if "times" in sm.groupdict() and sm.groupdict().get("times"):
                tokens = [t.strip() for t in sm.group("times").split("/")]
            else:
                tokens = [sm.group("a")]
            mins = [x for x in (_minutes(t) for t in tokens) if x is not None]
            if not mins:
                continue
            mode = _MODE_RE.search(text_part)
            product = text_part[: mode.start()] if mode else re.split(r"\s{3,}", text_part)[0]
            if mode and not product.strip():
                product = _LEAD_COLS_RE.sub("", text_part[mode.end():])
            product = _clean_name(product)
            if not product or product.upper() in ("UTC",):
                continue
            for mnt in mins:
                e = {"minute": mnt, "product": product}
                if mode:
                    e["lpm"], e["ioc"] = int(mode.group(1)), int(mode.group(2))
                if cur_freq is not None:
                    e["freq_khz"] = cur_freq
                cur.schedule.append(e)
            last_entries = cur.schedule[-len(mins):]
            continue
        # continuation of a product name on the next line (indented text, no times)
        if last_entries and raw.startswith("    ") and line.strip().isupper() and len(line.strip()) < 70 \
                and not _MODE_RE.search(line):
            cont = _clean_name(line)
            if len(last_entries[0]["product"]) + len(cont) < 120:
                for e in last_entries:
                    e["product"] += " " + cont
            continue
        last_entries = []
    for st in stations:
        st.id = (st.callsigns[0] if st.callsigns else re.sub(r"[^A-Z0-9]+", "_", st.name.upper()).strip("_")[:24])
        st.schedule.sort(key=lambda e: e["minute"])
    return [s for s in stations if s.frequencies]


# ------------------------------------------------------------------ lookups
@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


_cache_file: str | None = None


def set_cache_dir(data_dir: str | None) -> None:
    """Use `<data_dir>/cache/wefax_stations.json` (the optional online refresh)
    in preference to the bundled table when it exists."""
    global _cache_file
    _cache_file = os.path.join(data_dir, "cache", "wefax_stations.json") if data_dir else None


def cache_file() -> str | None:
    return _cache_file


def load_table(path: str | None = None) -> dict:
    """A table at `path`, else the refreshed cache, else the bundled table."""
    cands = [p for p in (path, _cache_file) if p and os.path.exists(p)]
    for p in cands + [DATA_FILE]:
        try:
            return _load(p, os.path.getmtime(p))
        except (OSError, ValueError) as e:
            if p == DATA_FILE:
                log.error("bundled WEFAX table unreadable: %s", e)
    return {"stations": []}


def find_station(table: dict, station_id: str | None = None, freq_khz: float | None = None) -> dict | None:
    stations = table.get("stations", [])
    if station_id:
        sid = station_id.upper()
        for s in stations:
            if s["id"].upper() == sid or sid in (c.upper() for c in s.get("callsigns", [])):
                return s
    if freq_khz is not None:
        best = None
        for s in stations:
            for f in s.get("frequencies", []):
                d = abs(f["khz"] - freq_khz)
                if d <= 0.6 and (best is None or d < best[0]):
                    best = (d, s)
        if best:
            return best[1]
    return None


def label_for(table: dict, station_id: str | None, freq_khz: float, minute_of_day: int,
              tolerance_min: int = 3) -> tuple[str, dict | None]:
    """Product name for an image that started at `minute_of_day` (UTC).

    The station is the configured one if it transmits on this frequency,
    otherwise the one whose frequency list contains `freq_khz`.
    """
    st = find_station(table, station_id)
    if st is None or not any(abs(f["khz"] - freq_khz) <= 0.6 for f in st.get("frequencies", [])):
        st = find_station(table, None, freq_khz) or st
    if st is None:
        return UNKNOWN, None
    best = None
    for e in st.get("schedule", []):
        if e.get("freq_khz") is not None and abs(e["freq_khz"] - freq_khz) > 0.6:
            continue
        d = abs(e["minute"] - minute_of_day)
        d = min(d, 1440 - d)
        if d <= tolerance_min and (best is None or d < best[0]):
            best = (d, e)
    if best is None:
        return UNKNOWN, st
    return best[1]["product"], st


def next_broadcasts(table: dict, station_id: str | None, now: float, count: int = 6) -> list[dict]:
    """The station's next scheduled products from `now` (UTC epoch seconds),
    including one that started in the last few minutes."""
    st = find_station(table, station_id)
    if st is None:
        return []
    day0 = now - now % 86400
    entries = sorted(st.get("schedule", []), key=lambda e: e["minute"])
    out: list[dict] = []
    for day in (0, 1):
        for e in entries:
            t = day0 + day * 86400 + e["minute"] * 60
            if t >= now - 180:
                out.append({"at": t, "product": e["product"]})
                if len(out) >= count:
                    return out
    return out


def station_frequencies_now(station: dict, minute_of_day: int) -> list[float]:
    """Frequencies the station is on the air with at this minute."""
    out = []
    for f in station.get("frequencies", []):
        t = f.get("times", "all")
        if t == "all":
            out.append(f["khz"])
            continue
        for a, b in t:
            if (a <= minute_of_day <= b) if a <= b else (minute_of_day >= a or minute_of_day <= b):
                out.append(f["khz"])
                break
    return out
