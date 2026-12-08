"""WEFAX decoder: IDLE → START → PHASING → RECEIVING → (STOP|TIMEOUT|SIGNAL_LOST) → IDLE.

Input is the wide channel baseband centred on the *assigned* frequency (black
= −400 Hz, white = +400 Hz). See docs/DESIGN.md for the algorithm.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from typing import Protocol

import numpy as np

from ..dsp.channelizer import FirDecimator, SpectrumMeter, design_lowpass, goertzel_power
from .encoder import DEV_HZ, START_TONE_HZ, STOP_TONE_HZ, line_width

log = logging.getLogger("wefax")

IDLE, START, PHASING, RECEIVING = "idle", "start", "phasing", "receiving"

TONE_BLOCK_S = 0.25
TONE_THRESHOLD = 0.30
START_NEED, START_OF = 10, 16  # ≥10 of the last 16 blocks (≥2.5 s)
STOP_NEED, STOP_OF = 8, 12  # ≥8 of the last 12 blocks (≥2 s)
MIN_LINES = 20
PHASING_MAX_S = 45.0
PULSE_FRAC = 0.05
NBINS = 600


@dataclass
class WefaxParams:
    lpm: int = 120
    ioc: str | int = "auto"
    min_snr_db: float = 6.0
    signal_loss_timeout_s: float = 60.0
    max_image_minutes: float = 25.0
    clock_ppm: float = 0.0
    flush_lines: int = 40


class WefaxSink(Protocol):
    def on_start(self, meta: dict) -> None: ...
    def on_progress(self, meta: dict, pixels: np.ndarray) -> None: ...
    def on_image(self, meta: dict, pixels: np.ndarray) -> None: ...


class NullSink:
    def __init__(self) -> None:
        self.images: list[tuple[dict, np.ndarray]] = []
        self.starts: list[dict] = []
        self.progress = 0

    def on_start(self, meta: dict) -> None:
        self.starts.append(dict(meta))

    def on_progress(self, meta: dict, pixels: np.ndarray) -> None:
        self.progress += 1

    def on_image(self, meta: dict, pixels: np.ndarray) -> None:
        self.images.append((dict(meta), pixels))


class WefaxDecoder:
    def __init__(self, fs: float, params: WefaxParams | None = None, sink: WefaxSink | None = None,
                 freq_hz: float = 0.0, channel_id: str = "wefax") -> None:
        self.fs = float(fs)
        self.p = params or WefaxParams()
        self.sink = sink or NullSink()
        self.freq_hz = freq_hz
        self.channel_id = channel_id
        stop = min(1500.0, 0.49 * self.fs)
        self.lpf = FirDecimator(design_lowpass(self.fs, min(1100.0, stop - 200), stop, 60.0), 1)
        self.meter = SpectrumMeter(self.fs, (0.0, 500.0), (0.28 * self.fs, 0.38 * self.fs))
        self._last = np.complex64(0)
        self.f = np.zeros(0, dtype=np.float32)  # instantaneous frequency (Hz)
        self.base = 0  # absolute index of self.f[0]
        self.end = 0  # absolute index one past the last sample
        self.t_end = 0.0  # wall time of sample `end`
        self.block_b = max(16, int(round(TONE_BLOCK_S * self.fs)))
        self.tone_pos = 0
        self.blocks: deque = deque(maxlen=64)  # (start_idx, r_start576, r_start288, r_stop, mean)
        self.snr_hist: deque = deque(maxlen=7200)
        self.state = IDLE
        self.images_done = 0
        self.false_starts = 0
        self._reset_image()

    # ------------------------------------------------------------------ public
    @property
    def busy(self) -> bool:
        return self.state in (START, PHASING, RECEIVING)

    @property
    def snr_db(self) -> float | None:
        return self.meter.snr_db

    def status(self) -> dict:
        return {
            "state": self.state,
            "snr_db": None if self.meter.snr_db is None else round(self.meter.snr_db, 1),
            "lines": len(self.lines),
            "ioc": self.ioc,
            "images": self.images_done,
            "offset_hz": round(self.offset, 1),
        }

    def feed(self, y: np.ndarray, t_end: float) -> None:
        """Feed wide-channel samples; t_end is the wall time of the last one."""
        if len(y) == 0:
            return
        if self.meter.process(y) and self.meter.snr_db is not None:
            self.snr_hist.append((self.end + len(y), self.meter.snr_db))
        z = self.lpf.process(y)
        if len(z) == 0:
            return
        prev = np.concatenate(([self._last], z[:-1]))
        self._last = z[-1]
        f = (np.angle(z * np.conj(prev)) * (self.fs / (2 * math.pi))).astype(np.float32)
        self.f = np.concatenate((self.f, f))
        self.end += len(f)
        self.t_end = t_end
        self._run()
        self._trim()

    def close(self, reason: str = "capture_stopped") -> None:
        """Capture is stopping (retune, unplug, shutdown): save any image as partial."""
        if self.state == RECEIVING:
            self._finish(reason, complete=False)
        self.state = IDLE
        self._reset_image()

    # ------------------------------------------------------------------ helpers
    def _time_of(self, idx: float) -> float:
        return self.t_end - (self.end - idx) / self.fs

    def _reset_image(self) -> None:
        self.ioc = None
        self.offset = 0.0
        self.tone_start_idx = None
        self.tone_end_idx = None
        self.phasing_start = None
        self.lines: list[np.ndarray] = []
        self.line_q: list[float] = []
        self.next_line = 0.0
        self.S = 0.0
        self.S_eff = 0.0
        self.width = 0
        self.loss_since = None
        self.meta: dict = {}
        self._ph_found = None  # (a, polarity) once the pulse is found
        self._ph_points: list[tuple[int, float]] = []
        self._ph_line = 0
        self._ph_bad = 0
        self._ph_a = None
        self.slope = 0.0

    def _seg(self, a: int, b: int) -> np.ndarray:
        return self.f[a - self.base: b - self.base]

    def _trim(self) -> None:
        keep_from = self.end - int(6 * self.fs)
        keep_from = min(keep_from, self.tone_pos)
        if self.state == PHASING and self.phasing_start is not None:
            keep_from = min(keep_from, int(self.phasing_start))
        if self.state == RECEIVING:
            keep_from = min(keep_from, int(self.next_line) - 4)
        if self.state == START and self.tone_start_idx is not None:
            keep_from = min(keep_from, self.tone_start_idx)
        drop = keep_from - self.base
        if drop > 4 * self.fs:
            self.f = self.f[drop:].copy()
            self.base += drop

    # ------------------------------------------------------------------ tones
    def _tone_blocks(self) -> list[tuple]:
        new = []
        while self.tone_pos + self.block_b <= self.end:
            if self.tone_pos < self.base:
                self.tone_pos = self.base
                continue
            x = self._seg(self.tone_pos, self.tone_pos + self.block_b).astype(np.float64)
            m = float(np.median(x))
            xc = np.clip(x - x.mean(), -1500, 1500)
            e = float(np.dot(xc, xc))
            if e <= 0:
                r = (0.0, 0.0, 0.0)
            else:
                k = 2.0 / (len(xc) * e)
                r = tuple(k * goertzel_power(xc, ft, self.fs)
                          for ft in (START_TONE_HZ[576], START_TONE_HZ[288], STOP_TONE_HZ))
            blk = (self.tone_pos, r[0], r[1], r[2], float(x.mean()), m)
            self.blocks.append(blk)
            new.append(blk)
            self.tone_pos += self.block_b
        return new

    def _count(self, col: int, of: int) -> int:
        recent = list(self.blocks)[-of:]
        return sum(1 for b in recent if b[col] > TONE_THRESHOLD)

    def _snr_ok(self) -> bool:
        s = self.meter.snr_db
        return s is not None and s >= self.p.min_snr_db

    # ------------------------------------------------------------------ state machine
    def _run(self) -> None:
        for _ in range(10000):
            before = (self.state, self.end, len(self.lines), self._ph_line)
            if self.state == IDLE:
                self._idle()
            elif self.state == START:
                self._start()
            elif self.state == PHASING:
                self._phasing()
            elif self.state == RECEIVING:
                self._receiving()
            if (self.state, self.end, len(self.lines), self._ph_line) == before:
                break

    def _detect_start(self) -> int | None:
        if not self._snr_ok():
            return None
        n576 = self._count(1, START_OF)
        n288 = self._count(2, START_OF)
        if max(n576, n288) < START_NEED:
            return None
        return 576 if n576 >= n288 else 288

    def _idle(self) -> None:
        for _ in self._tone_blocks():
            ioc = self._detect_start()
            if ioc:
                self._begin_start(ioc)
                return

    def _begin_start(self, detected_ioc: int) -> None:
        self._reset_image()
        forced = self.p.ioc
        self.ioc = int(forced) if str(forced) in ("576", "288") else detected_ioc
        col = 1 if detected_ioc == 576 else 2
        tone_blocks = [b for b in list(self.blocks)[-START_OF:] if b[col] > TONE_THRESHOLD]
        self.tone_start_idx = tone_blocks[0][0]
        self.offset = float(np.median([b[4] for b in tone_blocks]))
        self._tone_col = col
        self._below = 0
        self.state = START
        self.meta = {
            "channel": self.channel_id,
            "freq_hz": self.freq_hz,
            "started_at": self._time_of(self.tone_start_idx),
            "ioc": self.ioc,
            "lpm": self.p.lpm,
            "detected_ioc": detected_ioc,
        }
        log.info("%s: start tone (IOC %d) at %.1f kHz, offset %+.0f Hz", self.channel_id, detected_ioc,
                 self.freq_hz / 1e3, self.offset)

    def _start(self) -> None:
        for b in self._tone_blocks():
            if b[self._tone_col] > TONE_THRESHOLD:
                self._below = 0
                self.offset = 0.8 * self.offset + 0.2 * b[4]
                continue
            self._below += 1
            if self._below >= 2:
                self.tone_end_idx = b[0] - self.block_b  # first non-tone block
                self._begin_phasing()
                return
        if self.tone_start_idx is not None and (self.end - self.tone_start_idx) > 15 * self.fs:
            self.tone_end_idx = self.end
            self._begin_phasing()

    def _begin_phasing(self) -> None:
        self.state = PHASING
        self.width = line_width(self.ioc)
        self.S = self.fs * 60.0 / self.p.lpm * (1.0 + self.p.clock_ppm * 1e-6)
        self.phasing_start = float(self.tone_end_idx)
        self._ph_found = None
        self._ph_points = []
        self._ph_line = 0
        self._ph_bad = 0
        self.blocks.clear()
        self.sink.on_start(dict(self.meta, state=PHASING))

    # ------------------------------------------------------------------ phasing
    def _levels(self, start: float, length: float, nbins: int) -> np.ndarray | None:
        """Mean normalised level (≈−1 black … +1 white) in nbins equal bins."""
        a = int(math.floor(start))
        b = int(math.ceil(start + length)) + 1
        if a < self.base or b > self.end:
            return None
        seg = (self._seg(a, b).astype(np.float64) - self.offset) / DEV_HZ
        seg = np.clip(seg, -1.6, 1.6)
        C = np.concatenate(([0.0], np.cumsum(seg)))
        edges = start - a + np.arange(nbins + 1) * (length / nbins)
        Ci = np.interp(edges, np.arange(len(C)), C)
        return np.diff(Ci) / np.diff(edges)

    def _phasing(self) -> None:
        # Stop-tone or new start during phasing means this was not a broadcast.
        self._tone_blocks()
        if (self.end - self.phasing_start) / self.fs > PHASING_MAX_S + 5:
            log.info("%s: phasing not completed in %.0fs; receiving unaligned", self.channel_id, PHASING_MAX_S)
            start = self.phasing_start + self._ph_line * self.S
            self._begin_receiving(start)
            return
        if self._ph_found is None:
            self._find_pulse()
            return
        a, pol = self._ph_found
        pw = PULSE_FRAC * self.S
        while True:
            i = self._ph_line
            expected = self.phasing_start + a + i * (self.S + self.slope)
            win_a = expected - 1.5 * pw
            lv = self._levels(win_a, 3.0 * pw, 60)
            # the rest of the same line (after the pulse) gives the majority level
            rest = self._levels(expected + 1.5 * pw, self.S - 3.0 * pw, 120)
            if lv is None or rest is None:
                return
            base = float(np.median(rest))
            w = np.clip(pol * (lv - base), 0, None)
            score = float(pol * (lv[20:40].mean() - base)) / 2.0
            if score >= 0.4 and w.sum() > 0:
                xs = win_a + (np.arange(60) + 0.5) * (3.0 * pw / 60)
                centroid = float(np.dot(w, xs) / w.sum())
                self._ph_points.append((i, centroid - (self.phasing_start + i * self.S)))
                self._ph_bad = 0
                self._fit_slope()
            else:
                self._ph_bad += 1
            self._ph_line += 1
            if self._ph_bad >= 2 and len(self._ph_points) >= 5:
                end_line = self._ph_line - 2  # first non-phasing line
                self._finish_phasing(end_line)
                return
            if self._ph_bad >= 6 and len(self._ph_points) < 5:
                # lost it; search again further on
                self._ph_found = None
                self._ph_points = []
                self._ph_bad = 0
                return

    def _find_pulse(self) -> None:
        n_lines = 8
        start = self.phasing_start + self._ph_line * self.S
        if start + n_lines * self.S + 2 > self.end:
            return
        prof = np.zeros(NBINS)
        rows = []
        for k in range(n_lines):
            lv = self._levels(start + k * self.S, self.S, NBINS)
            if lv is None:
                return
            rows.append(lv)
            prof += lv
        prof /= n_lines
        rows = np.array(rows)
        med = float(np.median(prof))
        wb = max(2, int(round(PULSE_FRAC * NBINS)))
        ext = np.concatenate((prof - med, prof[:wb] - med))
        cs = np.concatenate(([0.0], np.cumsum(ext)))
        box = (cs[wb:wb + NBINS] - cs[:NBINS]) / wb
        k = int(np.argmax(np.abs(box)))
        pol = 1.0 if box[k] > 0 else -1.0
        contrast = abs(box[k])
        # per-line consistency: the pulse must be in (nearly) every line
        idx = (np.arange(wb) + k) % NBINS
        per_line = pol * (rows[:, idx].mean(axis=1) - np.median(rows, axis=1))
        if contrast >= 0.9 and np.sum(per_line > 0.6) >= n_lines - 1:
            centre_bin = k + wb / 2.0
            a = (centre_bin / NBINS) * self.S + self._ph_line * 0  # offset within frame
            self._ph_found = (a, pol)
            # refine the carrier offset: majority level vs pulse level of these lines
            major, minor = [], []
            for kk in range(n_lines):
                ls = start + kk * self.S
                c0 = ls + centre_bin / NBINS * self.S
                pul = self._seg(int(c0 - 0.3 * PULSE_FRAC * self.S), int(c0 + 0.3 * PULSE_FRAC * self.S))
                oth = self._seg(int(c0 + 2 * PULSE_FRAC * self.S), int(c0 + 0.5 * self.S))
                minor.append(pul)
                major.append(oth)
            if minor and major:
                mi = float(np.median(np.concatenate(minor)))
                ma = float(np.median(np.concatenate(major)))
                if 600 <= abs(mi - ma) <= 1000:
                    self.offset = (mi + ma) / 2.0
            # restart line counting at the first examined line
            log.info("%s: phasing pulse found (%s), offset %+.0f Hz", self.channel_id,
                     "white" if pol > 0 else "black", self.offset)
            return
        self._ph_line += 1  # slide forward one line and try again

    def _fit_slope(self) -> None:
        pts = self._ph_points
        if len(pts) < 6:
            self.slope = 0.0
            return
        i = np.array([p[0] for p in pts], dtype=np.float64)
        c = np.array([p[1] for p in pts], dtype=np.float64)
        b, a = np.polyfit(i, c, 1)
        r = c - (a + b * i)
        mad = np.median(np.abs(r - np.median(r))) + 1e-9
        keep = np.abs(r) <= max(3 * 1.4826 * mad, 0.5)
        if keep.sum() >= 5:
            b, a = np.polyfit(i[keep], c[keep], 1)
        max_b = self.S * 200e-6
        self.slope = float(b) if abs(b) <= max_b else 0.0
        self._ph_a = float(a)

    def _finish_phasing(self, end_line: int) -> None:
        a = self._ph_a if self._ph_a is not None else self._ph_found[0]
        pw = PULSE_FRAC * self.S
        S_eff = self.S + self.slope
        # leading edge of the pulse in line `end_line` = image line 0 start
        start = self.phasing_start + a + end_line * S_eff - pw / 2
        self.meta["clock_ppm_measured"] = round(self.slope / self.S * 1e6, 2)
        self.meta["phasing_lines"] = len(self._ph_points)
        self.meta["phasing_polarity"] = "white" if self._ph_found[1] > 0 else "black"
        self._begin_receiving(start)

    # ------------------------------------------------------------------ receiving
    def _begin_receiving(self, start: float) -> None:
        self.state = RECEIVING
        self.S_eff = self.S + self.slope
        self.next_line = start
        self.lines = []
        self.line_q = []
        self.loss_since = None
        self.meta["offset_hz"] = round(self.offset, 1)
        self.meta["width"] = self.width
        self.meta["image_started_at"] = self._time_of(start)
        self._rx_snr: list[float] = []
        self.blocks.clear()
        self.sink.on_start(dict(self.meta, state=RECEIVING))
        log.info("%s: receiving image, %d px/line, slant %+.1f ppm", self.channel_id, self.width,
                 self.meta.get("clock_ppm_measured", 0.0))

    def _receiving(self) -> None:
        # 1) produce lines
        max_lines = int(self.p.max_image_minutes * self.p.lpm)
        while self.next_line + self.S_eff + 2 <= self.end:
            px, q = self._line_pixels(self.next_line)
            self.lines.append(px)
            self.line_q.append(q)
            self.next_line += self.S_eff
            if len(self.lines) % self.p.flush_lines == 0:
                self.sink.on_progress(dict(self.meta, state=RECEIVING, lines=len(self.lines)),
                                      np.array(self.lines))
            if len(self.lines) >= max_lines:
                self._finish("max_length", complete=False)
                return
        # 2) stop tone / new start tone
        for _ in self._tone_blocks():
            if self._count(3, STOP_OF) >= STOP_NEED:
                stop_blocks = [b for b in list(self.blocks)[-STOP_OF:] if b[3] > TONE_THRESHOLD]
                self._trim_lines_after(stop_blocks[0][0])
                self._finish("stop", complete=True)
                return
            ioc = self._detect_start()
            if ioc:
                tb = [b for b in list(self.blocks)[-START_OF:] if max(b[1], b[2]) > TONE_THRESHOLD]
                self._trim_lines_after(tb[0][0])
                self._finish("new_start_tone", complete=False)
                self._begin_start(ioc)
                return
        # 3) signal loss
        s = self.meter.snr_db
        if s is not None:
            self._rx_snr.append(s)
            if s < self.p.min_snr_db:
                if self.loss_since is None:
                    self.loss_since = self.end
                elif (self.end - self.loss_since) / self.fs >= self.p.signal_loss_timeout_s:
                    self._trim_lines_after(self.loss_since)
                    self._finish("signal_lost", complete=False)
                    return
            else:
                self.loss_since = None

    def _line_pixels(self, start: float) -> tuple[np.ndarray, float]:
        lv = self._levels(start, self.S_eff, self.width)
        g = np.clip((lv + 1.0) * 127.5, 0, 255).astype(np.uint8)
        seg = self._seg(int(start), int(start + self.S_eff)).astype(np.float64) - self.offset
        q = float(np.mean(np.abs(seg) <= 520.0)) if len(seg) else 0.0
        return g, q

    def _trim_lines_after(self, idx: float) -> None:
        if not self.lines:
            return
        first_line_start = self.next_line - len(self.lines) * self.S_eff
        keep = int(max(0, math.floor((idx - first_line_start) / self.S_eff) - 1))
        if keep < len(self.lines):
            del self.lines[keep:]
            del self.line_q[keep:]

    def _finish(self, reason: str, complete: bool) -> None:
        n = len(self.lines)
        self.state = IDLE
        if n < MIN_LINES:
            log.info("%s: discarded %d-line image (%s)", self.channel_id, n, reason)
            self.false_starts += 1
            self._reset_image()
            return
        q = np.array(self.line_q)
        quality = float(np.clip((q - 0.55) / 0.40, 0, 1).mean() * 100)
        snrs = getattr(self, "_rx_snr", []) or [self.meter.snr_db or 0.0]
        meta = dict(self.meta)
        meta.update({
            "ended_at": self._time_of(self.next_line),
            "height": n,
            "partial": not complete,
            "end_reason": reason,
            "quality": round(quality, 1),
            "snr_db": round(float(np.median(snrs)), 1),
        })
        pixels = np.array(self.lines, dtype=np.uint8)
        self.images_done += 1
        log.info("%s: image done (%s): %d lines, quality %.0f", self.channel_id, reason, n, quality)
        try:
            self.sink.on_image(meta, pixels)
        finally:
            self._reset_image()
