"""Which service and frequencies the radio should be on, and why.

Rules, evaluated every second (see docs/DESIGN.md):
0. manual override (respects the busy hold unless forced);
1. busy hold while the current plan is mid-reception, with hard caps;
2. a NAVTEX station slot ± margin -> NAVTEX;
3. the WEFAX plan (schedule window or fixed frequencies);
4. PRIORITY settles conflicts and idle time; MODE removes a service.
"""

from __future__ import annotations

from dataclasses import dataclass

from .clock import Clock, minute_of_day
from .navtex import stations as navtex_stations
from .plan import Target
from .wefax import schedule as wefax_schedule


@dataclass
class Decision:
    target: Target
    reason: str
    rule: str  # override | busy | navtex_slot | wefax | priority | only


@dataclass
class Busy:
    service: str
    since_mono: float  # monotonic time reception started


def _in_window(m: int, start: int, end: int) -> bool:
    """Minute-of-day window [start, end), wrapping midnight."""
    if start == end:
        return True
    return start <= m < end if start < end else (m >= start or m < end)


class Scheduler:
    def __init__(self, cfg, clock: Clock | None = None, wefax_table: dict | None = None) -> None:
        self.cfg = cfg
        self.clock = clock or Clock()
        self.wefax_table = wefax_table
        self.override: dict | None = None
        self.failed: dict[tuple, float] = {}  # target key -> monotonic time until which it is skipped

    # ------------------------------------------------------------ inputs
    def set_config(self, cfg) -> None:
        self.cfg = cfg

    def set_override(self, service: str, freqs_khz: list[float] | None, minutes: float, force: bool = False) -> None:
        if service not in ("wefax", "navtex"):
            raise ValueError("service must be wefax or navtex")
        if not freqs_khz:
            freqs_khz = self.cfg.WEFAX_FREQS_KHZ if service == "wefax" else self.cfg.NAVTEX_FREQS_KHZ
        minutes = max(1.0, min(float(minutes), 24 * 60.0))
        self.override = {"target": Target(service, tuple(float(f) * 1000 for f in freqs_khz)),
                         "until": self.clock.time() + minutes * 60, "force": bool(force)}

    def clear_override(self) -> None:
        self.override = None

    def mark_failed(self, target: Target, backoff_s: float) -> None:
        self.failed[target.key] = self.clock.monotonic() + backoff_s

    # ------------------------------------------------------------ rules 2-4
    def navtex_slots(self) -> dict:
        return navtex_stations.slots_for(self.cfg.NAVTEX_STATIONS, self.cfg.NAVTEX_SLOTS)

    def _slot_now(self, m: int):
        margin = self.cfg.NAVTEX_MARGIN_MIN
        for b1, s in self.navtex_slots().items():
            for st in s["starts"]:
                if _in_window(m, (st - margin) % 1440, (st + s["duration"] + margin) % 1440):
                    return b1, s, st
        return None

    def _navtex_target(self) -> Target:
        return Target("navtex", tuple(f * 1000 for f in self.cfg.NAVTEX_FREQS_KHZ))

    def _wefax_target(self, m: int) -> tuple[Target, str, bool]:
        """(target, reason, from_schedule_window)."""
        for w in self.cfg.WEFAX_SCHEDULE:
            if _in_window(m, w["start"], w["end"]):
                return (Target("wefax", tuple(f * 1000 for f in w["freqs_khz"])),
                        f"WEFAX schedule window {w['start'] // 60:02d}{w['start'] % 60:02d}-"
                        f"{w['end'] // 60:02d}{w['end'] % 60:02d}", True)
        return Target("wefax", tuple(f * 1000 for f in self.cfg.WEFAX_FREQS_KHZ)), "WEFAX fixed frequency", False

    def _wefax_airing(self, m: int, target: Target) -> bool:
        """True if the bundled schedule says a product is on air (or none is known)."""
        table = self.wefax_table if self.wefax_table is not None else wefax_schedule.load_table()
        st = wefax_schedule.find_station(table, self.cfg.WEFAX_STATION, target.freqs_hz[0] / 1000)
        if st is None or not st.get("schedule"):
            return True
        for e in st["schedule"]:
            d = (m - e["minute"]) % 1440
            if d <= 12 or d >= 1439:  # from a minute before a product until ~12 min into it
                return True
        return False

    def plan_for(self, m: int) -> Decision:
        """Rules 2-4 for minute-of-day m (no override, no busy hold)."""
        mode = self.cfg.MODE
        if mode == "navtex":
            return Decision(self._navtex_target(), "MODE=navtex", "only")
        wefax, wreason, in_window = self._wefax_target(m)
        if mode == "wefax":
            return Decision(wefax, wreason + " (MODE=wefax)", "only")
        slot = self._slot_now(m)
        if slot:
            b1, s, st = slot
            sreason = (f"NAVTEX slot {b1} ({s['name']}) {st // 60:02d}{st % 60:02d}+{s['duration']}m"
                       + ("" if s["verified"] else " [unverified slot]"))
            if self.cfg.PRIORITY == "wefax" and self._wefax_airing(m, wefax):
                return Decision(wefax, wreason + f"; PRIORITY=wefax over {sreason}", "priority")
            return Decision(self._navtex_target(), sreason, "navtex_slot")
        if self.cfg.WEFAX_SCHEDULE and not in_window:
            if self.cfg.PRIORITY == "navtex":
                return Decision(self._navtex_target(), "outside WEFAX windows; PRIORITY=navtex", "priority")
            return Decision(wefax, "outside WEFAX windows; PRIORITY=wefax: fixed frequency", "priority")
        return Decision(wefax, wreason, "wefax")

    # ------------------------------------------------------------ main
    def decide(self, current: Target | None, busy: Busy | None) -> Decision:
        now = self.clock.time()
        mono = self.clock.monotonic()
        m = minute_of_day(now)
        if self.override and now >= self.override["until"]:
            self.override = None
        forced = bool(self.override and self.override["force"])
        if busy is not None and current is not None and busy.service == current.service and not forced:
            cap_min = self.cfg.MAX_IMAGE_MINUTES if busy.service == "wefax" else self.cfg.NAVTEX_HOLD_MAX_MIN
            held = (mono - busy.since_mono) / 60
            if held < cap_min:
                what = "fax image" if busy.service == "wefax" else "NAVTEX message"
                return Decision(current, f"busy: receiving {what} ({held:.1f} of max {cap_min} min)", "busy")
        if self.override:
            t = self.override["target"]
            left = (self.override["until"] - now) / 60
            return Decision(t, f"manual override ({left:.0f} min left)" + (", forced" if forced else ""),
                            "override")
        d = self.plan_for(m)
        until = self.failed.get(d.target.key)
        if until is not None:
            if mono < until:
                other = (self._navtex_target() if d.target.service == "wefax" else self._wefax_target(m)[0])
                if self.cfg.MODE == "both" and self.failed.get(other.key, 0) <= mono:
                    return Decision(other, f"{d.target.describe()} failed recently; using {other.service}",
                                    "fallback")
            else:
                del self.failed[d.target.key]
        return d

    def target_at(self, t: float) -> tuple[Target, str, str]:
        """(target, source, reason) that rules 0 and 2-4 give at UTC time t.

        source is "override" or "automatic". Busy holds and failure
        fallbacks depend on what happens on air, so they are not predicted."""
        ov = self.override
        if ov and t < ov["until"]:
            return ov["target"], "override", "manual override" + (", forced" if ov["force"] else "")
        d = self.plan_for(minute_of_day(t))
        return d.target, "automatic", d.reason

    def simulate(self, minutes: int) -> list[tuple[float, Target, str, str]]:
        """target_at() for each whole minute from the next one, `minutes` ahead."""
        now = self.clock.time()
        start = now - now % 60
        return [(start + 60 * k, *self.target_at(start + 60 * k)) for k in range(1, minutes + 1)]

    def next_switch(self, current: Target | None, horizon_min: int = 24 * 60) -> dict | None:
        """First minute (UTC) at which rules 0 and 2-4 would choose another target."""
        for t, tgt, _source, reason in self.simulate(horizon_min):
            if current is None or tgt.key != current.key:
                return {"at": t, "target": tgt.describe(), "reason": reason}
        return None
