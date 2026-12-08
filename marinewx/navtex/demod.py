"""100 Bd FSK demodulator: complex baseband -> soft bits.

* Optional integer decimation to 1–2 kHz, then a ±220 Hz low-pass.
* AFC (±40 Hz): every 2 s, while the bits are clean, the mixer moves towards
  the spectral centroid of the signal.
* Each tone has a one-bit (boxcar) matched filter. The soft value
  (|m+|² − |m−|²)/(|m+|² + |m−|²) does not depend on the signal level.
* Gardner timing recovery with a PI loop picks one soft value per bit.
"""

from __future__ import annotations

import math

import numpy as np

from ..dsp.channelizer import FirDecimator, Mixer, design_lowpass

BAUD = 100.0
TONE_HZ = 85.0


class _Boxcar:
    """Stateful moving sum over the last n complex samples."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.hist = np.zeros(n, dtype=np.complex128)

    def process(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate((self.hist, x.astype(np.complex128)))
        c = np.cumsum(buf)
        out = c[self.n:] - c[:-self.n]
        self.hist = buf[-self.n:]
        return out


class NavtexDemod:
    def __init__(self, fs: float, afc: bool = True, afc_range_hz: float = 40.0) -> None:
        self.fs_in = fs
        m = max(1, int(fs // 1000))
        self.decim = m
        self.fs = fs / m
        taps = design_lowpass(fs, 190.0, min(300.0 if m == 1 else self.fs - 300.0, fs / 2 * 0.99), 60.0)
        self.lpf = FirDecimator(taps, m)
        self.afc_on = afc
        self.afc_range = afc_range_hz
        self.afc_hz = 0.0
        self.afc_mixer = Mixer(self.fs, 0.0)
        self.afc_buf: list[np.ndarray] = []
        self.afc_soft: list[np.ndarray] = []
        self.afc_len = 0
        self.confidence = 0.0  # mean |soft bit| over the last AFC block
        self.afc_block = int(2.0 * self.fs)
        self.mix_hi = Mixer(self.fs, TONE_HZ)
        self.mix_lo = Mixer(self.fs, -TONE_HZ)
        self.sps = self.fs / BAUD
        n = max(2, int(round(self.sps)))
        self.box_hi = _Boxcar(n)
        self.box_lo = _Boxcar(n)
        # timing recovery state (absolute sample indices in the decimated stream)
        self.d = np.zeros(0)
        self.d_base = 0
        self.n_seen = 0
        self.t_next = float(n)  # first decision after one bit of samples
        self.freq = 0.0
        self.prev = 0.0
        self.kp = 0.06 * self.sps
        self.ki = 0.0001

    # ------------------------------------------------------------------ AFC
    def _afc_update(self, x: np.ndarray, soft: np.ndarray) -> None:
        """Every 2 s, move towards the spectral centroid of the signal.

        Only while the demodulator is confident (mean |soft| high), so noise
        alone never moves the AFC. The FSK spectrum is symmetric about the
        carrier, so its centroid is the frequency error.
        """
        self.afc_buf.append(x)
        self.afc_len += len(x)
        self.afc_soft.append(np.abs(soft))
        if self.afc_len < self.afc_block:
            return
        blk = np.concatenate(self.afc_buf)[-self.afc_block:]
        conf = float(np.mean(np.concatenate(self.afc_soft))) if self.afc_soft else 0.0
        self.afc_buf.clear()
        self.afc_soft.clear()
        self.afc_len = 0
        self.confidence = conf
        if conf < 0.7:
            return
        nfft = 1 << int(math.ceil(math.log2(len(blk))))
        spec = np.abs(np.fft.fft(blk * np.hanning(len(blk)), nfft)) ** 2
        freqs = np.fft.fftfreq(nfft, 1 / self.fs)
        # Mark and space are not equally likely (SITOR-B codes have four ones
        # and three zeros), so take each tone's centroid on its own and use
        # the midpoint.
        def centroid(lo: float, hi: float) -> float:
            m = (freqs >= lo) & (freqs <= hi)
            w = spec[m]
            return float(np.sum(freqs[m] * w) / (np.sum(w) + 1e-30))
        centroid = 0.5 * (centroid(TONE_HZ - 40, TONE_HZ + 40) + centroid(-TONE_HZ - 40, -TONE_HZ + 40))
        est = max(-self.afc_range, min(self.afc_range, self.afc_hz + 0.7 * centroid))
        self.afc_hz = est
        self.afc_mixer.shift_hz = est
        self.afc_mixer.step = -2.0 * math.pi * est / self.fs

    # ------------------------------------------------------------------ main
    def process(self, y: np.ndarray, t_end: float) -> tuple[np.ndarray, np.ndarray]:
        """Return (soft bits, time of each bit decision in seconds)."""
        x = self.lpf.process(y)
        if len(x) == 0:
            return np.zeros(0, np.float32), np.zeros(0)
        x = self.afc_mixer.process(x)
        mh = self.box_hi.process(self.mix_hi.process(x))
        ml = self.box_lo.process(self.mix_lo.process(x))
        ph = mh.real ** 2 + mh.imag ** 2
        pl = ml.real ** 2 + ml.imag ** 2
        d = (ph - pl) / (ph + pl + 1e-30)
        self.d = np.concatenate((self.d, d))
        self.n_seen += len(d)
        end_abs = self.d_base + len(self.d)
        out: list[float] = []
        tidx: list[float] = []
        sps = self.sps
        half = sps / 2
        while self.t_next + 1 < end_abs:
            cur = self._interp(self.t_next)
            mid = self._interp(self.t_next - half)
            e = mid * (self.prev - cur)
            e = max(-1.0, min(1.0, e))
            # leaky integrator: real clock errors are a few ppm, and noise must
            # not walk the loop to its limit
            self.freq = max(-2e-4, min(2e-4, 0.9995 * self.freq + self.ki * e))
            out.append(cur)
            tidx.append(self.t_next)
            self.prev = cur
            self.t_next += sps * (1.0 + self.freq) + self.kp * e
        keep_from = int(self.t_next - sps - 2) - self.d_base
        if keep_from > 0:
            self.d = self.d[keep_from:]
            self.d_base += keep_from
        times = t_end - (end_abs - np.asarray(tidx)) / self.fs
        soft = np.asarray(out, dtype=np.float32)
        if self.afc_on:
            self._afc_update(x, soft)
        return soft, times

    def _interp(self, t: float) -> float:
        i = t - self.d_base
        i0 = int(math.floor(i))
        if i0 < 0:
            return float(self.d[0]) if len(self.d) else 0.0
        if i0 + 1 >= len(self.d):
            return float(self.d[-1])
        f = i - i0
        return float(self.d[i0] * (1 - f) + self.d[i0 + 1] * f)
