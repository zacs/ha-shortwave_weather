"""Post-reception slant refinement (projection-profile sharpness search).

A residual sample-clock error shears the image: every line is shifted by a
constant amount relative to the previous one. The shear that makes the image's
column profile sharpest is found by search and removed with a sub-pixel shear,
but only when it clearly improves sharpness.
"""

from __future__ import annotations

import numpy as np


def estimate_slant(img: np.ndarray, max_px_per_line: float = 0.3, step: float = 0.0025,
                   max_width: int = 905) -> tuple[float, float]:
    """Return (drift in pixels per line, confidence 0..1).

    Projection-profile method: the shear that makes the column means sharpest
    (largest high-pass energy) wins. Vertical structure in charts (borders,
    legend boxes, grid lines, text columns) is sharp only when de-sheared.
    Positive drift means content moves right as lines go down.
    """
    h, w = img.shape
    if h < 24 or w < 64:
        return 0.0, 0.0
    x = img.astype(np.float64)
    scale = 1
    if w > max_width:  # bin columns for speed; shifts scale accordingly
        scale = int(np.ceil(w / max_width))
        w2 = w // scale
        x = x[:, : w2 * scale].reshape(h, w2, scale).mean(axis=2)
    hh, ww = x.shape
    x = x - x.mean(axis=1, keepdims=True)
    F = np.fft.rfft(x, axis=1)  # h × nf
    f = np.fft.rfftfreq(ww)  # cycles per (binned) pixel
    weight = f ** 2
    weight[0] = 0.0
    cands = np.arange(-max_px_per_line, max_px_per_line + step / 2, step) / scale
    k = np.arange(hh) - (hh - 1) / 2.0
    scores = np.empty(len(cands))
    for i, s in enumerate(cands):
        # de-shear: shift row k left by k*s, then average rows
        ph = np.exp(2j * np.pi * np.outer(k * s, f))
        m = (F * ph).mean(axis=0)
        scores[i] = float(np.sum(weight * np.abs(m) ** 2))
    best = int(np.argmax(scores))
    if 0 < best < len(scores) - 1:  # parabolic refinement
        y0, y1, y2 = scores[best - 1: best + 2]
        den = y0 - 2 * y1 + y2
        frac = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    else:
        frac = 0.0
    drift = float((cands[best] + frac * step / scale) * scale)
    zero = scores[np.argmin(np.abs(cands))]
    gain = scores[best] / zero if zero > 0 else 1.0
    # confidence: how much sharper than doing nothing, and how peaked
    conf = float(np.clip((gain - 1.0) / 0.5, 0, 1)) if best not in (0, len(scores) - 1) else 0.0
    return drift, conf


def apply_shear(img: np.ndarray, px_per_line: float) -> np.ndarray:
    """Shift line k left by k·px_per_line (sub-pixel, circular)."""
    h, w = img.shape
    x = img.astype(np.float64)
    F = np.fft.rfft(x, axis=1)
    freqs = np.fft.rfftfreq(w)  # cycles per pixel
    k = np.arange(h)[:, None]
    phase = np.exp(2j * np.pi * freqs[None, :] * (k * px_per_line))
    out = np.fft.irfft(F * phase, n=w, axis=1)
    return np.clip(np.round(out), 0, 255).astype(np.uint8)


def refine(img: np.ndarray, min_slope: float = 0.01, min_conf: float = 0.5) -> tuple[np.ndarray, dict]:
    slope, conf = estimate_slant(img)
    info = {"slant_px_per_line": round(slope, 4), "slant_confidence": round(conf, 2), "slant_applied": False}
    if abs(slope) >= min_slope and conf >= min_conf:
        info["slant_applied"] = True
        return apply_shear(img, slope), info
    return img, info
