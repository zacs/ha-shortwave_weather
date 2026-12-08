"""WEFAX test-signal generator: any grayscale image -> complex baseband.

The baseband is centred on the station's *assigned* frequency: black is −400 Hz
and white +400 Hz. The broadcast is: start tone, phasing, image lines, stop
tone, then black.
Impairments: noise (SNR in a 2.5 kHz bandwidth), carrier offset, clock error,
fades and dropouts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

DEV_HZ = 400.0
START_TONE_HZ = {576: 300.0, 288: 675.0}
STOP_TONE_HZ = 450.0


def line_width(ioc: int) -> int:
    return int(round(ioc * math.pi))


@dataclass
class WefaxSignalSpec:
    fs: float = 4800.0
    lpm: int = 120
    ioc: int = 576
    start_s: float = 5.0
    phasing_s: float = 30.0
    stop_s: float = 5.0
    black_after_s: float = 10.0
    lead_s: float = 2.0  # quiet carrier-less noise before the broadcast
    phasing_white_pulse: bool = True  # pulse polarity (decoder must not assume it)
    pulse_frac: float = 0.05
    carrier_offset_hz: float = 0.0
    clock_ppm: float = 0.0  # transmitter line rate error relative to the receiver clock
    snr_db: float | None = None  # None = noiseless
    fades: list = field(default_factory=list)  # [(start_s, dur_s, depth_db)]
    dropouts: list = field(default_factory=list)  # [(start_s, dur_s)] carrier gone
    omit_stop: bool = False
    seed: int = 1
    tone_shift_hz: float = 0.0  # frequency of the whole baseband (for wideband tests)


def _resample_line(img: np.ndarray, width: int) -> np.ndarray:
    """Resample image rows to `width` pixels (linear)."""
    h, w = img.shape
    if w == width:
        return img.astype(np.float64)
    xs = np.linspace(0, w - 1, width)
    x0 = np.floor(xs).astype(int)
    x1 = np.minimum(x0 + 1, w - 1)
    t = xs - x0
    im = img.astype(np.float64)
    return im[:, x0] * (1 - t) + im[:, x1] * t


def deviation(img: np.ndarray, spec: WefaxSignalSpec) -> tuple[np.ndarray, dict]:
    """Instantaneous deviation in Hz per sample (NaN = no carrier), and info."""
    fs = spec.fs
    W = line_width(spec.ioc)
    rows = _resample_line(np.asarray(img), W)  # H×W float 0..255
    H = rows.shape[0]
    line_s = 60.0 / spec.lpm * (1.0 + spec.clock_ppm * 1e-6)
    segs: list[np.ndarray] = []  # instantaneous deviation in Hz, per sample
    marks: dict[str, float] = {}

    def add(dev: np.ndarray) -> None:
        segs.append(dev)

    def seconds_so_far() -> float:
        return sum(len(s) for s in segs) / fs

    lead = int(spec.lead_s * fs)
    add(np.full(lead, np.nan))  # NaN marks "no carrier"
    marks["start_tone"] = seconds_so_far()
    n = int(spec.start_s * fs)
    t = np.arange(n) / fs
    ft = START_TONE_HZ[spec.ioc]
    add(np.where(np.sin(2 * math.pi * ft * t) >= 0, DEV_HZ, -DEV_HZ))

    def pixels_to_dev(row_vals: np.ndarray, n_lines: int, t0_s: float) -> np.ndarray:
        """Map consecutive lines of pixel values to per-sample deviation."""
        start = int(round(t0_s * fs))
        end = int(round((t0_s + n_lines * line_s) * fs))
        idx = np.arange(start, end)
        pos = (idx / fs - t0_s) / line_s  # line coordinate
        li = np.minimum(np.floor(pos).astype(int), n_lines - 1)
        px = np.minimum(((pos - np.floor(pos)) * W).astype(int), W - 1)
        g = row_vals[li, px]
        return -DEV_HZ + (2 * DEV_HZ) * g / 255.0

    marks["phasing"] = seconds_so_far()
    n_ph = max(1, int(round(spec.phasing_s / line_s)))
    pulse_w = max(1, int(round(spec.pulse_frac * W)))
    hi, lo = (255.0, 0.0) if spec.phasing_white_pulse else (0.0, 255.0)
    ph = np.full((n_ph, W), lo)
    ph[:, :pulse_w] = hi
    add(pixels_to_dev(ph, n_ph, seconds_so_far()))
    # Keep the phasing/image boundary exactly on the line grid.
    marks["image"] = marks["phasing"] + n_ph * line_s
    segs[-1] = segs[-1][: int(round(marks["image"] * fs)) - sum(len(s) for s in segs[:-1])]
    add(pixels_to_dev(rows, H, marks["image"]))
    marks["image_end"] = marks["image"] + H * line_s
    if not spec.omit_stop:
        marks["stop_tone"] = seconds_so_far()
        n = int(spec.stop_s * fs)
        t = np.arange(n) / fs
        add(np.where(np.sin(2 * math.pi * STOP_TONE_HZ * t) >= 0, DEV_HZ, -DEV_HZ))
        add(np.full(int(spec.black_after_s * fs), -DEV_HZ))
    add(np.full(int(1.0 * fs), np.nan))
    info = dict(marks=marks, width=W, height=H, line_s=line_s, n_phasing=n_ph, fs=fs)
    return np.concatenate(segs), info


def encode(img: np.ndarray, spec: WefaxSignalSpec) -> tuple[np.ndarray, dict]:
    """Return (complex64 samples, info) for one broadcast of `img` (H×W uint8)."""
    fs = spec.fs
    dev, info = deviation(img, spec)
    carrier = ~np.isnan(dev)
    dev = np.where(carrier, dev, 0.0)
    f_inst = dev + spec.carrier_offset_hz + spec.tone_shift_hz
    phase = 2 * math.pi * np.cumsum(f_inst) / fs
    amp = carrier.astype(np.float64)
    tt = np.arange(len(dev)) / fs
    for (s0, d, depth_db) in spec.fades:
        m = (tt >= s0) & (tt < s0 + d)
        # smooth dip down to -depth_db and back
        x = (tt[m] - s0) / d
        amp[m] *= 10 ** (-depth_db / 20 * np.sin(math.pi * x))
    for (s0, d) in spec.dropouts:
        amp[(tt >= s0) & (tt < s0 + d)] = 0.0
    x = (amp * np.exp(1j * phase)).astype(np.complex64)
    if spec.snr_db is not None:
        rng = np.random.default_rng(spec.seed)
        sigma2 = (10 ** (-spec.snr_db / 10)) * fs / 2500.0
        noise = (rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x))) * math.sqrt(sigma2 / 2)
        x = (x + noise).astype(np.complex64)
    return x, info


def noise(seconds: float, fs: float, seed: int = 7, power: float = 1.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * fs)
    return ((rng.standard_normal(n) + 1j * rng.standard_normal(n)) * math.sqrt(power / 2)).astype(np.complex64)


def test_chart(width: int = 1810, height: int = 300, seed: int = 3) -> np.ndarray:
    """A synthetic 'weather chart': grid, coast-like curves, text-like blocks."""
    rng = np.random.default_rng(seed)
    img = np.full((height, width), 235, dtype=np.uint8)
    img[:, ::90] = 20
    img[::40, :] = 20
    yy, xx = np.mgrid[0:height, 0:width]
    for k in range(4):
        c = height * (0.2 + 0.2 * k) + 25 * np.sin(xx / (60 + 25 * k) + k)
        img[np.abs(yy - c) < 2] = 0
    for _ in range(40):
        y = rng.integers(0, height - 12)
        x = rng.integers(0, width - 120)
        img[y:y + 8, x:x + rng.integers(20, 110)] = rng.integers(0, 120)
    # a gradient bar to check grey levels
    img[height - 30:height - 10, 100:1100] = np.linspace(0, 255, 1000).astype(np.uint8)
    return img
