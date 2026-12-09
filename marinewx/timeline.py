"""The Status page's timeline: when the radio changes frequency and what for.

One list in time order of
* "now": what the radio is on and why;
* "switch": a predicted change of plan, automatic (schedule rules) or
  override, with the rule's reason;
* "override_end": an override running out without changing frequency;
* "broadcast": a WEFAX product from the station's published schedule, or a
  followed NAVTEX station's slot, marked as heard or missed by the plan in
  force at that time.

Switches come from Scheduler.simulate(), so they follow the same rules as the
live decision. A busy hold (a fax or message still being received) can delay
a switch; that can't be predicted and is noted on the first switch.
"""

from __future__ import annotations

from .plan import Target
from .wefax import schedule as wefax_schedule

DAY = 86400.0
MAX_ROWS = 250
IN_PROGRESS_S = 180.0  # a product that started this recently is still listed


def _khz(target: Target | None) -> list[float]:
    return [round(f / 1000, 3) for f in target.freqs_hz] if target else []


def build(scheduler, current: Target | None, decision, now: float, hours: float,
          wefax_table: dict | None = None) -> list[dict]:
    cfg = scheduler.cfg
    minutes = max(1, int(hours * 60))
    end = now + minutes * 60
    sim = scheduler.simulate(minutes)
    plan_at = {t: tgt for t, tgt, _s, _r in sim}
    first_grid = sim[0][0] if sim else now

    def target_at(t: float) -> Target | None:
        if t < first_grid:
            return current
        return plan_at.get(t - t % 60, current)

    rows: list[dict] = []
    rows.append({"kind": "now", "at": now, "service": current.service if current else None,
                 "freqs_khz": _khz(current),
                 "source": _source(decision), "detail": decision.reason if decision else "starting"})

    # ---- switches
    prev, first = current, True
    for t, tgt, source, reason in sim:
        if prev is None or tgt.key != prev.key:
            detail = reason
            if first and decision is not None and decision.rule == "busy":
                detail += " · after the reception in progress ends"
            rows.append({"kind": "switch", "at": t, "service": tgt.service, "freqs_khz": _khz(tgt),
                         "source": source, "detail": detail})
            prev, first = tgt, False

    # ---- the override running out
    ov = scheduler.override
    if ov and now < ov["until"] <= end:
        grid = ov["until"] if ov["until"] % 60 == 0 else ov["until"] - ov["until"] % 60 + 60
        sw = next((r for r in rows if r["kind"] == "switch" and r["at"] == grid), None)
        if sw is not None:  # at the override's own end, not the next whole minute
            sw["at"] = ov["until"]
            sw["detail"] = "override ends; " + sw["detail"]
        else:
            stays = plan_at.get(grid) or ov["target"]
            rows.append({"kind": "override_end", "at": ov["until"], "service": stays.service,
                         "freqs_khz": _khz(stays), "source": "override",
                         "detail": "override ends; the schedule keeps the same frequency"})

    # ---- WEFAX products
    if cfg.MODE != "navtex":
        table = wefax_table if wefax_table is not None else wefax_schedule.load_table()
        st = wefax_schedule.find_station(table, cfg.WEFAX_STATION)
        for e in (st or {}).get("schedule", []):
            for day in (-1, 0, 1, 2):
                t = (now - now % DAY) + day * DAY + e["minute"] * 60
                if now - IN_PROGRESS_S <= t <= end:
                    rows.append(_broadcast("wefax", t, e["product"], cfg.WEFAX_STATION, target_at(t)))

    # ---- NAVTEX slots of the followed stations
    if cfg.MODE != "wefax":
        for b1, s in scheduler.navtex_slots().items():
            for m in s["starts"]:
                for day in (-1, 0, 1, 2):
                    t = (now - now % DAY) + day * DAY + m * 60
                    if now - s["duration"] * 60 < t <= end:
                        r = _broadcast("navtex", t, f"{b1} · {s['name']}", b1, target_at(t))
                        r["detail"] = f"{s['duration']} min slot" + ("" if s["verified"] else " (unverified times)")
                        r["verified"] = bool(s["verified"])
                        rows.append(r)

    order = {"now": 0, "switch": 1, "override_end": 2, "broadcast": 3}
    rows.sort(key=lambda r: (r["kind"] != "now", r["at"], order[r["kind"]], r.get("what", "")))
    return rows[:MAX_ROWS]


def _broadcast(service: str, t: float, what: str, station: str, planned: Target | None) -> dict:
    heard = planned is not None and planned.service == service
    return {"kind": "broadcast", "at": t, "service": service, "what": what, "station": station,
            "listening": heard, "freqs_khz": _khz(planned) if heard else [],
            "radio_on": planned.service if planned is not None and not heard else None}


def _source(decision) -> str:
    if decision is None:
        return "automatic"
    return {"override": "override", "busy": "busy", "fallback": "fallback"}.get(decision.rule, "automatic")
