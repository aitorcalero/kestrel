"""PaddleOCR backend (optional extra `ocr-paddle`). Unvalidated against a real device."""

import io

from .base import OCRUnavailable, PADDLE_LANGS, map_languages

name = "paddle"
_engines = {}


def available() -> bool:
    try:
        import paddleocr  # noqa: F401
    except Exception:
        return False
    return True


def _engine(lang):
    if lang not in _engines:
        from paddleocr import PaddleOCR

        _engines[lang] = PaddleOCR(lang=lang, use_angle_cls=False, show_log=False)
    return _engines[lang]


def parse_result(result, image_size, geometry) -> tuple:
    """Convert PaddleOCR output ([[ [4 points], (text, score) ], ...]) to Lines in points."""
    from ..screen import Line

    iw, ih = image_size
    gw, gh = geometry.size
    sx, sy = gw / iw, gh / ih
    lines = []
    for page in result or ():
        for item in page or ():
            points, (text, score) = item[0], item[1]
            if not str(text).strip():
                continue
            xs = [p[0] for p in points]
            ys = [p[1] for p in points]
            lines.append(Line(str(text), (min(xs) * sx, min(ys) * sy, max(xs) * sx, max(ys) * sy), float(score)))
    return tuple(lines)


def recognize(jpeg, geometry, languages):
    if not available():
        raise OCRUnavailable("PaddleOCR is not installed (pip install kestrel[ocr-paddle]).")
    import numpy as np
    from PIL import Image

    with Image.open(io.BytesIO(jpeg)) as image:
        rgb = image.convert("RGB")
        size = rgb.size
        array = np.array(rgb)
    lang = map_languages(languages, PADDLE_LANGS, "en")[0]
    return parse_result(_engine(lang).ocr(array, cls=False), size, geometry)


def detect_codes(jpeg):
    raise OCRUnavailable("Barcode detection needs the Vision backend.")
