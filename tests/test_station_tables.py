"""Bundled station tables: parsing, label lookup, NAVTEX slots."""

import json
import os
import subprocess
import sys

from marinewx.navtex import stations as NS
from marinewx.wefax import schedule as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_bundled_tables_are_current():
    """The committed JSON matches what the build tool makes from the sources."""
    before = {n: open(os.path.join(ROOT, "marinewx", "data", n)).read()
              for n in ("wefax_stations.json", "navtex_stations.json")}
    subprocess.run([sys.executable, os.path.join(ROOT, "tools", "build_station_tables.py")], check=True,
                   capture_output=True)
    for n, text in before.items():
        assert open(os.path.join(ROOT, "marinewx", "data", n)).read() == text, n


def test_wefax_table_content():
    t = S.load_table()
    nmc = S.find_station(t, "NMC")
    assert nmc["name"].startswith("PT. REYES")
    khz = [f["khz"] for f in nmc["frequencies"]]
    assert khz == [4346.0, 8682.0, 12786.0, 17151.2, 22527.0]
    f4346 = nmc["frequencies"][0]
    assert f4346["times"] == [[100, 968]]  # 0140-1608
    assert S.find_station(t, None, 8682.0)["id"] == "NMC"
    assert S.find_station(t, "JMH")["name"] == "TOKYO, JAPAN"
    assert len(t["stations"]) >= 15


def test_label_lookup():
    t = S.load_table()
    # 0143 NE PACIFIC GOES IR SATELLITE IMAGE on NMC; start tone heard at 0144
    label, st = S.label_for(t, "NMC", 8682.0, 1 * 60 + 44)
    assert label == "NE PACIFIC GOES IR SATELLITE IMAGE" and st["id"] == "NMC"
    # 1403: the second time of the same entry
    assert S.label_for(t, "NMC", 12786.0, 14 * 60 + 3)[0] == "NE PACIFIC GOES IR SATELLITE IMAGE"
    assert S.label_for(t, "NMC", 8682.0, 6 * 60 + 30)[0] == S.UNKNOWN
    # configured station does not use this frequency: the frequency decides
    assert S.label_for(t, "NMC", 8459.0, 0)[1]["id"] == "NOJ"
    assert S.label_for(t, None, 1234.0, 0) == (S.UNKNOWN, None)


def test_station_frequencies_now():
    nmc = S.find_station(S.load_table(), "NMC")
    assert 4346.0 in S.station_frequencies_now(nmc, 2 * 60)
    assert 4346.0 not in S.station_frequencies_now(nmc, 20 * 60)
    assert 22527.0 in S.station_frequencies_now(nmc, 19 * 60)


def test_parser_on_small_sample():
    text = """
SOMEWHERE, TESTLAND
CALL SIGN      FREQUENCIES           TIMES (UTC)        EMISSION       POWER
ABC1             4000   kHz        0000-1200               F3C          4 KW
                 8000.5 kHz        ALL BROADCAST TIMES     F3C          4 KW

0100/1300  SURFACE ANALYSIS                       120/576      00/12      1
----/1400  WAVE FORECAST                          120/576
           (PART 2)
0200/----  ICE CHART                              60/288
"""
    st = S.parse_schedule_text(text, "test")[0]
    assert st.id == "ABC1" and st.name == "SOMEWHERE, TESTLAND"
    assert st.frequencies == [{"khz": 4000.0, "times": [[0, 720]]}, {"khz": 8000.5, "times": "all"}]
    got = [(e["minute"], e["product"], e.get("lpm"), e.get("ioc")) for e in st.schedule]
    assert got == [(60, "SURFACE ANALYSIS", 120, 576), (120, "ICE CHART", 60, 288),
                   (780, "SURFACE ANALYSIS", 120, 576), (840, "WAVE FORECAST (PART 2)", 120, 576)]


def test_navtex_table_verified_us_stations():
    t = NS.load_table()
    letters = {s["b1"]: s for s in t["stations"]}
    assert letters["W"]["name"].startswith("Astoria")
    assert letters["W"]["slots"] == ["0340", "0740", "1140", "1540", "1940", "2340"]
    assert all(s["verified"] and "weather.gov" in s["source"] for s in t["stations"])
    assert set(letters) == set("JXWCQVOFNEARG")


def test_navtex_slot_precedence():
    slots = NS.slots_for(["W", "H", "Q"], overrides={"Q": {"starts": [100], "duration": 12}})
    assert slots["W"]["starts"][0] == 3 * 60 + 40 and slots["W"]["verified"]
    assert slots["H"]["starts"] == NS.imo_slot_starts("H") and not slots["H"]["verified"]
    assert slots["H"]["starts"][0] == 70  # H = 0110
    assert slots["Q"] == {"starts": [100], "duration": 12, "verified": True,
                          "source": "configured (NAVTEX_SLOTS)", "name": slots["Q"]["name"],
                          "freq_khz": slots["Q"]["freq_khz"]}
    assert slots["W"]["freq_khz"] == 518.0 and slots["H"]["freq_khz"] in (490.0, 518.0)
    # every bundled slot agrees with the IMO allocation for its letter
    for st in NS.load_table()["stations"]:
        assert sorted(NS._hhmm(x) for x in st["slots"]) == sorted(NS.imo_slot_starts(st["b1"]))


def test_tables_are_valid_json_files():
    for n in ("wefax_stations.json", "navtex_stations.json"):
        json.load(open(os.path.join(ROOT, "marinewx", "data", n)))


def test_next_fax_broadcasts():
    import calendar
    from marinewx.wefax import schedule as S
    table = S.load_table()
    now = calendar.timegm((2026, 12, 8, 15, 0, 0))  # NMC: 1505 surface analysis part 1
    nxt = S.next_broadcasts(table, "NMC", now, count=3)
    assert [round((b["at"] - now) / 60) for b in nxt] == [5, 18, 31]
    assert "SURFACE ANALYSIS" in nxt[0]["product"]
    late = S.next_broadcasts(table, "NMC", calendar.timegm((2026, 12, 8, 23, 59, 0)), count=2)
    assert late[0]["at"] == calendar.timegm((2026, 12, 8, 23, 56, 0))  # started 3 min ago: still listed
    assert late[1]["at"] == calendar.timegm((2026, 12, 9, 1, 40, 0))  # then wraps to the next day
    assert S.next_broadcasts(table, "NOSUCH", now) == []
