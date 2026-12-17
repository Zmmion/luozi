"""OCR-anchored visual grounding for Freefall Realtime Deck.

Qwen Omni gives approximate pixel locations, but small UI labels can be
missed by tens of pixels. For visible text targets (buttons, links, desktop
shortcut labels) we can locate the exact text box with RapidOCR at native
screen resolution and click its center. This is deterministic and far more
accurate than asking the vision model to produce coordinates.

The OCR engine is loaded lazily because initialization/model loading takes a
moment and is only needed when a ``click_text`` action is requested.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from typing import Any

_ENGINE = None


def _engine() -> Any:
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _ENGINE = RapidOCR()
    return _ENGINE


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text), flags=re.UNICODE).lower()


def capture_native_png(path: str | None = None) -> str:
    """Save a native-resolution grab of the primary monitor and return path."""
    import mss
    from PIL import Image

    if path is None:
        path = os.path.join(tempfile.gettempdir(), "freefall_deck_ocr_frame.png")
    with mss.mss() as sct:
        monitor = sct.monitors[1]
        shot = sct.grab(monitor)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        img.save(path, format="PNG")
        return path


def locate_text(query: str) -> dict[str, Any]:
    """Locate normalized screen text with native-resolution OCR.

    Returns {"ok": True, "center": [x,y] in native monitor pixels, "native_size":
    [w,h], "matched": ..., "bbox": ..., "score": ...} or {"ok": False,
    "error": ..., "visible_texts": [...]}.
    """
    qn = _norm(query)
    if not qn:
        return {"ok": False, "error": "text query is empty"}
    started = time.monotonic()
    path = capture_native_png()
    from PIL import Image

    with Image.open(path) as im:
        native_w, native_h = im.size
    result, _elapse = _engine()(path)
    items: list[dict[str, Any]] = []
    for box, text, score in result or []:
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        items.append(
            {
                "text": str(text),
                "norm": _norm(text),
                "score": float(score),
                "bbox": [min(xs), min(ys), max(xs), max(ys)],
            }
        )

    exact = [it for it in items if it["norm"] == qn]
    if exact:
        picked = max(exact, key=lambda it: it["score"])
        group = [picked]
    else:
        partial = [
            it for it in items
            if len(it["norm"]) >= 3 and (it["norm"] in qn or qn in it["norm"])
        ]
        if not partial:
            visible = [it["text"] for it in sorted(items, key=lambda it: (it["bbox"][1], it["bbox"][0])) if len(it["norm"]) >= 2]
            return {
                "ok": False,
                "error": f"OCR could not find text matching {query!r}",
                "visible_texts": visible[:24],
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        # Prefer the longest matching word/line; merge nearby tightly stacked
        # lines that are also contained in the query (e.g. two-line icon label
        # "MiniMax" + "Code" for query "MiniMax Code").
        picked = max(partial, key=lambda it: (len(it["norm"]), it["score"]))
        group = [picked]
        for it in partial:
            if it is picked:
                continue
            a = picked["bbox"]
            b = it["bbox"]
            overlap_x = min(a[2], b[2]) - max(a[0], b[0])
            gap_y = max(b[1] - a[3], a[1] - b[3], 0.0)
            if overlap_x > 0.25 * min(a[2] - a[0], b[2] - b[0]) and gap_y < 44:
                group.append(it)
    x1 = min(it["bbox"][0] for it in group)
    y1 = min(it["bbox"][1] for it in group)
    x2 = max(it["bbox"][2] for it in group)
    y2 = max(it["bbox"][3] for it in group)
    return {
        "ok": True,
        "center": [(x1 + x2) / 2.0, (y1 + y2) / 2.0],
        "bbox": [x1, y1, x2, y2],
        "matched": " / ".join(it["text"] for it in group),
        "score": round(picked["score"], 3),
        "native_size": [native_w, native_h],
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
