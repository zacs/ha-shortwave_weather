"""PNG and JPEG encoding of 8-bit grey images (Pillow)."""

from __future__ import annotations

import io

import numpy as np


def png_bytes(pixels: np.ndarray) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(pixels, dtype=np.uint8), "L").save(buf, "PNG")
    return buf.getvalue()


def rgb_png_bytes(pixels: np.ndarray) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(pixels, dtype=np.uint8), "RGB").save(buf, "PNG")
    return buf.getvalue()


def thumbnail_jpeg(pixels: np.ndarray, width: int = 320, quality: int = 80) -> bytes:
    from PIL import Image
    im = Image.fromarray(np.ascontiguousarray(pixels, dtype=np.uint8), "L")
    w = min(width, im.width)
    h = max(1, round(im.height * w / im.width))
    buf = io.BytesIO()
    im.resize((w, h), Image.LANCZOS).save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def placeholder_png(text: str = "No fax image yet", size: tuple[int, int] = (640, 400)) -> bytes:
    from PIL import Image, ImageDraw
    im = Image.new("L", size, 230)
    d = ImageDraw.Draw(im)
    tw = d.textlength(text)
    d.text(((size[0] - tw) / 2, size[1] / 2 - 6), text, fill=60)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()
