"""Apple Vision OCR (macOS only). pyobjc is imported lazily so other OSes never load it."""

import sys

from .base import OCRUnavailable

name = "vision"


def available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Vision  # noqa: F401
    except Exception:
        return False
    return True


def recognize(jpeg, geometry, languages):
    from ..screen import Line

    try:
        import Vision
        from Foundation import NSData
    except ImportError as exc:
        raise OCRUnavailable("Apple Vision is unavailable (macOS with pyobjc-framework-Vision required).") from exc

    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setUsesLanguageCorrection_(False)
    if languages:
        request.setRecognitionLanguages_(languages)
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
        NSData.dataWithBytes_length_(jpeg, len(jpeg)), None
    )
    ok, error = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"Vision OCR failed: {error}")
    width, height = geometry.size
    lines = []
    for item in request.results() or ():
        (x, y), (w, h) = item.boundingBox()
        candidate = item.topCandidates_(1)[0]
        text = candidate.string()
        lines.append(
            Line(
                text,
                (x * width, (1 - y - h) * height, (x + w) * width, (1 - y) * height),
                float(candidate.confidence()),
            )
        )
    return tuple(lines)


def detect_codes(jpeg):
    import Vision
    from Foundation import NSData

    request = Vision.VNDetectBarcodesRequest.alloc().init()
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
        NSData.dataWithBytes_length_(jpeg, len(jpeg)), None
    )
    ok, _err = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError("Barcode detection failed")
    return [r.payloadStringValue() for r in request.results() or ()]
