"""Tesseract OCR through the `tesseract` CLI (TSV output). Unvalidated against a real device."""

import io
import shutil
import subprocess

from .base import OCRUnavailable, TESSERACT_LANGS, map_languages

name = "tesseract"
TIMEOUT = 30


def binary() -> str | None:
    return shutil.which("tesseract")


def available() -> bool:
    return binary() is not None


def parse_tsv(tsv: str, image_size, geometry) -> tuple:
    """Convert Tesseract TSV (word rows) into one Line per text line, scaled to geometry points.

    Tesseract reports pixels of the image it was given; Vision reports points of the portrait
    screen, so boxes are scaled by geometry.size / image_size. Confidence is mapped to 0..1."""
    from ..screen import Line

    iw, ih = image_size
    gw, gh = geometry.size
    sx, sy = gw / iw, gh / ih
    rows = {}
    order = []
    for raw in tsv.splitlines()[1:]:
        cols = raw.split("\t")
        if len(cols) < 12:
            continue
        try:
            level, key = int(cols[0]), tuple(int(c) for c in cols[1:5])
            left, top, width, height = (int(c) for c in cols[6:10])
            conf = float(cols[10])
        except ValueError:
            continue
        text = "\t".join(cols[11:]).strip()
        if level != 5 or not text or conf < 0:
            continue
        if key not in rows:
            rows[key] = []
            order.append(key)
        rows[key].append((text, left, top, left + width, top + height, conf))
    lines = []
    for key in order:
        words = rows[key]
        text = " ".join(w[0] for w in words)
        x0, y0 = min(w[1] for w in words), min(w[2] for w in words)
        x1, y1 = max(w[3] for w in words), max(w[4] for w in words)
        conf = sum(w[5] for w in words) / len(words) / 100.0
        lines.append(Line(text, (x0 * sx, y0 * sy, x1 * sx, y1 * sy), conf))
    return tuple(lines)


def _image_size(jpeg):
    from PIL import Image

    with Image.open(io.BytesIO(jpeg)) as image:
        return image.size


def recognize(jpeg, geometry, languages):
    exe = binary()
    if not exe:
        raise OCRUnavailable("Tesseract is not installed or not on PATH.")
    size = _image_size(jpeg)
    lang = "+".join(map_languages(languages, TESSERACT_LANGS, "eng"))
    result = subprocess.run(
        [exe, "stdin", "stdout", "-l", lang, "--psm", "11", "tsv"],
        input=jpeg, capture_output=True, timeout=TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError("Tesseract OCR failed: " + result.stderr.decode("utf-8", "replace")[:200])
    return parse_tsv(result.stdout.decode("utf-8", "replace"), size, geometry)


def detect_codes(jpeg):
    raise OCRUnavailable("Barcode detection needs the Vision backend.")
