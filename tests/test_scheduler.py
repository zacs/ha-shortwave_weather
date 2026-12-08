"""Plan packing and scheduler rules on a fake clock."""

import datetime as dt

import pytest

from marinewx.clock import FakeClock
from marinewx.config import load_config
from marinewx.plan import Target, pack
from marinewx.scheduler import Busy, Scheduler

RATES = [912000, 768000, 456000, 384000, 256000, 192000]


def cfg(tmp_path, **env):
    e = {"DATA_DIR": str(tmp_path)}
    e.update({k: str(v) for k, v in env.items()})
    c = load_config(env=e, data_dir=str(tmp_path))
    assert not c.errors, c.errors
    return c


def at(hh, mm, ss=0):
    return FakeClock(dt.datetime(2026, 12, 8, hh, mm, ss, tzinfo=dt.timezone.utc))


# ------------------------------------------------------------------ packing
def test_pack_lowest_rate_and_offset():
    p = pack("wefax", [8682e3], RATES, 0.8, 10000)
    assert p.sample_rate == 192000 and p.channels_hz == (8682e3,)
    assert abs(p.offset_of(8682e3)) == 10000  # off the DC spike
    p = pack("navtex", [518e3, 490e3], RATES, 0.8, 10000)
    assert p.sample_rate == 192000 and set(p.channels_hz) == {518e3, 490e3}
    for f in p.channels_hz:
        assert abs(p.offset_of(f)) >= 3000 and abs(p.offset_of(f)) + 1000 <= 0.4 * p.sample_rate


def test_pack_needs_higher_rate_and_drops_what_cannot_fit():
    # 8459 (NOJ) and 8682 (NMC) are 223 kHz apart: needs > 192 kS/s
    p = pack("wefax", [8682e3, 8459e3], RATES, 0.8, 10000)
    assert p.sample_rate == 384000 and len(p.channels_hz) == 2
    # 12786 is 4 MHz away: dropped, reported
    p = pack("wefax", [8682e3, 12786e3, 8459e3], RATES, 0.8, 10000)
    assert p.channels_hz == (8682e3, 8459e3) and p.dropped_hz == (12786e3,)
    with pytest.raises(ValueError):
        pack("wefax", [8682e3], [], 0.8, 0)


# ------------------------------------------------------------------ rules
def test_default_wefax_outside_slots_navtex_inside(tmp_path):
    c = cfg(tmp_path, NAVTEX_STATIONS="W", NAVTEX_MARGIN_MIN=2)
    s = Scheduler(c, at(3, 0))
    d = s.decide(None, None)
    assert d.target == Target("wefax", (8682e3,)) and d.rule == "wefax"
    s.clock.set_wall(dt.datetime(2026, 12, 8, 3, 38, tzinfo=dt.timezone.utc))  # W slot 0340, margin 2
    d = s.decide(d.target, None)
    assert d.target.service == "navtex" and "slot W" in d.reason and "Astoria" in d.reason
    s.clock.set_wall(dt.datetime(2026, 12, 8, 3, 52, tzinfo=dt.timezone.utc))
    assert s.decide(d.target, None).target.service == "wefax"
    nxt = s.next_switch(Target("wefax", (8682e3,)))
    assert nxt["target"].startswith("NAVTEX") and dt.datetime.fromtimestamp(
        nxt["at"], dt.timezone.utc).strftime("%H%M") == "0738"


def test_busy_hold_and_caps(tmp_path):
    c = cfg(tmp_path, NAVTEX_STATIONS="W", MAX_IMAGE_MINUTES=20, NAVTEX_HOLD_MAX_MIN=5)
    clock = at(3, 30)
    s = Scheduler(c, clock)
    cur = s.decide(None, None).target
    busy = Busy("wefax", clock.monotonic())
    clock.advance(9 * 60)  # 03:39, inside the NAVTEX slot window
    d = s.decide(cur, busy)
    assert d.rule == "busy" and d.target == cur
    clock.advance(12 * 60)  # 21 min of image: cap reached
    d = s.decide(cur, busy)
    assert d.rule != "busy"
    # NAVTEX hold: a message open at the end of the slot keeps the radio
    clock.set_wall(dt.datetime(2026, 12, 8, 3, 52, tzinfo=dt.timezone.utc))
    nav = Target("navtex", (518e3,))
    b = Busy("navtex", clock.monotonic())
    assert s.decide(nav, b).rule == "busy"
    clock.advance(6 * 60)
    assert s.decide(nav, b).target.service == "wefax"


def test_manual_override_respects_busy_unless_forced(tmp_path):
    c = cfg(tmp_path, NAVTEX_STATIONS="W")
    clock = at(5, 0)
    s = Scheduler(c, clock)
    cur = s.decide(None, None).target
    s.set_override("navtex", None, 30)
    busy = Busy("wefax", clock.monotonic())
    assert s.decide(cur, busy).rule == "busy"
    d = s.decide(cur, None)
    assert d.rule == "override" and d.target.service == "navtex"
    s.set_override("navtex", [490], 30, force=True)
    d = s.decide(cur, busy)
    assert d.rule == "override" and d.target.freqs_hz == (490e3,)
    clock.advance(31 * 60)
    assert s.decide(d.target, None).target.service == "wefax"
    assert s.override is None


def test_priority_wefax_wins_slot_only_while_product_airs(tmp_path):
    table = {"stations": [{"id": "NMC", "callsigns": ["NMC"], "frequencies": [{"khz": 8682.0, "times": "all"}],
                           "schedule": [{"minute": 3 * 60 + 35, "product": "SURFACE ANALYSIS"}]}]}
    c = cfg(tmp_path, NAVTEX_STATIONS="W", PRIORITY="wefax")
    s = Scheduler(c, at(3, 40), wefax_table=table)
    d = s.decide(None, None)
    assert d.target.service == "wefax" and "PRIORITY=wefax" in d.reason
    s.clock.set_wall(dt.datetime(2026, 12, 8, 7, 40, tzinfo=dt.timezone.utc))  # slot, nothing airing
    assert s.decide(None, None).target.service == "navtex"


def test_wefax_schedule_windows_and_priority_navtex(tmp_path):
    c = cfg(tmp_path, NAVTEX_STATIONS="W", WEFAX_SCHEDULE="0000-0600=4346;1800-0000=12786,8459")
    s = Scheduler(c, at(2, 0))
    d = s.decide(None, None)
    assert d.target == Target("wefax", (4346e3,)) and "window 0000-0600" in d.reason
    s.clock.set_wall(dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.timezone.utc))
    d = s.decide(None, None)
    assert d.target.service == "navtex" and "PRIORITY=navtex" in d.reason
    s.clock.set_wall(dt.datetime(2026, 12, 8, 23, 0, tzinfo=dt.timezone.utc))
    assert s.decide(None, None).target.freqs_hz == (12786e3, 8459e3)


def test_mode_removes_a_service(tmp_path):
    s = Scheduler(cfg(tmp_path, MODE="wefax", NAVTEX_STATIONS="W"), at(3, 40))
    assert s.decide(None, None).target.service == "wefax"
    s = Scheduler(cfg(tmp_path, MODE="navtex"), at(12, 0))
    assert s.decide(None, None).target.service == "navtex"
    assert s.next_switch(s.decide(None, None).target) is None


def test_unverified_letter_uses_imo_slot(tmp_path):
    s = Scheduler(cfg(tmp_path, NAVTEX_STATIONS="H"), at(1, 12))  # H = 0110
    d = s.decide(None, None)
    assert d.target.service == "navtex" and "unverified" in d.reason


def test_failed_plan_falls_back_with_backoff(tmp_path):
    c = cfg(tmp_path, NAVTEX_STATIONS="W")
    clock = at(5, 0)
    s = Scheduler(c, clock)
    t = s.decide(None, None).target
    s.mark_failed(t, 60)
    d = s.decide(t, None)
    assert d.rule == "fallback" and d.target.service == "navtex"
    clock.advance(61)
    assert s.decide(d.target, None).target == t
