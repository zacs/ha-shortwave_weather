"""NAVTEX test-signal generator: text -> SITOR-B FEC -> 100 Bd FSK baseband.

Each character is sent in a DX slot and again in the RX slot five slots
(35 bits) later. A phasing period (DX: phasing signal 2, RX: phasing signal 1)
precedes each message, and idle alpha ends the emission. Bit 1 is the upper
tone (+85 Hz) unless `invert` is set.
Impairments: noise (SNR in a 500 Hz bandwidth), carrier offset, bit-rate error,
fades, dropouts, a fractional start delay.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from . import ccir476 as C

BAUD = 100.0
SHIFT_HZ = 170.0


def message_text(b1: str, b2: str, serial: int, body: str) -> str:
    return f"ZCZC {b1}{b2}{serial:02d}\n{body}\nNNNN\n"


def fec_slots(codes: list[int], phasing_s: float = 10.0, end_s: float = 2.0) -> list[int]:
    """Interleave characters into DX/RX slots (DX first in each pair)."""
    pair_s = 2 * 7 / BAUD  # one DX + one RX slot = 140 ms
    p0 = int(round(phasing_s / pair_s))
    p_end = int(round(end_s / pair_s)) + 2
    dx = [C.RQ] * p0 + list(codes) + [C.ALPHA] * p_end
    slots: list[int] = []
    for p in range(len(dx)):
        slots.append(dx[p])
        slots.append(dx[p - 2] if p - 2 >= p0 else C.ALPHA)
    return slots


def slots_to_bits(slots: list[int]) -> np.ndarray:
    return np.array([b for s in slots for b in C.bits_of(s)], dtype=np.int8)


def transmission_bits(messages: list[str], phasing_s: float = 10.0, end_s: float = 2.0) -> np.ndarray:
    """Several messages, each with its own phasing, one after another."""
    parts = [slots_to_bits(fec_slots(C.text_to_codes(m), phasing_s, end_s)) for m in messages]
    return np.concatenate(parts) if parts else np.zeros(0, dtype=np.int8)


@dataclass
class NavtexSignalSpec:
    fs: float = 1000.0
    carrier_offset_hz: float = 0.0
    baud_ppm: float = 0.0
    snr_db: float | None = None  # in a 500 Hz bandwidth; None = noiseless
    invert: bool = False
    lead_s: float = 1.0  # noise before the signal
    tail_s: float = 1.0
    start_frac: float = 0.37  # fractional-bit start delay
    fades: list = field(default_factory=list)  # [(start_s, dur_s, depth_db)]
    dropouts: list = field(default_factory=list)  # [(start_s, dur_s)]
    seed: int = 1


def modulate(bits: np.ndarray, spec: NavtexSignalSpec) -> tuple[np.ndarray, dict]:
    fs = spec.fs
    bit_s = 1.0 / (BAUD * (1 + spec.baud_ppm * 1e-6))
    t0 = spec.lead_s + spec.start_frac * bit_s
    n_total = int((t0 + len(bits) * bit_s + spec.tail_s) * fs)
    t = np.arange(n_total) / fs
    k = np.floor((t - t0) / bit_s).astype(np.int64)
    on = (k >= 0) & (k < len(bits))
    b = np.where(on, bits[np.clip(k, 0, len(bits) - 1)], 0)
    sign = np.where(b == 1, 1.0, -1.0)
    if spec.invert:
        sign = -sign
    f_inst = np.where(on, sign * SHIFT_HZ / 2, 0.0) + spec.carrier_offset_hz
    phase = 2 * math.pi * np.cumsum(f_inst) / fs
    amp = on.astype(np.float64)
    for (s0, d, depth_db) in spec.fades:
        m = (t >= s0) & (t < s0 + d)
        amp[m] *= 10 ** (-depth_db / 20 * np.sin(math.pi * (t[m] - s0) / d))
    for (s0, d) in spec.dropouts:
        amp[(t >= s0) & (t < s0 + d)] = 0.0
    x = amp * np.exp(1j * phase)
    if spec.snr_db is not None:
        rng = np.random.default_rng(spec.seed)
        sigma2 = 10 ** (-spec.snr_db / 10) * fs / 500.0
        x = x + (rng.standard_normal(n_total) + 1j * rng.standard_normal(n_total)) * math.sqrt(sigma2 / 2)
    info = {"t_bits_start": t0, "bit_s": bit_s, "n_bits": len(bits), "duration_s": n_total / fs}
    return x.astype(np.complex64), info


def noise(seconds: float, fs: float, seed: int = 7, power: float = 1.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * fs)
    return ((rng.standard_normal(n) + 1j * rng.standard_normal(n)) * math.sqrt(power / 2)).astype(np.complex64)


SAMPLE_BODIES = [
    "080600 UTC DEC 26\nNOAA COASTAL WATERS FORECAST\nCAPE FLATTERY TO JAMES ISLAND OUT 10 NM\n"
    "SMALL CRAFT ADVISORY IN EFFECT THROUGH THIS EVENING\nTODAY: S WIND 15 TO 25 KT. SEAS 8 FT AT 12 SECONDS.\n"
    "TONIGHT: SW WIND 10 TO 20 KT. SEAS 9 FT. RAIN.",
    "NAVAREA XII 1234/26\nWASHINGTON COAST.\nLIGHTED BUOY 2W 46-12.5N 124-05.3W OFF STATION.\nCANCEL THIS MSG 101200Z DEC 26.",
    "PAN PAN\nUSCG SECTOR COLUMBIA RIVER REPORTS OVERDUE VESSEL\nIN VICINITY 46-30N 124-45W. VESSELS IN AREA\n"
    "KEEP A SHARP LOOKOUT AND REPORT TO USCG.",
]
