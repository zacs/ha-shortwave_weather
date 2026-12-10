"""Server-side pictures for /status: waterfall PNGs and the band spectrum SVG."""

from __future__ import annotations

import numpy as np

from ..storage.png import rgb_png_bytes

_ANCHORS = np.array([[0, 0, 20], [10, 40, 120], [0, 160, 200], [240, 220, 40], [255, 255, 255]], dtype=float)


def _lut() -> np.ndarray:
    x = np.linspace(0, len(_ANCHORS) - 1, 256)
    i = np.minimum(x.astype(int), len(_ANCHORS) - 2)
    f = (x - i)[:, None]
    return (_ANCHORS[i] * (1 - f) + _ANCHORS[i + 1] * f).astype(np.uint8)


LUT = _lut()


def waterfall_png(rows: list, xscale: int = 4) -> bytes:
    """Rows of dB values (oldest first) → PNG with the newest row on top."""
    a = np.array([r for r in rows if r is not None and len(r)], dtype=np.float32)
    if a.ndim != 2 or a.size == 0:
        a = np.zeros((1, 96), dtype=np.float32)
    a = a[::-1]
    lo = float(np.percentile(a, 5))
    hi = max(float(np.percentile(a, 99.7)), lo + 10.0)
    idx = np.clip((a - lo) / (hi - lo) * 255, 0, 255).astype(np.uint8)
    img = LUT[idx]
    img = np.repeat(img, xscale, axis=1)
    return rgb_png_bytes(img)


def band_polyline(band: dict | None, width: int = 760, height: int = 180, usable_frac: float = 0.8,
                  channels: list | None = None) -> dict | None:
    """SVG geometry for the band spectrum: points, frequency ticks, usable band."""
    if not band or not band.get("db"):
        return None
    db = np.array(band["db"], dtype=float)
    lo = float(np.percentile(db, 2)) - 3
    hi = max(float(db.max()) + 3, lo + 20)
    n = len(db)
    rate = float(band["rate"])
    center = float(band["center_hz"])

    def xof(f_hz: float) -> float:
        return (f_hz - (center - rate / 2)) / rate * (width - 1)

    # Each point at the centre frequency of its bin: a bin is the mean of
    # nfft/n FFT bins, FFT bin j (after fftshift) being centre + (j - nfft/2)
    # * rate/nfft. Spreading the points evenly edge to edge instead would
    # misplace them by up to one bin (750 Hz at 192 kS/s).
    nfft = int(band.get("nfft") or n)
    g = max(1, nfft // n)
    fk = center + (np.arange(n) * g + (g - 1) / 2 - nfft / 2) * rate / nfft
    xs = (fk - (center - rate / 2)) / rate * (width - 1)
    ys = height - 1 - (db - lo) / (hi - lo) * (height - 1)
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))

    ticks = []
    step = 50e3 if rate > 300e3 else 25e3
    f = (center - rate / 2) // step * step + step
    while f < center + rate / 2:
        ticks.append({"x": round(xof(f), 1), "label": f"{f / 1e3:g}"})
        f += step
    half = usable_frac * rate / 2
    marks = [{"x": round(xof(c), 1), "label": f"{c / 1e3:g}"} for c in (channels or [])]
    return {"points": pts, "w": width, "h": height, "ticks": ticks, "lo_db": round(lo), "hi_db": round(hi),
            "usable": [round(xof(center - half), 1), round(xof(center + half), 1)],
            "center_x": round(xof(center), 1), "channels": marks}
