#!/usr/bin/env python3
"""Build the bundled station tables from the committed official sources.

    python3 tools/build_station_tables.py

Reads tools/station_sources/ and writes:
  marinewx/data/wefax_stations.json   radiofax frequencies and schedules
  marinewx/data/navtex_stations.json  NAVTEX time slots with provenance

Sources (see tools/station_sources/README.md): NOAA "Worldwide Marine
Radiofacsimile Broadcast Schedules" (rfax.pdf converted with
`pdftotext -layout`), NOAA per-station hf*.txt files (preferred for US
stations), and the NWS page listing USCG NAVTEX broadcast times.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from marinewx.wefax.schedule import parse_schedule_text  # noqa: E402

SRC = os.path.join(ROOT, "tools", "station_sources")
OUT = os.path.join(ROOT, "marinewx", "data")

WEFAX_SOURCES = [
    # (file, provenance); later files override earlier ones for the same station id
    ("rfax.txt", "NOAA Worldwide Marine Radiofacsimile Broadcast Schedules, March 7, 2025 "
                 "(https://weather.gov/marine/media/rfax.pdf)"),
    ("hfak.txt", "NOAA https://tgftp.nws.noaa.gov/fax/hfak.txt (modified 2023-03-27)"),
    ("hfreyes.txt", "NOAA https://tgftp.nws.noaa.gov/fax/hfreyes.txt (modified 2023-03-27)"),
    ("hfhi.txt", "NOAA https://tgftp.nws.noaa.gov/fax/hfhi.txt (modified 2023-03-27)"),
    ("hfmarsh.txt", "NOAA https://tgftp.nws.noaa.gov/fax/hfmarsh.txt (modified 2023-03-27)"),
    ("hfgulf.txt", "NOAA https://tgftp.nws.noaa.gov/fax/hfgulf.txt (modified 2026-03-12)"),
]

NWS_URL = "https://www.weather.gov/marine/uscg_broadcasts"
NWS_RETRIEVED = "2026-12-08"

# Station names for the NWS rows (the page gives only the city).
US_NAVTEX_NAMES = {
    "Kodiak": "Kodiak, Alaska (USCG)", "Astoria": "Astoria, Oregon (USCG)",
    "San Francisco": "San Francisco, California (USCG)", "Cambria": "Cambria, California (USCG)",
    "Marianas": "Guam, Marianas (USCG)", "Honolulu": "Honolulu, Hawaii (USCG)",
    "Boston": "Boston, Massachusetts (USCG)", "Portsmouth": "Portsmouth, Virginia (USCG)",
    "Charleston": "Charleston, South Carolina (USCG)", "Miami": "Miami, Florida (USCG)",
    "San Juan": "San Juan, Puerto Rico (USCG)", "New Orleans": "New Orleans, Louisiana (USCG)",
}

# Stations outside the US are not bundled: no official source for them could
# be reached while building (Canadian Coast Guard and IMO pages were
# unreachable), and guessing letters or times is not acceptable. For any other
# B1 letter the receiver uses the IMO standard slot and marks it unverified.


def build_wefax() -> dict:
    stations: dict[str, dict] = {}
    for fname, prov in WEFAX_SOURCES:
        path = os.path.join(SRC, fname)
        with open(path, encoding="utf-8", errors="replace") as f:
            parsed = parse_schedule_text(f.read(), source=prov)
        for st in parsed:
            d = st.to_dict()
            if st.id in stations and fname == "rfax.txt":
                # the worldwide document lists some stations twice: merge
                old = stations[st.id]
                old["frequencies"] += [x for x in d["frequencies"]
                                       if all(x["khz"] != y["khz"] for y in old["frequencies"])]
                old["schedule"] += d["schedule"]
                continue
            stations[st.id] = d
    # Charleville (VMC) and Wiluna (VMW) share one schedule in the document,
    # printed after the VMW block.
    if "VMC" in stations and "VMW" in stations and not stations["VMC"]["schedule"]:
        stations["VMC"]["schedule"] = list(stations["VMW"]["schedule"])
    out = sorted(stations.values(), key=lambda s: s["id"])
    return {
        "note": "Frequencies are ASSIGNED (centre) frequencies unless noted; tune the receiver to them. "
                "A USB voice dial would read 1.9 kHz lower.",
        "sources": [p for _, p in WEFAX_SOURCES],
        "stations": out,
    }


def parse_nws_navtex(path: str) -> list[dict]:
    s = open(path, encoding="utf-8", errors="replace").read()
    t = html.unescape(re.sub(r"<[^>]+>", " | ", s))
    t = re.sub(r"(\s*\|\s*)+", " | ", t)
    t = re.sub(r"\s+", " ", t)
    i = t.find("NAVTEX Broadcast Schedule (Station")
    j = t.find("1. Kodiak also broadcasts")
    if i < 0 or j < 0:
        raise SystemExit("NAVTEX table not found in the NWS page")
    cells = [c.strip() for c in t[i:j].split("|") if c.strip()]
    stations = []
    k = 0
    while k < len(cells):
        name = cells[k]
        if name in US_NAVTEX_NAMES:
            # gather letters then times until the next station name
            letters, times = [], []
            k += 1
            while k < len(cells) and cells[k] not in US_NAVTEX_NAMES and cells[k] != "Adak":
                c = cells[k]
                if re.fullmatch(r"[A-X]", c):
                    letters.append(c)
                times += re.findall(r"\b(\d{4})\b", c)
                k += 1
            if name == "Kodiak":
                # Kodiak J and X (X: slots of the former Adak station)
                groups = {"J": [x for x in times if x[2:] == "30"], "X": [x for x in times if x[2:] == "50"]}
            else:
                groups = {letters[0]: times}
            for b1, tl in groups.items():
                stations.append({
                    "b1": b1, "name": US_NAVTEX_NAMES[name], "freq_khz": 518.0,
                    "weather_times": sorted(set(tl)), "verified": True,
                    "source": f"{NWS_URL} (retrieved {NWS_RETRIEVED})",
                })
        else:
            k += 1
    return stations


def imo_slot_starts(b1: str) -> list[str]:
    """The IMO NAVTEX Manual's time-slot allocation for a B1 letter."""
    base = (ord(b1.upper()) - ord("A")) * 10
    return [f"{(base + 240 * n) // 60:02d}{(base + 240 * n) % 60:02d}" for n in range(6)]


def build_navtex() -> dict:
    us = parse_nws_navtex(os.path.join(SRC, "nws_uscg_broadcasts.html"))
    for st in us:
        # The NWS times are the station's weather slots; check they are the
        # standard IMO slots for the letter, then use the full 4-hourly set.
        imo = imo_slot_starts(st["b1"])
        if not set(st["weather_times"]) <= set(imo):
            raise SystemExit(f"{st['b1']} {st['name']}: NWS times {st['weather_times']} are not IMO slots {imo}")
        st["slots"] = imo
        st["duration_min"] = 10
    return {
        "note": "NAVTEX transmits on 518 kHz (international, English). Each station letter (B1) has a "
                "10-minute slot every 4 hours. US slots are verified against the NWS page; the slot "
                "for any other letter is the IMO standard allocation and is shown as unverified.",
        "stations": us,
    }


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    wefax = build_wefax()
    navtex = build_navtex()
    for name, obj in (("wefax_stations.json", wefax), ("navtex_stations.json", navtex)):
        p = os.path.join(OUT, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1, sort_keys=True, ensure_ascii=False)
            f.write("\n")
        print(f"wrote {p}")
    print(f"WEFAX stations: {len(wefax['stations'])}, NAVTEX stations: {len(navtex['stations'])}")


if __name__ == "__main__":
    main()
