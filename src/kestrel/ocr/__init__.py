"""OCR backend selection. KESTREL_OCR=vision|paddle|tesseract forces one backend.

Auto order: vision on macOS, otherwise paddle if importable, otherwise tesseract."""

import os
import sys

from . import paddle, tesseract, vision
from .base import OCRUnavailable

BACKENDS = {"vision": vision, "paddle": paddle, "tesseract": tesseract}


def select(environ=None, platform: str | None = None):
    """Return the backend module to use. Raises OCRUnavailable when none can run."""
    env = os.environ if environ is None else environ
    wanted = (env.get("KESTREL_OCR") or "").strip().lower()
    if wanted and wanted != "auto":
        if wanted not in BACKENDS:
            raise OCRUnavailable(f"Unknown KESTREL_OCR value {wanted!r}; use vision, paddle or tesseract.")
        return BACKENDS[wanted]
    if (platform or sys.platform) == "darwin":
        return vision
    for backend in (paddle, tesseract):
        if backend.available():
            return backend
    raise OCRUnavailable("No OCR backend found. Install Tesseract or `pip install kestrel[ocr-paddle]`.")


def describe() -> dict:
    """Backend availability for doctor. Never raises."""
    try:
        chosen = select().name
    except OCRUnavailable:
        chosen = None
    return {"selected": chosen, "available": [n for n, b in BACKENDS.items() if b.available()]}


def recognize(jpeg, geometry, languages=None):
    return select().recognize(jpeg, geometry, languages)


def detect_codes(jpeg):
    return select().detect_codes(jpeg)
