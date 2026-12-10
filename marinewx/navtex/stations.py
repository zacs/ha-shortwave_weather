"""NAVTEX station slots: bundled verified table, config overrides, IMO standard.

Precedence for each configured B1 letter:
1. `NAVTEX_SLOTS` from the settings (the user's own, labelled "configured");
2. the bundled table (verified against an official source);
3. the IMO standard allocation for the letter (labelled "unverified").
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache

log = logging.getLogger("navtex.stations")

DATA_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "navtex_stations.json")
SLOT_MIN = 10


@lru_cache(maxsize=1)
def load_table() -> dict:
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        log.error("bundled NAVTEX table unreadable: %s", e)
        return {"stations": []}


def _hhmm(s: str) -> int:
    return int(s[:2]) * 60 + int(s[2:])


def imo_slot_starts(b1: str) -> list[int]:
    """IMO NAVTEX Manual: letter A starts at 0000, each next letter 10 min later, every 4 h."""
    base = (ord(b1.upper()) - ord("A")) * SLOT_MIN
    return [(base + 240 * n) % 1440 for n in range(6)]


def station_info(b1: str) -> dict | None:
    for st in load_table().get("stations", []):
        if st["b1"] == b1.upper():
            return st
    return None


def slots_for(letters: list[str], overrides: dict | None = None) -> dict[str, dict]:
    """Letter -> {starts (minutes UTC), duration, verified, source, name, freq_khz}."""
    out: dict[str, dict] = {}
    overrides = overrides or {}
    for b1 in letters:
        b1 = b1.upper()
        st = station_info(b1)
        name = st["name"] if st else f"Station {b1}"
        freq = float(st.get("freq_khz") or 518.0) if st else 518.0
        if b1 in overrides:
            o = overrides[b1]
            out[b1] = {"starts": sorted(o["starts"]), "duration": o.get("duration", SLOT_MIN), "verified": True,
                       "source": "configured (NAVTEX_SLOTS)", "name": name, "freq_khz": freq}
        elif st:
            out[b1] = {"starts": sorted(_hhmm(t) for t in st["slots"]), "duration": st.get("duration_min", SLOT_MIN),
                       "verified": bool(st.get("verified")), "source": st.get("source", ""), "name": name,
                       "freq_khz": freq}
        else:
            out[b1] = {"starts": imo_slot_starts(b1), "duration": SLOT_MIN, "verified": False,
                       "source": "IMO standard slot for this letter; not verified for your station", "name": name,
                       "freq_khz": freq}
    return out
