"""The Status page timeline: predicted switches interleaved with WEFAX
products, NAVTEX slots and the override, on a fake clock."""

import datetime as dt

from marinewx import timeline
from marinewx.clock import FakeClock
from marinewx.config import load_config
from marinewx.scheduler import Busy, Decision, Scheduler
from marinewx.wefax import schedule as wefax_schedule

TABLE = wefax_schedule.load_table(wefax_schedule.DATA_FILE)  # bundled, not a refreshed cache


def setup(tmp_path, hh=15, mm=20, **env):
    e = {"DATA_DIR": str(tmp_path)}
    e.update({k: str(v) for k, v in env.items()})
    cfg = load_config(env=e, data_dir=str(tmp_path))
    clock = FakeClock(dt.datetime(2026, 12, 9, hh, mm, tzinfo=dt.timezone.utc))
    return Scheduler(cfg, clock, wefax_table=TABLE), clock


def build(sch, clock, hours=3.0, decision=None):
    d = decision or sch.decide(None, None)
    return timeline.build(sch, d.target, d, clock.time(), hours, wefax_table=TABLE)


def hhmm(r):
    return dt.datetime.fromtimestamp(r["at"], dt.timezone.utc).strftime("%H:%M")


def find(rows, kind, at, service=None):
    out = [r for r in rows if r["kind"] == kind and hhmm(r) == at and (service is None or r["service"] == service)]
    assert len(out) == 1, (kind, at, [(r["kind"], hhmm(r)) for r in rows])
    return out[0]


def check_consistent(rows):
    """Time order, and every broadcast heard exactly when the plan in force is its service."""
    assert rows[0]["kind"] == "now"
    rest = rows[1:]
    assert [r["at"] for r in rest] == sorted(r["at"] for r in rest)
    on = rows[0]["service"]
    for r in rest:
        if r["kind"] in ("switch", "override_end"):
            on = r["service"]
        elif r["at"] >= rows[0]["at"]:
            assert r["listening"] == (r["service"] == on), (hhmm(r), r)
            assert bool(r["freqs_khz"]) == r["listening"]
            assert r["radio_on"] == (None if r["listening"] else on)


def test_switches_broadcasts_and_misses_in_one_list(tmp_path):
    sch, clock = setup(tmp_path)  # defaults: NMC 8682, NAVTEX W, PRIORITY=navtex
    rows = build(sch, clock)
    check_consistent(rows)
    now = rows[0]
    assert (now["service"], now["source"], now["freqs_khz"]) == ("wefax", "automatic", [8682.0])
    # a product that started 2 minutes ago is still listed
    assert find(rows, "broadcast", "15:18", "wefax")["listening"]
    # Astoria's 1540 slot, with the 2-minute margin either side
    sw = find(rows, "switch", "15:38")
    assert (sw["service"], sw["source"], sw["freqs_khz"]) == ("navtex", "automatic", [518.0])
    assert "NAVTEX slot W" in sw["detail"]
    w = find(rows, "broadcast", "15:40", "navtex")
    assert w["listening"] and w["what"].startswith("W · Astoria") and w["detail"] == "10 min slot"
    missed = find(rows, "broadcast", "15:44", "wefax")
    assert not missed["listening"] and missed["radio_on"] == "navtex"
    back = find(rows, "switch", "15:52")
    assert (back["service"], back["source"]) == ("wefax", "automatic")
    assert find(rows, "broadcast", "15:57", "wefax")["listening"]
    assert all(r["at"] <= clock.time() + 3 * 3600 for r in rows)


def test_override_and_its_end(tmp_path):
    sch, clock = setup(tmp_path)
    sch.set_override("wefax", [12786], 30)  # until 15:50, across Astoria's slot
    rows = build(sch, clock)
    check_consistent(rows)
    assert (rows[0]["source"], rows[0]["freqs_khz"]) == ("override", [12786.0])
    assert not [r for r in rows if r["kind"] == "switch" and hhmm(r) == "15:38"]
    assert find(rows, "broadcast", "15:40", "navtex")["radio_on"] == "wefax"
    assert find(rows, "broadcast", "15:44", "wefax")["freqs_khz"] == [12786.0]
    end = find(rows, "switch", "15:50")  # the override runs out inside the slot
    assert end["service"] == "navtex" and end["source"] == "automatic"
    assert end["detail"].startswith("override ends; NAVTEX slot W")
    assert find(rows, "switch", "15:52")["service"] == "wefax"


def test_override_switch_is_at_its_exact_end(tmp_path):
    sch, clock = setup(tmp_path, 23, 44)
    clock.advance(17)  # 23:44:17
    sch.set_override("wefax", [12786], 30)  # until 00:14:17
    rows = build(sch, clock)
    end = [r for r in rows if r["kind"] == "switch"][0]
    assert end["at"] == sch.override["until"] and end["detail"].startswith("override ends")
    check_consistent(rows)


def test_override_ending_on_the_same_frequency(tmp_path):
    sch, clock = setup(tmp_path)
    sch.set_override("wefax", [8682], 5)
    rows = build(sch, clock)
    check_consistent(rows)
    end = find(rows, "override_end", "15:25")
    assert end["service"] == "wefax" and "keeps the same frequency" in end["detail"]
    assert not [r for r in rows if r["kind"] == "switch" and hhmm(r) == "15:25"]


def test_busy_hold_is_noted_on_the_first_switch(tmp_path):
    sch, clock = setup(tmp_path, 15, 37)
    cur = sch.decide(None, None).target  # WEFAX 8682, a fax is being received
    d = sch.decide(cur, Busy("wefax", clock.monotonic()))
    assert d.rule == "busy"
    rows = build(sch, clock, decision=d)
    assert rows[0]["source"] == "busy"
    assert find(rows, "switch", "15:38")["detail"].endswith("after the reception in progress ends")


def test_mode_limits_what_is_listed(tmp_path):
    sch, clock = setup(tmp_path / "w", MODE="wefax")
    rows = build(sch, clock, hours=24)
    check_consistent(rows)
    assert {r["service"] for r in rows} == {"wefax"} and not [r for r in rows if r["kind"] == "switch"]
    sch, clock = setup(tmp_path / "n", MODE="navtex")
    rows = build(sch, clock, hours=24)
    check_consistent(rows)
    assert {r["service"] for r in rows} == {"navtex"}
    assert len([r for r in rows if r["kind"] == "broadcast"]) == 6  # W's six slots a day


def test_a_day_ahead_crosses_midnight_without_repeats(tmp_path):
    sch, clock = setup(tmp_path, 22, 0)
    rows = build(sch, clock, hours=24)
    check_consistent(rows)
    keys = [(r["kind"], r["at"], r.get("what")) for r in rows]
    assert len(keys) == len(set(keys))
    assert any(hhmm(r) == "03:40" and r["service"] == "navtex" for r in rows)  # tomorrow's W slot
    # 85 NMC products a day, 6 W slots and a switch either side of each slot, plus "now"
    assert len([r for r in rows if r["kind"] == "broadcast" and r["service"] == "wefax"]) in (85, 86)
    assert len([r for r in rows if r["kind"] == "switch"]) == 12


def test_priority_wefax_keeps_faxes_that_are_on_air(tmp_path):
    sch, clock = setup(tmp_path, PRIORITY="wefax")
    rows = build(sch, clock)
    check_consistent(rows)
    assert find(rows, "broadcast", "15:44", "wefax")["listening"]
    assert find(rows, "broadcast", "15:40", "navtex")["radio_on"] == "wefax"


def test_unknown_station_and_no_decision_yet(tmp_path):
    sch, clock = setup(tmp_path, WEFAX_STATION="XXX")
    rows = timeline.build(sch, None, None, clock.time(), 3, wefax_table=TABLE)
    assert rows[0]["kind"] == "now" and rows[0]["service"] is None and rows[0]["detail"] == "starting"
    assert not [r for r in rows if r["kind"] == "broadcast" and r["service"] == "wefax"]
    assert [r for r in rows if r["kind"] == "switch"][0]["service"] == "wefax"  # first plan


def test_decision_reason_is_shown_now(tmp_path):
    sch, clock = setup(tmp_path)
    d = Decision(sch.decide(None, None).target, "WEFAX fixed frequency", "wefax")
    assert build(sch, clock, decision=d)[0]["detail"] == "WEFAX fixed frequency"
