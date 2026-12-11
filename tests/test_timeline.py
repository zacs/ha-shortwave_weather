"""The Status page timeline: predicted switches interleaved with WEFAX
products, NAVTEX slots and the override, on a fake clock; and past rows with
their results from the listening log, images and NAVTEX copies."""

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


def now_row(rows):
    return next(r for r in rows if r["kind"] == "now")


def check_consistent(rows):
    """Time order, the past before "now", and every future broadcast heard
    exactly when the plan in force is its service."""
    assert [r["at"] for r in rows] == sorted(r["at"] for r in rows)
    i = [r["kind"] for r in rows].index("now")
    assert all(r.get("past") for r in rows[:i]) and not any(r.get("past") for r in rows[i + 1:])
    assert all(r.get("result") for r in rows[:i] if r["kind"] == "broadcast")
    on = rows[i]["service"]
    for r in rows[i + 1:]:
        if r["kind"] in ("switch", "override_end"):
            on = r["service"]
        else:
            assert r["listening"] == (r["service"] == on), (hhmm(r), r)
            assert bool(r["freqs_khz"]) == r["listening"]
            assert r["radio_on"] == (None if r["listening"] else on)
            assert (r.get("result") or {}).get("status") == (None if r["listening"] else "skip")


def test_switches_broadcasts_and_misses_in_one_list(tmp_path):
    sch, clock = setup(tmp_path)  # defaults: NMC 8682, NAVTEX W, PRIORITY=navtex
    rows = build(sch, clock)
    check_consistent(rows)
    now = now_row(rows)
    assert (now["service"], now["source"], now["freqs_khz"]) == ("wefax", "automatic", [8682.0])
    # a product that started 2 minutes ago is still listed, as being listened to
    r = find(rows, "broadcast", "15:18", "wefax")
    assert r["past"] and r["result"]["status"] == "live" and r["freqs_khz"] == [8682.0]
    # Astoria's 1540 slot, with the 2-minute margin either side
    sw = find(rows, "switch", "15:38")
    assert (sw["service"], sw["source"], sw["freqs_khz"]) == ("navtex", "automatic", [518.0])
    assert "NAVTEX slot W" in sw["detail"]
    w = find(rows, "broadcast", "15:40", "navtex")
    assert w["listening"] and w["what"].startswith("W · Astoria") and w["detail"] == "10 min slot"
    missed = find(rows, "broadcast", "15:44", "wefax")
    assert not missed["listening"] and missed["radio_on"] == "navtex"
    assert missed["result"] == {"status": "skip", "text": "will be missed: radio on NAVTEX 518 kHz", "links": []}
    back = find(rows, "switch", "15:52")
    assert (back["service"], back["source"]) == ("wefax", "automatic")
    assert find(rows, "broadcast", "15:57", "wefax")["listening"]
    assert all(r["at"] <= clock.time() + 3 * 3600 for r in rows)


def test_override_and_its_end(tmp_path):
    sch, clock = setup(tmp_path)
    sch.set_override("wefax", [12786], 30)  # until 15:50, across Astoria's slot
    rows = build(sch, clock)
    check_consistent(rows)
    assert (now_row(rows)["source"], now_row(rows)["freqs_khz"]) == ("override", [12786.0])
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
    end = [r for r in rows if r["kind"] == "switch" and not r.get("past")][0]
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
    assert now_row(rows)["source"] == "busy"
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
    assert now_row(rows)["service"] is None and now_row(rows)["detail"] == "starting"
    assert not [r for r in rows if r["kind"] == "broadcast" and r["service"] == "wefax"]
    assert [r for r in rows if r["kind"] == "switch"][0]["service"] == "wefax"  # first plan


def test_decision_reason_is_shown_now(tmp_path):
    sch, clock = setup(tmp_path)
    d = Decision(sch.decide(None, None).target, "WEFAX fixed frequency", "wefax")
    assert now_row(build(sch, clock, decision=d))["detail"] == "WEFAX fixed frequency"


# ------------------------------------------------------------------ the past
def T(hh, mm, ss=0):
    return dt.datetime(2026, 12, 9, hh, mm, ss, tzinfo=dt.timezone.utc).timestamp()


def stretch(a, b, service, freqs, receiving=True, rule="wefax", reason="WEFAX fixed frequency", detail=None,
            open_=False):
    return {"id": int(a), "start": a, "end": b, "service": service, "freqs": ",".join(f"{f:g}" for f in freqs),
            "freqs_khz": list(freqs), "receiving": receiving, "rule": rule, "reason": reason, "detail": detail,
            "open": open_}


def by_what(rows, at, service):
    return find(rows, "broadcast", at, service)["result"]


def test_past_rows_say_what_came_of_each_broadcast(tmp_path):
    """16:30, two hours back: on WEFAX, Astoria's 15:40 slot on NAVTEX, back
    to WEFAX, the receiver lost from 16:05, the app down 16:20-16:25."""
    sch, clock = setup(tmp_path, 16, 30)
    now = clock.time()
    log = [stretch(T(14, 0), T(15, 38), "wefax", [8682]),
           stretch(T(15, 38), T(15, 52), "navtex", [518], rule="navtex_slot", reason="NAVTEX slot W 1540"),
           stretch(T(15, 52), T(16, 5), "wefax", [8682]),
           stretch(T(16, 5), T(16, 20), "wefax", [8682], receiving=False, detail="no samples for 10s"),
           stretch(T(16, 25), now, "wefax", [8682], open_=True)]
    imgs = [{"id": "img1", "started_at": T(14, 35, 20), "station": "NMC", "quality": 88.0, "partial": False,
             "freq_hz": 8682e3},
            {"id": "img2", "started_at": T(14, 45, 10), "station": "NMC", "quality": 40.0, "partial": True,
             "end_reason": "signal_lost", "freq_hz": 8682e3},
            {"id": "img3", "started_at": T(15, 10), "station": "NOJ", "product": "SURFACE ANALYSIS",
             "quality": 70.0, "partial": False, "freq_hz": 8682e3}]
    copies = [{"heard_at": T(15, 39), "freq_hz": 518e3, "message_id": 9, "complete": 1, "b1": "Q", "b2": "A",
               "serial": "01", "first_heard": T(15, 39)},
              {"heard_at": T(15, 41), "freq_hz": 518e3, "message_id": 7, "complete": 1, "b1": "W", "b2": "E",
               "serial": "12", "first_heard": T(15, 41)},
              {"heard_at": T(15, 45), "freq_hz": 518e3, "message_id": 3, "complete": 1, "b1": "W", "b2": "A",
               "serial": "05", "first_heard": T(11, 42)}]
    d = sch.decide(None, None)
    rows = timeline.build(sch, d.target, d, now, 3, wefax_table=TABLE, back_hours=2,
                          past={"log": log, "images": imgs, "copies": copies, "fragments": []})
    check_consistent(rows)
    ok = by_what(rows, "14:35", "wefax")
    assert ok["status"] == "ok" and ok["text"] == "received · quality 88"
    assert ok["links"] == [{"href": "/image/img1", "label": "image"}]
    part = by_what(rows, "14:45", "wefax")
    assert part["status"] == "partial" and part["text"].startswith("partial (signal_lost)")
    assert part["links"][0]["href"] == "/image/img2"
    for at in ("14:55", "15:05", "15:18", "15:31", "15:57"):  # on 8682 and receiving: nothing decoded
        assert by_what(rows, at, "wefax") == {"status": "fail", "text": "nothing received", "links": []}, at
    # the radio was on NAVTEX for its start and came back at 15:52, mid-chart
    assert by_what(rows, "15:44", "wefax") == {"status": "skip", "text": "missed the start: radio on NAVTEX 518 kHz",
                                               "links": []}
    assert find(rows, "broadcast", "15:44", "wefax")["freqs_khz"] == [8682.0]
    assert by_what(rows, "16:08", "wefax") == {"status": "fail", "text": "radio not receiving", "links": []}
    assert find(rows, "broadcast", "14:35", "wefax")["freqs_khz"] == [8682.0]
    # Astoria's slot: one new message and a repeat, linked
    w = by_what(rows, "15:40", "navtex")
    assert w["status"] == "ok" and w["text"] == "2 messages, 1 new"
    assert [x["href"] for x in w["links"]] == ["/navtex/7", "/navtex/3"]
    assert [x["label"] for x in w["links"]] == ["WE12", "WA05"]
    # heard outside any followed slot: a row of its own
    q = find(rows, "broadcast", "15:39", "navtex")
    assert q["detail"] == "station not followed" and q["result"]["links"][0]["href"] == "/navtex/9"
    # an image from another station: a row of its own
    noj = find(rows, "broadcast", "15:10", "wefax")
    assert noj["what"] == "SURFACE ANALYSIS" and noj["detail"] == "station NOJ" and noj["result"]["status"] == "ok"
    # what happened to the radio: rows that say so themselves, with no result
    sw = find(rows, "switch", "15:38")
    assert sw["past"] and (sw["service"], sw["source"], sw["detail"]) == ("navtex", "automatic", "NAVTEX slot W 1540")
    assert find(rows, "switch", "15:52")["service"] == "wefax"
    out = find(rows, "outage", "16:05")
    assert out["detail"] == "no samples for 10s · for 15 min"
    gap = find(rows, "gap", "16:20")
    assert gap["detail"] == "for 5 min"
    again = find(rows, "start", "16:25")
    assert (again["service"], again["detail"]) == ("wefax", "WEFAX fixed frequency")
    assert not [r for r in rows if r["kind"] != "broadcast" and r.get("result")]
    assert not [r for r in rows if r["kind"] == "switch" and r.get("past") and r["at"] < T(14, 30)]


def test_a_fax_is_waited_for_received_or_missed_one_product_at_a_time(tmp_path):
    sch, clock = setup(tmp_path, 15, 20)  # 2 minutes after the 15:18 chart was due
    d = sch.decide(None, None)
    log = [stretch(T(15, 0), clock.time(), "wefax", [8682], open_=True)]

    def at(hh, mm, **past):
        clock.advance(T(hh, mm) - clock.time())
        log[-1]["end"] = clock.time()
        return timeline.build(sch, d.target, d, clock.time(), 1, wefax_table=TABLE, back_hours=1,
                              past=dict(past, log=log))

    assert by_what(at(15, 20), "15:18", "wefax") == {"status": "live", "text": "listening", "links": []}
    # the decoder heard its start tone: receiving, and that product only
    live = [{"channel": "wefax-8682", "started_at": T(15, 18, 4), "updated_at": T(15, 24, 58)}]
    rows = at(15, 25, live=live)
    assert by_what(rows, "15:18", "wefax") == {"status": "live", "text": "receiving",
                                               "links": [{"href": "/", "label": "live view"}]}
    assert [r["at"] for r in rows if (r.get("result") or {}).get("status") == "live"] == [T(15, 18)]
    # received, being post-processed: not "nothing received" meanwhile
    rows = at(15, 32, pending=[{"id": "x", "started_at": T(15, 18, 4), "station": "NMC"}])
    assert by_what(rows, "15:18", "wefax") == {"status": "ok", "text": "received, processing", "links": []}
    assert by_what(rows, "15:31", "wefax") == {"status": "live", "text": "listening", "links": []}
    # no start tone within 3 minutes of the next chart: nothing received, at once
    rows = at(15, 35)
    assert by_what(rows, "15:31", "wefax") == {"status": "fail", "text": "nothing received", "links": []}
    assert not [r for r in rows if (r.get("result") or {}).get("status") == "live"]


def test_what_the_user_saw_after_a_redeploy(tmp_path):
    """The app restarted at 23:25:18, a minute into the 23:24 chart, then went
    to Astoria's 23:40 slot at 23:38 (the regression this pins down: two
    rows "listening", and switches with results)."""
    sch, clock = setup(tmp_path, 23, 35)
    clock.advance(27)
    d = sch.decide(None, None)
    log = [stretch(T(23, 25, 18), clock.time(), "wefax", [8682], open_=True)]
    rows = timeline.build(sch, d.target, d, clock.time(), 1, wefax_table=TABLE, back_hours=3, past={"log": log})
    check_consistent(rows)
    assert by_what(rows, "22:14", "wefax") == {"status": "none", "text": "app not running", "links": []}
    assert by_what(rows, "23:24", "wefax") == {"status": "none", "text": "missed the start: app not running",
                                               "links": []}
    assert find(rows, "broadcast", "23:24", "wefax")["freqs_khz"] == [8682.0]  # on it after the start
    assert by_what(rows, "23:35", "wefax") == {"status": "live", "text": "listening", "links": []}
    start = find(rows, "start", "23:25")
    assert "result" not in start and start["detail"] == "WEFAX fixed frequency"
    # 23:44: on NAVTEX for the slot
    clock.advance(T(23, 44) - clock.time())
    log = [stretch(T(23, 25, 18), T(23, 38), "wefax", [8682]),
           stretch(T(23, 38), clock.time(), "navtex", [518], rule="navtex_slot",
                   reason="NAVTEX slot W (Astoria, Oregon (USCG)) 2340+10m", open_=True)]
    d = sch.decide(d.target, None)
    rows = timeline.build(sch, d.target, d, clock.time(), 1, wefax_table=TABLE, back_hours=3, past={"log": log})
    check_consistent(rows)
    assert by_what(rows, "23:35", "wefax") == {"status": "fail", "text": "nothing received", "links": []}
    assert by_what(rows, "23:40", "navtex") == {"status": "live", "text": "listening", "links": []}
    assert [r["what"] for r in rows if (r.get("result") or {}).get("status") == "live"] == \
        ["W · Astoria, Oregon (USCG)"]
    assert not [r for r in rows if r["kind"] in ("switch", "start") and r.get("result")]


def test_back_on_a_fax_seconds_after_its_start_is_too_late(tmp_path):
    sch, clock = setup(tmp_path, 15, 50)
    d = sch.decide(None, None)

    def result(log):
        return by_what(timeline.build(sch, d.target, d, clock.time(), 1, wefax_table=TABLE, back_hours=1,
                                      past={"log": log}), "15:44", "wefax")

    nav = stretch(T(15, 0), T(15, 44, 25), "navtex", [518], rule="override", reason="manual override")
    back = stretch(T(15, 44, 25), clock.time(), "wefax", [8682], open_=True)
    assert result([nav, back]) == {"status": "skip", "text": "missed the start: radio on NAVTEX 518 kHz", "links": []}
    back["start"] = nav["end"] = T(15, 44, 4)  # within the first seconds: heard
    assert result([nav, back]) == {"status": "fail", "text": "nothing received", "links": []}
    dead = stretch(T(15, 44, 25), clock.time(), "wefax", [8682], receiving=False, open_=True)
    nav["end"] = T(15, 44, 25)
    assert result([nav, dead])["text"] == "missed the start: radio on NAVTEX 518 kHz"
    dead["start"] = nav["end"] = T(15, 43)
    assert result([nav, dead]) == {"status": "fail", "text": "radio not receiving", "links": []}


def test_navtex_slot_fragments_silence_and_no_record(tmp_path):
    sch, clock = setup(tmp_path, 20, 0, MODE="navtex")
    now = clock.time()
    log = [stretch(T(15, 0), T(18, 0), "navtex", [518], rule="only", reason="MODE=navtex"),
           stretch(T(19, 0), now, "navtex", [518], rule="only", reason="MODE=navtex", open_=True)]
    frags = [{"heard_at": T(15, 43), "freq_hz": 518e3}, {"heard_at": T(15, 46), "freq_hz": 490e3}]
    rows = timeline.build(sch, sch.decide(None, None).target, None, now, 1, back_hours=12,
                          past={"log": log, "fragments": frags})
    check_consistent(rows)
    assert by_what(rows, "15:40", "navtex") == {"status": "partial",
                                                "text": "1 fragment only: no message header decoded",
                                                "links": [{"href": "/navtex?fragments=1", "label": "fragments"}]}
    assert by_what(rows, "11:40", "navtex")["status"] == "none"  # before the log starts
    assert by_what(rows, "19:40", "navtex") == {"status": "fail", "text": "nothing heard", "links": []}
    clock.advance(T(19, 45) - clock.time())  # during the slot: not a failure yet
    rows = timeline.build(sch, sch.decide(None, None).target, None, clock.time(), 1, back_hours=1,
                          past={"log": log})
    assert by_what(rows, "19:40", "navtex") == {"status": "live", "text": "listening", "links": []}
    assert find(rows, "gap", "18:00")["detail"] == "for 60 min"
    assert find(rows, "start", "19:00")["detail"] == "MODE=navtex"
    # started mid-slot: what it heard of it
    late = [stretch(T(19, 46), clock.time(), "navtex", [518], rule="only", reason="MODE=navtex", open_=True)]
    clock.advance(T(19, 55) - clock.time())
    late[0]["end"] = clock.time()
    rows = timeline.build(sch, sch.decide(None, None).target, None, clock.time(), 1, back_hours=1,
                          past={"log": late})
    assert by_what(rows, "19:40", "navtex")["text"] == "nothing heard (on it 4 of 10 min)"
    # a message still coming in after the slot
    cur = sch.decide(None, None).target
    busy = Decision(cur, "busy: receiving a NAVTEX message", "busy")
    clock.advance(T(19, 51) - clock.time())
    rows = timeline.build(sch, cur, busy, clock.time(), 1, back_hours=1, past={"log": log})
    assert by_what(rows, "19:40", "navtex") == {"status": "live", "text": "receiving", "links": []}
