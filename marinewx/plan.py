"""Tuning plans: a centre frequency, a sample rate and the channels it covers."""

from __future__ import annotations

from dataclasses import dataclass, field

HALF_BW_HZ = {"wefax": 3000.0, "navtex": 1000.0}
DC_GUARD_HZ = 3000.0


@dataclass(frozen=True)
class Target:
    """What the scheduler wants: a service and its frequencies (assigned, Hz)."""
    service: str  # "wefax" | "navtex"
    freqs_hz: tuple

    @property
    def key(self) -> tuple:
        return (self.service, self.freqs_hz)

    def describe(self) -> str:
        return f"{self.service.upper()} " + ", ".join(f"{f / 1000:g} kHz" for f in self.freqs_hz)


@dataclass(frozen=True)
class Plan:
    service: str
    center_hz: float
    sample_rate: float
    channels_hz: tuple  # assigned frequencies decoded in parallel
    dropped_hz: tuple = field(default=())  # configured but outside the usable bandwidth

    def offset_of(self, f_hz: float) -> float:
        return f_hz - self.center_hz

    def to_dict(self) -> dict:
        return {"service": self.service, "center_hz": self.center_hz, "sample_rate": self.sample_rate,
                "channels_hz": list(self.channels_hz), "dropped_hz": list(self.dropped_hz)}


def _center_for(freqs: list[float], rate: float, usable_frac: float, offset: float, half_bw: float):
    lo, hi = min(freqs), max(freqs)
    mid = (lo + hi) / 2
    limit = usable_frac * rate / 2
    off = abs(offset) if offset else DC_GUARD_HZ * 2
    cands = [mid - offset if offset else mid]
    for k in (1, 2, 3, 4):
        cands += [mid - k * off, mid + k * off]
    for c in cands:
        if all(abs(f - c) >= DC_GUARD_HZ for f in freqs) and max(abs(f - c) for f in freqs) + half_bw <= limit:
            return c
    return None


def pack(service: str, freqs_hz, rates, usable_frac: float = 0.8, tune_offset_hz: float = 10000.0) -> Plan:
    """Lowest firmware rate whose usable bandwidth covers the channels.

    Frequencies are taken in the configured order; one that cannot fit with
    those already chosen, even at the highest rate, is dropped (and reported).
    """
    rates = sorted(float(r) for r in rates)
    if not rates:
        raise ValueError("no sample rates available")
    half_bw = HALF_BW_HZ.get(service, 3000.0)
    chosen: list[float] = []
    dropped: list[float] = []
    for f in dict.fromkeys(float(x) for x in freqs_hz):
        if _center_for(chosen + [f], rates[-1], usable_frac, tune_offset_hz, half_bw) is not None:
            chosen.append(f)
        else:
            dropped.append(f)
    if not chosen:
        raise ValueError("no frequency fits")
    for r in rates:
        c = _center_for(chosen, r, usable_frac, tune_offset_hz, half_bw)
        if c is not None:
            return Plan(service, round(c), r, tuple(chosen), tuple(dropped))
    raise AssertionError("unreachable")
