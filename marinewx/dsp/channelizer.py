"""Phase-continuous mixer and multistage polyphase decimation, chunk-safe.

Every block keeps its own state, so feeding a signal in arbitrary chunks gives
exactly the same output as feeding it in one piece (tested).
"""

from __future__ import annotations

import math
from functools import lru_cache

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from scipy import signal as sps


def design_lowpass(fs: float, pass_hz: float, stop_hz: float, atten_db: float = 70.0) -> np.ndarray:
    """Kaiser-window FIR low-pass (odd length, unity DC gain)."""
    stop_hz = min(stop_hz, fs / 2 * 0.999)
    width = max(stop_hz - pass_hz, fs * 1e-4)
    numtaps, beta = sps.kaiserord(atten_db, width / (0.5 * fs))
    numtaps = max(int(numtaps) | 1, 5)
    cutoff = (pass_hz + stop_hz) / 2
    taps = sps.firwin(numtaps, cutoff, window=("kaiser", beta), fs=fs)
    return (taps / taps.sum()).astype(np.float32)


class FirDecimator:
    """Stateful FIR filter + decimate-by-M; computes only the kept outputs."""

    def __init__(self, taps: np.ndarray, m: int = 1) -> None:
        self.h = np.ascontiguousarray(np.asarray(taps, dtype=np.float32)[::-1])
        self.m = int(m)
        self.L = len(self.h)
        self.buf = np.zeros(self.L - 1, dtype=np.complex64)

    def reset(self) -> None:
        self.buf = np.zeros(self.L - 1, dtype=np.complex64)

    def process(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate((self.buf, np.asarray(x, dtype=np.complex64)))
        L, m = self.L, self.m
        if len(buf) < L:
            self.buf = buf
            return np.zeros(0, dtype=np.complex64)
        n_out = (len(buf) - L) // m + 1
        re = sliding_window_view(buf.real, L)[: (n_out - 1) * m + 1: m]
        im = sliding_window_view(buf.imag, L)[: (n_out - 1) * m + 1: m]
        y = np.empty(n_out, dtype=np.complex64)
        y.real = re @ self.h
        y.imag = im @ self.h
        self.buf = buf[n_out * m:]
        return y


class RealFir:
    """Stateful FIR for real-valued streams (no decimation)."""

    def __init__(self, taps: np.ndarray) -> None:
        self.h = np.ascontiguousarray(np.asarray(taps, dtype=np.float64)[::-1])
        self.L = len(self.h)
        self.buf = np.zeros(self.L - 1)

    def process(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate((self.buf, np.asarray(x, dtype=np.float64)))
        if len(buf) < self.L:
            self.buf = buf
            return np.zeros(0)
        y = sliding_window_view(buf, self.L) @ self.h
        self.buf = buf[len(buf) - (self.L - 1):]
        return y


@lru_cache(maxsize=64)
def _osc_table(step: float, n: int) -> np.ndarray:
    return np.exp(1j * step * np.arange(n)).astype(np.complex64)


class Mixer:
    """Multiply by exp(-j·2π·f·n/fs) with phase continuity across chunks."""

    def __init__(self, fs: float, shift_hz: float) -> None:
        self.fs = fs
        self.shift_hz = shift_hz
        self.step = -2.0 * math.pi * shift_hz / fs
        self.phase = 0.0  # float64, wrapped

    def process(self, x: np.ndarray) -> np.ndarray:
        n = len(x)
        if n == 0 or self.shift_hz == 0:
            return np.asarray(x, dtype=np.complex64)
        if n <= 65536:
            osc = _osc_table(self.step, n) * np.complex64(complex(math.cos(self.phase), math.sin(self.phase)))
        else:
            osc = np.exp(1j * (self.phase + self.step * np.arange(n))).astype(np.complex64)
        self.phase = math.fmod(self.phase + self.step * n, 2 * math.pi)
        return np.asarray(x, dtype=np.complex64) * osc


def plan_factors(fs_in: float, min_out: float) -> tuple[list[int], float]:
    """Greedy decimation factors (2..8) keeping the output rate ≥ min_out."""
    factors: list[int] = []
    fs = float(fs_in)
    while True:
        for f in (8, 6, 5, 4, 3, 2):
            if fs / f >= min_out:
                factors.append(f)
                fs /= f
                break
        else:
            break
    return factors, fs


class Channel:
    """Mixer + multistage decimator for one channel.

    The output (rate `fs_out`) is flat to 0.4·fs_out and alias-free up to
    0.5·fs_out: it is the "wide" channel used for SNR and the waterfall.
    Narrow demodulation filters live in the decoders.
    """

    def __init__(self, fs_in: float, offset_hz: float, min_out: float) -> None:
        self.fs_in = fs_in
        self.offset_hz = offset_hz
        self.mixer = Mixer(fs_in, offset_hz)
        factors, fs_out = plan_factors(fs_in, min_out)
        self.fs_out = fs_out
        self.factors = factors
        self.stages: list[FirDecimator] = []
        fs = fs_in
        F = fs_out
        for f in factors:
            fo = fs / f
            pass_hz = 0.4 * F
            stop_hz = fo - 0.5 * F
            self.stages.append(FirDecimator(design_lowpass(fs, pass_hz, stop_hz, 70.0), f))
            fs = fo

    @property
    def total_taps(self) -> int:
        return sum(s.L for s in self.stages)

    def process(self, x: np.ndarray) -> np.ndarray:
        y = self.mixer.process(x)
        for st in self.stages:
            y = st.process(y)
            if len(y) == 0:
                break
        return y


class SpectrumMeter:
    """Averaged PSD of a channel → SNR estimate and waterfall rows.

    `signal_band` and `noise_band` are (lo, hi) in Hz of |f| (symmetric).
    """

    def __init__(self, fs: float, signal_band: tuple[float, float], noise_band: tuple[float, float],
                 nfft: int = 512, interval_s: float = 1.0, bins_out: int = 96) -> None:
        self.fs = fs
        self.nfft = nfft
        self.win = np.hanning(nfft).astype(np.float32)
        self.freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / fs))
        af = np.abs(self.freqs)
        self.sig_mask = (af >= signal_band[0]) & (af <= signal_band[1])
        self.noise_mask = (af >= noise_band[0]) & (af <= noise_band[1])
        lim = 0.4 * fs
        self.view_mask = np.abs(self.freqs) <= lim
        self.bins_out = bins_out
        self.interval = max(1, int(round(interval_s * fs / nfft)))
        self.acc = np.zeros(nfft, dtype=np.float64)
        self.count = 0
        self.pending = np.zeros(0, dtype=np.complex64)
        self.snr_db: float | None = None
        self.level_db: float | None = None
        self.last_row: np.ndarray | None = None
        self.updates = 0

    def process(self, y: np.ndarray) -> bool:
        """Feed samples; returns True when a new estimate is ready."""
        buf = np.concatenate((self.pending, y)) if len(self.pending) else y
        n = len(buf) // self.nfft
        ready = False
        if n:
            blocks = buf[: n * self.nfft].reshape(n, self.nfft) * self.win
            p = np.abs(np.fft.fft(blocks, axis=1)) ** 2
            for row in p:
                self.acc += np.fft.fftshift(row)
                self.count += 1
                if self.count >= self.interval:
                    self._finish()
                    ready = True
        self.pending = buf[n * self.nfft:].copy()
        return ready

    def _finish(self) -> None:
        psd = self.acc / max(self.count, 1)
        self.acc[:] = 0
        self.count = 0
        ps = psd[self.sig_mask].mean()
        pn = psd[self.noise_mask].mean()
        ratio = ps / pn if pn > 0 else 1.0
        self.snr_db = float(10 * math.log10(max(ratio - 1.0, 1e-3)))
        self.level_db = float(10 * math.log10(max(ps, 1e-20)))
        view = 10 * np.log10(np.maximum(psd[self.view_mask], 1e-20))
        idx = np.linspace(0, len(view), self.bins_out + 1).astype(int)
        self.last_row = np.array([view[a:max(b, a + 1)].mean() for a, b in zip(idx[:-1], idx[1:])],
                                 dtype=np.float32)
        self.updates += 1


def goertzel_power(x: np.ndarray, freq: float, fs: float) -> float:
    """|X(f)|² of a real block with the Goertzel recurrence (run by lfilter)."""
    n = len(x)
    if n < 2:
        return 0.0
    c = 2.0 * math.cos(2 * math.pi * freq / fs)
    s = sps.lfilter([1.0], [1.0, -c, 1.0], np.asarray(x, dtype=np.float64))
    s1, s2 = s[-1], s[-2]
    return float(s1 * s1 + s2 * s2 - c * s1 * s2)


def tone_ratio(x: np.ndarray, freq: float, fs: float) -> float:
    """Fraction of a block's (mean-removed) energy in one tone: ~1 for a pure sine."""
    x = x - x.mean()
    e = float(np.dot(x, x))
    if e <= 0:
        return 0.0
    return 2.0 * goertzel_power(x, freq, fs) / (len(x) * e)
