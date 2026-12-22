"""Recognized iPhone frames. OCR runs in process (Apple Vision on macOS). Nothing is saved to disk."""

from dataclasses import dataclass, field
from functools import cached_property
import io
import re

from .geometry import DEFAULT_GEOMETRY, ScreenGeometry

THUMB_SIZE = DEFAULT_GEOMETRY.thumb_size
HALF_SIZE = DEFAULT_GEOMETRY.half_size


def _scaled_gray(jpeg, size):
    from PIL import Image

    with Image.open(io.BytesIO(jpeg)) as im:
        im.draft("L", size)
        gray = im.convert("L")
        return gray if gray.size == size else gray.resize(size)


def thumbnail(jpeg, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    """Fast 1/4-scale grayscale thumbnail via libjpeg DCT draft scaling (~0.9 ms)."""
    return _scaled_gray(jpeg, geometry.thumb_size)


def half_gray(jpeg, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    """Fast 1/2-scale grayscale frame via libjpeg DCT draft scaling (~1.3 ms)."""
    return _scaled_gray(jpeg, geometry.half_size)


def frame_max_diff(a, b):
    """Maximum per-pixel grayscale delta (0..255) between two thumbnails."""
    from PIL import ImageChops

    return ImageChops.difference(a, b).getextrema()[1]


def _hist_p90(hist, area):
    cutoff = 0.90 * area
    seen = 0
    for val, count in enumerate(hist):
        seen += count
        if seen >= cutoff:
            return val
    return 0


def region_p90_diff(a, b, regions=None, geometry: ScreenGeometry | None = None):
    """90th-percentile grayscale delta (0..255) over portrait-point regions (or full frame).

    Enforces a minimum 100 x 48 pt patch so a blinking text cursor (<3% of pixels)
    does not look like motion, while cross-fades, scrolls and video raise p90 sharply.
    """
    from PIL import ImageChops

    diff = ImageChops.difference(a, b)
    w, h = diff.size
    if not regions:
        return _hist_p90(diff.histogram(), w * h)
    geom = geometry or DEFAULT_GEOMETRY
    sx = geom.width / max(1, w)
    sy = geom.height / max(1, h)
    worst = 0
    for x0, y0, x1, y1 in regions:
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        bw, bh = max(x1 - x0 + 16, 100), max(y1 - y0 + 16, 48)
        tx0 = max(0, int((cx - bw / 2) / sx))
        ty0 = max(0, int((cy - bh / 2) / sy))
        tx1 = min(w, max(tx0 + 1, int((cx + bw / 2) / sx)))
        ty1 = min(h, max(ty0 + 1, int((cy + bh / 2) / sy)))
        p90 = _hist_p90(diff.crop((tx0, ty0, tx1, ty1)).histogram(), (tx1 - tx0) * (ty1 - ty0))
        if p90 > worst:
            worst = p90
    return worst


class _RegionProbe:
    """Wraps a Screen for one check() call to record which regions the check relied on."""

    def __init__(self, screen):
        self._screen = screen
        self.regions = []
        self.used_image = False

    @property
    def image(self):
        self.used_image = True
        return self._screen.image

    @property
    def geometry(self) -> ScreenGeometry:
        return self._screen.geometry

    def _default_region(self, region):
        return self._screen.geometry.full_region if region is None else region

    def within(self, region=None):
        reg = self._default_region(region)
        self.regions.append(reg)
        return self._screen.within(reg)

    def text(self, region=None):
        reg = self._default_region(region)
        self.regions.append(reg)
        return self._screen.text(reg)

    def has(self, pattern, region=None):
        reg = self._default_region(region)
        lines = self._screen.within(reg)
        joined = "\n".join(line.text for line in lines)
        matched = re.search(pattern, joined, re.I | re.M) is not None
        if matched:
            hits = [line.box for line in lines if re.search(pattern, line.text, re.I)]
            if hits:
                self.regions.extend(hits)
            else:
                self.regions.append(reg)
        else:
            self.regions.append(reg)
        return matched

    def find(self, text, region=None):
        reg = self._default_region(region)
        found = self._screen.find(text, reg)
        self.regions.append(found.box if found is not None else reg)
        return found

    def __getattr__(self, name):
        return getattr(self._screen, name)


def probe(check, screen):
    """Run `check(screen)` and return (result, regions_or_None)."""
    if not isinstance(screen, Screen):
        return check(screen), None
    tracker = _RegionProbe(screen)
    result = check(tracker)
    if tracker.used_image or not tracker.regions:
        return result, None
    return result, tuple(tracker.regions)


@dataclass(frozen=True)
class Line:
    text: str
    box: tuple  # x0, y0, x1, y1 in portrait points, origin top left

    confidence: float | None = field(default=None, compare=False)

    @property
    def center(self):
        x0, y0, x1, y1 = self.box
        return (x0 + x1) / 2, (y0 + y1) / 2

    def inside(self, region):
        x, y = self.center
        x0, y0, x1, y1 = region
        return x0 <= x < x1 and y0 <= y < y1


@dataclass(frozen=True)
class Screen:
    frame: object = field(repr=False)
    lines: tuple
    ocr_ms: float = 0
    geometry: ScreenGeometry | None = None
    ocr_ran: bool = True

    def __post_init__(self):
        if self.geometry is None:
            frame_geom = getattr(self.frame, "geometry", None)
            object.__setattr__(
                self,
                "geometry",
                frame_geom if isinstance(frame_geom, ScreenGeometry) else DEFAULT_GEOMETRY,
            )

    @property
    def arrived_ns(self):
        return self.frame.arrived_ns

    @cached_property
    def image(self):
        return self.frame.portrait()

    def within(self, region=None):
        reg = self.geometry.full_region if region is None else region
        return [line for line in self.lines if line.inside(reg)]

    def text(self, region=None):
        return "\n".join(line.text for line in self.within(region))

    def has(self, pattern, region=None):
        return re.search(pattern, self.text(region), re.I | re.M) is not None

    def find(self, text, region=None):
        """The only line whose text is exactly `text`, else None."""
        found = [line for line in self.within(region) if line.text.strip() == text]
        return found[0] if len(found) == 1 else None


CJK = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
# Chinese-first recognition reads Chinese but shifts English spacing slightly,
# so a session opts in only once a request involves Chinese text.
_languages = None


def use_cjk():
    global _languages
    _languages = ["zh-Hans", "zh-Hant", "en-US"]


WARM_MS = None


def warm():
    """Load the OCR text model before the first real frame. The first request
    costs about 0.4 s and later ones about 0.05 s, so this runs while the phone connects."""
    global WARM_MS
    import time
    from PIL import Image

    start = time.perf_counter()
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (255, 255, 255)).save(buf, "JPEG")
    try:
        recognize(buf.getvalue())
    except Exception:
        return
    WARM_MS = round((time.perf_counter() - start) * 1000)


def recognize(jpeg, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    """OCR one JPEG frame with the selected backend (Apple Vision on macOS, see kestrel.ocr)."""
    from . import ocr

    return ocr.recognize(jpeg, geometry, _languages)
