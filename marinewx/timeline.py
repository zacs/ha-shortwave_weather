"""The Status page's timeline: when the radio changes frequency, what for, and
how past broadcasts went.

One list in time order of
* "now": what the radio is on and why;
* "switch": a change of plan, automatic (schedule rules) or override. Past
  ones come from the listening log (what really happened), future ones are
  predicted with Scheduler.simulate(), the same rules as the live decision;
* "start": the app starting (the first stretch of the log after a hole);
* "gap": the app wasn't running (a hole in the listening log);
* "outage": the radio was on its plan but delivered no samples;
* "override_end": an override running out without changing frequency;
* "broadcast": a WEFAX product from the station's published schedule, or a
  followed NAVTEX station's slot. Future ones say whether the plan will be
  on them; past ones carry a result (received with links to the images or
  messages, partial, nothing, missed the start, radio elsewhere, app not
  running). Images and NAVTEX messages that fit no scheduled broadcast get
  rows of their own.

Only broadcasts have results: the other rows say what happened themselves.
At most one WEFAX product is "listening" or "receiving" at a time: the one
whose start may still come, or whose live reception it is.

A busy hold (a fax or message still being received) can delay a predicted
switch; that can't be predicted and is noted on the first future switch.
"""

from __future__ import annotations

import bisect

from .navtex import stations as navtex_stations
from .plan import Target
from .wefax import schedule as wefax_schedule

DAY = 86400.0
MAX_ROWS = 600
IN_PROGRESS_S = 180.0     # with no past shown, a product that started this recently is still listed
WEFAX_EARLY_S = 60.0      # an image may start this long before its scheduled time
WEFAX_LATE_S = 30 * 60.0  # ...or this long after it and still be that product
WEFAX_START_S = 60.0      # the start tone and phasing: missed, no fax can be decoded (decoder.py)
WEFAX_WAIT_S = 180.0      # a start is waited for this long after the scheduled time
WEFAX_START_HEARD = 0.9   # receiving for this much of the first minute: the start tone was heard
WEFAX_LONGEST_S = 25 * 60.0
NAVTEX_LATE_S = 120.0     # a message may run on past its slot
GAP_S = 120.0             # a hole in the listening log this long: the app wasn't running
OUTAGE_S = 60.0           # a stretch without samples shorter than this isn't listed
FREQ_TOL_KHZ = {"wefax": 3.0, "navtex": 1.0}
NAVTEX_RUN_GAP_S = 20 * 60.0
MAX_LINKS = 6


def _khz(target: Target | None) -> list[float]:
    return [round(f / 1000, 3) for f in target.freqs_hz] if target else []


def _on(service: str | None, freqs_khz: list, want_service: str, want_khz: list) -> bool:
    """Is a plan (service, frequencies) on a broadcast (service, possible frequencies)?"""
    if service != want_service:
        return False
    if not want_khz or not freqs_khz:
        return True
    tol = FREQ_TOL_KHZ.get(want_service, 1.0)
    return any(abs(a - b) <= tol for a in freqs_khz for b in want_khz)


def _label(service: str | None, freqs_khz: list) -> str:
    if not service:
        return "nothing"
    return f"{service.upper()} {', '.join(f'{f:g}' for f in freqs_khz)} kHz" if freqs_khz else service.upper()


def _span(s: float) -> str:
    s = abs(s)
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    return f"{s / 3600:.1f} h"


def _res(status: str, text: str, links: list | None = None) -> dict:
    """status: ok, partial, fail (it should have worked), skip (radio elsewhere), none (app not running), live."""
    return {"status": status, "text": text, "links": links or []}


def build(scheduler, current: Target | None, decision, now: float, hours: float,
          wefax_table: dict | None = None, back_hours: float = 0.0, past: dict | None = None) -> list[dict]:
    """`past`: what happened, from the database: {"log": ListeningLog.rows(), "images": [...],
    "copies": [NAVTEX copies with b1, b2, serial, message_id, first_heard], "fragments": [...],
    "live": [WEFAX receptions in progress]}."""
    cfg = scheduler.cfg
    past = past or {}
    log = past.get("log") or []
    minutes = max(1, int(hours * 60))
    end = now + minutes * 60
    p0 = now - max(0.0, back_hours) * 3600
    sim = scheduler.simulate(minutes)
    plan_at = {t: tgt for t, tgt, _s, _r in sim}
    first_grid = sim[0][0] if sim else now

    def target_at(t: float) -> Target | None:
        if t < first_grid:
            return current
        return plan_at.get(t - t % 60, current)

    def listening_now(service: str, want_khz: list) -> dict:
        if current is not None and _on(current.service, _khz(current), service, want_khz):
            return _res("live", "listening")
        return _res("skip", f"missing it: radio on {_label(current.service, _khz(current)) if current else 'nothing'}")

    def missed(t0: float, t1: float, later_to: float, service: str, want_khz: list, nothing: str,
               need: float) -> dict:
        """Nothing stored for a broadcast whose part that matters is [t0, t1]: why.
        `need`: the fraction of it heard that makes "nothing" a failure."""
        known, tuned, heard, other = _coverage(log, t0, t1, service, want_khz)
        if heard >= need:
            return _res("fail", nothing)
        # Away (elsewhere or not running) for more than it could spare: that is why,
        # even if the radio, once there, was not receiving either.
        if 1.0 - tuned <= 1.0 - need and tuned - heard >= 0.5:
            return _res("fail", "radio not receiving")
        elsewhere = known - tuned
        on_other = bool(other) and elsewhere >= 1.0 - known
        why = f"radio on {other}" if on_other else "app not running"
        if tuned > 0 or (later_to > t1 and _coverage(log, t1, later_to, service, want_khz)[1] > 0):
            return _res("skip" if on_other else "none", "missed the start: " + why)  # got to it, too late
        return _res("skip" if on_other else "none", why)

    rows: list[dict] = []
    rows.append({"kind": "now", "at": now, "service": current.service if current else None,
                 "freqs_khz": _khz(current),
                 "source": _source(decision), "detail": decision.reason if decision else "starting"})

    # ---- what happened: starts, switches, gaps and outages from the listening log
    prev = None
    for r in log:
        if p0 <= r["start"] <= now:
            started = prev is None or r["start"] - prev["end"] > GAP_S
            if started and prev is not None:
                rows.append({"kind": "gap", "at": prev["end"], "past": True, "service": None, "freqs_khz": [],
                             "detail": f"for {_span(r['start'] - prev['end'])}"})
            changed = started or (r["service"], r["freqs"]) != (prev["service"], prev["freqs"])
            if changed:
                rows.append({"kind": "start" if started else "switch", "at": r["start"], "past": True,
                             "service": r["service"], "freqs_khz": r["freqs_khz"],
                             "source": _rule_source(r.get("rule")), "detail": r.get("reason") or ""})
            if not r["receiving"] and (changed or prev["receiving"]) and \
                    (r["end"] - r["start"] >= OUTAGE_S or r.get("open")):
                rows.append({"kind": "outage", "at": r["start"], "past": True, "service": r["service"],
                             "freqs_khz": r["freqs_khz"],
                             "detail": (r.get("detail") or "no samples from the receiver") +
                             (" (still)" if r.get("open") else f" · for {_span(r['end'] - r['start'])}")})
        prev = r

    # ---- future switches
    prev_t, first = current, True
    for t, tgt, source, reason in sim:
        if prev_t is None or tgt.key != prev_t.key:
            detail = reason
            if first and decision is not None and decision.rule == "busy":
                detail += " · after the reception in progress ends"
            rows.append({"kind": "switch", "at": t, "service": tgt.service, "freqs_khz": _khz(tgt),
                         "source": source, "detail": detail})
            prev_t, first = tgt, False

    # ---- the override running out
    ov = scheduler.override
    if ov and now < ov["until"] <= end:
        grid = ov["until"] if ov["until"] % 60 == 0 else ov["until"] - ov["until"] % 60 + 60
        sw = next((r for r in rows if r["kind"] == "switch" and not r.get("past") and r["at"] == grid), None)
        if sw is not None:  # at the override's own end, not the next whole minute
            sw["at"] = ov["until"]
            sw["detail"] = "override ends; " + sw["detail"]
        else:
            stays = plan_at.get(grid) or ov["target"]
            rows.append({"kind": "override_end", "at": ov["until"], "service": stays.service,
                         "freqs_khz": _khz(stays), "source": "override",
                         "detail": "override ends; the schedule keeps the same frequency"})

    # ---- WEFAX products, and images that fit none
    if cfg.MODE != "navtex":
        table = wefax_table if wefax_table is not None else wefax_schedule.load_table()
        st = wefax_schedule.find_station(table, cfg.WEFAX_STATION)
        st_khz = [float(f["khz"]) for f in (st or {}).get("frequencies", []) if f.get("khz")]
        products = sorted(((now - now % DAY) + day * DAY + e["minute"] * 60, e["product"])
                          for e in (st or {}).get("schedule", []) for day in (-2, -1, 0, 1, 2))
        times = [t for t, _ in products]

        def product_of(x: dict) -> float | None:
            """Scheduled time of the product an image (or live reception) is."""
            s0 = float(x.get("started_at") or 0)
            i = bisect.bisect_right(times, s0 + WEFAX_EARLY_S) - 1
            if st and (not x.get("station") or x["station"] == st["id"]) and i >= 0 and s0 - times[i] <= WEFAX_LATE_S:
                return times[i]
            return None

        by_time: dict[float, list] = {}
        loose = []
        for img in past.get("images") or []:
            k = product_of(img)
            if k is None:
                loose.append(img)
            else:
                by_time.setdefault(k, []).append(img)
        pending = {product_of(x) for x in past.get("pending") or []}
        live = {product_of(x) for x in past.get("live") or [] if now - float(x.get("updated_at") or 0) < 60}
        lo = min(p0, now - IN_PROGRESS_S)
        for i, (t, product) in enumerate(products):
            if not lo <= t <= end:
                continue
            if t > now:
                rows.append(_broadcast("wefax", t, product, cfg.WEFAX_STATION, target_at(t), st_khz))
                continue
            nxt = times[i + 1] if i + 1 < len(times) else t + WEFAX_LONGEST_S
            te = min(nxt, t + WEFAX_LONGEST_S)
            r = _broadcast("wefax", t, product, cfg.WEFAX_STATION, None, st_khz)
            r["past"] = True
            if by_time.get(t):
                r["result"] = _image_result(by_time[t])
            elif t in pending:
                r["result"] = _res("ok", "received, processing")
            elif t in live:
                r["result"] = _res("live", "receiving", [{"href": "/", "label": "live view"}])
            elif now < t + min(nxt - t, WEFAX_WAIT_S):  # its start may still come
                r["result"] = listening_now("wefax", st_khz)
            else:
                r["result"] = missed(t, t + min(nxt - t, WEFAX_START_S), min(te, now), "wefax", st_khz,
                                     "nothing received", need=WEFAX_START_HEARD)
            r["freqs_khz"] = _heard_freqs(log, t, te, "wefax", st_khz)
            if not r["freqs_khz"] and r["result"]["status"] == "live":
                r["freqs_khz"] = _khz(current)
            rows.append(r)
        for img in loose:
            if p0 <= img["started_at"] <= now:
                name = img.get("product") if img.get("product") not in (None, "", wefax_schedule.UNKNOWN) else \
                    "Fax not in the schedule"
                rows.append({"kind": "broadcast", "at": float(img["started_at"]), "past": True, "service": "wefax",
                             "what": name, "station": img.get("station") or "",
                             "detail": "" if img.get("station") in (None, "", cfg.WEFAX_STATION) else
                             f"station {img['station']}",
                             "freqs_khz": [round(img["freq_hz"] / 1000, 3)] if img.get("freq_hz") else [],
                             "result": _image_result([img])})

    # ---- NAVTEX slots of the followed stations, and messages heard outside them
    if cfg.MODE != "wefax":
        copies = list(past.get("copies") or [])
        used: set[int] = set()
        frags = past.get("fragments") or []
        slots = scheduler.navtex_slots()
        busy_navtex = decision is not None and decision.rule == "busy" and \
            current is not None and current.service == "navtex"
        slot_times = sorted((now - now % DAY) + day * DAY + m * 60
                            for s in slots.values() for m in s["starts"] for day in (-2, -1, 0, 1, 2))
        for b1, s in slots.items():
            want = [float(s.get("freq_khz") or 518.0)]
            dur = s["duration"] * 60
            for m in s["starts"]:
                for day in (-2, -1, 0, 1, 2):
                    t = (now - now % DAY) + day * DAY + m * 60
                    if not (min(p0, now - dur) < t <= end):
                        continue
                    r = _broadcast("navtex", t, f"{b1} · {s['name']}", b1, target_at(t) if t > now else None, want)
                    r["detail"] = f"{s['duration']} min slot" + ("" if s["verified"] else " (unverified times)")
                    r["verified"] = bool(s["verified"])
                    if t <= now:
                        r["past"] = True
                        mine = [i for i, c in enumerate(copies) if i not in used and c.get("b1") == b1
                                and t - 60 <= c["heard_at"] <= t + dur + NAVTEX_LATE_S]
                        used.update(mine)
                        mine_f = [f for f in frags if t - 60 <= f["heard_at"] <= t + dur + NAVTEX_LATE_S
                                  and (not f.get("freq_hz") or abs(f["freq_hz"] / 1000 - want[0]) <= 1.0)]
                        # a message still coming in after the slot, unless the next slot has begun
                        overrun = busy_navtex and now < t + dur + NAVTEX_LATE_S and \
                            not any(t < x <= now for x in slot_times)
                        if mine:
                            r["result"] = _navtex_result([copies[i] for i in mine], b1, t - 60)
                            if now < t + dur:
                                r["result"]["text"] += " so far"
                        elif now < t + dur:
                            r["result"] = listening_now("navtex", want)
                            if busy_navtex and r["result"]["status"] == "live":
                                r["result"]["text"] = "receiving"
                        elif overrun:
                            r["result"] = _res("live", "receiving")
                        elif mine_f:
                            r["result"] = _res("partial", f"{len(mine_f)} fragment{'s' if len(mine_f) != 1 else ''}"
                                               " only: no message header decoded",
                                               [{"href": "/navtex?fragments=1", "label": "fragments"}])
                        else:
                            r["result"] = missed(t, t + dur, t + dur, "navtex", want, "nothing heard", need=0.1)
                            heard = _coverage(log, t, t + dur, "navtex", want)[2]
                            if r["result"]["status"] == "fail" and r["result"]["text"] == "nothing heard" \
                                    and heard < 0.9:
                                r["result"]["text"] += f" (on it {heard * dur / 60:.0f} of {s['duration']} min)"
                        r["freqs_khz"] = _heard_freqs(log, t, t + dur, "navtex", want) or \
                            (want if r["result"]["status"] == "live" else [])
                    rows.append(r)
        followed = scheduler.navtex_slots()
        runs: dict[str, list] = {}
        for i, c in enumerate(copies):
            if i in used or not p0 <= c["heard_at"] <= now:
                continue
            run = runs.get(c["b1"])
            if run and c["heard_at"] - run[-1]["heard_at"] <= NAVTEX_RUN_GAP_S:
                run.append(c)
                continue
            if run:
                rows.append(_loose_navtex(run, followed))
            runs[c["b1"]] = [c]
        for run in runs.values():
            rows.append(_loose_navtex(run, followed))

    order = {"gap": 0, "start": 1, "switch": 2, "outage": 3, "override_end": 4, "broadcast": 5, "now": 6}
    rows.sort(key=lambda r: (r["at"], order[r["kind"]], r.get("what", "")))
    return rows[:MAX_ROWS]


def _broadcast(service: str, t: float, what: str, station: str, planned: Target | None, want_khz: list) -> dict:
    heard = planned is not None and _on(planned.service, _khz(planned), service, want_khz)
    r = {"kind": "broadcast", "at": t, "service": service, "what": what, "station": station,
         "listening": heard, "freqs_khz": _khz(planned) if heard else [],
         "radio_on": planned.service if planned is not None and not heard else None}
    if planned is not None and not heard:
        r["result"] = _res("skip", f"will be missed: radio on {_label(planned.service, _khz(planned))}")
    return r


def _coverage(log: list, t0: float, t1: float, service: str, want_khz: list) -> tuple:
    """Fractions of [t0, t1] the log covers at all, on the broadcast, and on it
    receiving; and the other plan most of the rest was on."""
    known = tuned = heard = 0.0
    other: dict[str, float] = {}
    for r in log:
        a, b = max(t0, r["start"]), min(t1, r["end"])
        if b <= a:
            continue
        known += b - a
        if _on(r["service"], r["freqs_khz"], service, want_khz):
            tuned += b - a
            heard += (b - a) if r["receiving"] else 0.0
        else:
            lab = _label(r["service"], r["freqs_khz"])
            other[lab] = other.get(lab, 0.0) + b - a
    span = max(1.0, t1 - t0)
    return known / span, tuned / span, heard / span, (max(other, key=other.get) if other else None)


def _heard_freqs(log: list, t0: float, t1: float, service: str, want_khz: list) -> list:
    """Frequencies the radio received the broadcast on, if it did at all."""
    for r in log:
        if r["start"] < t1 and r["end"] > t0 and r["receiving"] and \
                _on(r["service"], r["freqs_khz"], service, want_khz):
            return r["freqs_khz"]
    return []


def _image_result(imgs: list) -> dict:
    imgs = sorted(imgs, key=lambda i: i["started_at"])
    good = [i for i in imgs if not i.get("partial")]
    best = max(imgs, key=lambda i: (not i.get("partial"), i.get("quality") or 0))
    text = "received" if good else f"partial ({best.get('end_reason') or 'incomplete'})"
    if best.get("quality") is not None:
        text += f" · quality {float(best['quality']):.0f}"
    links = [{"href": f"/image/{i['id']}", "label": "image" if len(imgs) == 1 else f"image {n + 1}"}
             for n, i in enumerate(imgs[:MAX_LINKS])]
    return _res("ok" if good else "partial", text, links)


def _navtex_result(copies: list, b1: str, since: float) -> dict:
    mids: dict[int, dict] = {}
    for c in copies:
        mids.setdefault(c["message_id"], c)
    n = len(mids)
    new = sum(1 for c in mids.values() if (c.get("first_heard") or 0) >= since)
    complete = any(c.get("complete") for c in copies)
    text = f"{n} message{'s' if n != 1 else ''}" + (f", {new} new" if new else ", all repeats")
    if not complete:
        text += " (incomplete)"
    links = [{"href": f"/navtex/{mid}", "label": f"{c.get('b1', '')}{c.get('b2', '')}{c.get('serial', '')}"}
             for mid, c in list(mids.items())[:MAX_LINKS]]
    if n > MAX_LINKS:
        links.append({"href": f"/navtex?station={b1}", "label": f"all {b1}"})
    return _res("ok" if complete else "partial", text, links)


def _loose_navtex(run: list, followed: dict) -> dict:
    b1 = run[0]["b1"]
    st = navtex_stations.station_info(b1)
    name = followed.get(b1, {}).get("name") or (st["name"] if st else f"Station {b1}")
    fk = sorted({round(c["freq_hz"] / 1000, 3) for c in run if c.get("freq_hz")})
    return {"kind": "broadcast", "at": float(run[0]["heard_at"]), "past": True, "service": "navtex",
            "what": f"{b1} · {name}", "station": b1, "verified": True, "freqs_khz": fk,
            "detail": "heard outside its slot times" if b1 in followed else "station not followed",
            "result": _navtex_result(run, b1, run[0]["heard_at"] - 60)}


def _rule_source(rule: str | None) -> str:
    return {"override": "override", "busy": "busy", "fallback": "fallback"}.get(rule or "", "automatic")


def _source(decision) -> str:
    if decision is None:
        return "automatic"
    return _rule_source(decision.rule)
