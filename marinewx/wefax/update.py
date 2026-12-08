"""Optional online refresh of the US WEFAX schedules (WEFAX_SCHEDULE_AUTO_UPDATE).

Off by default: the bundled table works offline. When enabled, the NOAA
per-station text files are fetched once a day, parsed with the same parser
that built the bundled table, sanity-checked and written to
`<data>/cache/wefax_stations.json`, which then takes precedence. Any failure
keeps the previous table.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import time
import urllib.request

from ..clock import iso
from ..storage.files import atomic_write_json
from . import schedule

log = logging.getLogger("wefax.update")

BASE_URL = "https://tgftp.nws.noaa.gov/fax/"
FILES = ["hfreyes.txt", "hfak.txt", "hfhi.txt", "hfmarsh.txt", "hfgulf.txt"]
MAX_BYTES = 2 * 1024 * 1024
MIN_ENTRIES = 5


def http_get(url: str, timeout: float = 30.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "marinewx-schedule-refresh"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("response too large")
    return data.decode("utf-8", "replace")


def refresh(data_dir: str, fetch=http_get, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    with open(schedule.DATA_FILE, "r", encoding="utf-8") as f:
        table = json.load(f)
    table = copy.deepcopy(table)
    by_id = {s["id"]: i for i, s in enumerate(table["stations"])}
    updated: list[str] = []
    errors: dict[str, str] = {}
    sources = list(table.get("sources", []))
    for fn in FILES:
        url = BASE_URL + fn
        try:
            parsed = schedule.parse_schedule_text(fetch(url), source=f"NOAA {url} (fetched {iso(now)[:10]})")
        except Exception as e:
            errors[fn] = f"{type(e).__name__}: {e}"
            continue
        good = [s for s in parsed if len(s.schedule) >= MIN_ENTRIES and s.frequencies]
        if not good:
            errors[fn] = "no usable schedule in the file"
            continue
        for st in good:
            d = st.to_dict()
            if st.id in by_id:
                table["stations"][by_id[st.id]] = d
            else:
                by_id[st.id] = len(table["stations"])
                table["stations"].append(d)
            updated.append(st.id)
        sources.append(f"NOAA {url} (fetched {iso(now)[:10]})")
    if updated:
        table["sources"] = sources
        table["refreshed_at"] = iso(now)
        table["refreshed"] = sorted(set(updated))
        atomic_write_json(os.path.join(data_dir, "cache", "wefax_stations.json"), table)
        log.info("WEFAX schedules refreshed for %s", ", ".join(sorted(set(updated))))
    if errors:
        log.warning("WEFAX schedule refresh: %s", "; ".join(f"{k}: {v}" for k, v in errors.items()))
    return {"updated": sorted(set(updated)), "errors": errors, "at": iso(now)}
