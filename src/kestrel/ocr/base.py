"""OCR backend contract. Backends return screen.Line values in portrait points."""

from typing import Protocol


class OCRUnavailable(RuntimeError):
    """The selected OCR backend cannot run on this machine."""


class OCRBackend(Protocol):
    name: str

    def available(self) -> bool: ...

    def recognize(self, jpeg: bytes, geometry, languages: list[str] | None) -> tuple: ...

    def detect_codes(self, jpeg: bytes) -> list[str]: ...


# Vision language tags used by screen.use_cjk, mapped per backend.
TESSERACT_LANGS = {"zh-Hans": "chi_sim", "zh-Hant": "chi_tra", "en-US": "eng", "en": "eng"}
PADDLE_LANGS = {"zh-Hans": "ch", "zh-Hant": "chinese_cht", "en-US": "en", "en": "en"}


def map_languages(languages, table, default):
    """Map Vision tags to backend codes, keeping order and dropping duplicates."""
    out = []
    for tag in languages or ():
        code = table.get(tag)
        if code and code not in out:
            out.append(code)
    return out or [default]
