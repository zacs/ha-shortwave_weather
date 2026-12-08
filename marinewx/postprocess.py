"""Post-processing of one saved WEFAX image, in its own short-lived process.

    python -m marinewx.postprocess DATA_DIR SIDECAR_REL [--refine]

Slant refinement (optional) rewrites the PNG only when the correction is
confident; then a thumbnail is written and the sidecar updated. The parent
kills this process after a hard timeout; the raw image is already saved, so a
hang or crash here costs at most the refinement and the thumbnail.
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np

from .storage.files import atomic_write_bytes, atomic_write_json
from .storage.images import load_sidecar, safe_path
from .storage.png import png_bytes, thumbnail_jpeg


def process(data_dir: str, sidecar_rel: str, refine: bool) -> dict:
    side = safe_path(data_dir, sidecar_rel)
    if side is None:
        raise ValueError("bad sidecar path")
    meta = load_sidecar(side)
    if meta is None:
        raise ValueError(f"unreadable sidecar {sidecar_rel}")
    png = safe_path(data_dir, meta["png"])
    from PIL import Image
    with Image.open(png) as im:
        arr = np.array(im.convert("L"))
    if refine and not meta.get("postprocessed"):
        from .wefax import slant
        out, info = slant.refine(arr)
        meta.update(info)
        if info["slant_applied"]:
            atomic_write_bytes(png, png_bytes(out))
            arr = out
    thumb_rel = os.path.join("wefax", "thumbs", meta["id"] + ".jpg")
    atomic_write_bytes(os.path.join(data_dir, thumb_rel), thumbnail_jpeg(arr), fsync=False)
    meta["thumb"] = thumb_rel
    meta["postprocessed"] = True
    atomic_write_json(side, meta)
    return meta


def main(argv: list[str]) -> int:
    if os.environ.get("MARINEWX_TEST_POSTPROCESS") == "hang":
        time.sleep(3600)
    if os.environ.get("MARINEWX_TEST_POSTPROCESS") == "crash":
        os.abort()
    if len(argv) < 2:
        print("usage: python -m marinewx.postprocess DATA_DIR SIDECAR_REL [--refine]", file=sys.stderr)
        return 2
    try:
        meta = process(argv[0], argv[1], "--refine" in argv[2:])
    except Exception as e:
        print(f"postprocess failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print("ok" + (" slant applied" if meta.get("slant_applied") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
