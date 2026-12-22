"""Session-local structured reads and conditional navigation."""

import base64
from decimal import Decimal
import io
import re

from .geometry import DEFAULT_GEOMETRY, resolve_geometry
from .targeting import find_text_lines, parse_region

STATUS_BAR = DEFAULT_GEOMETRY.status_bar_height


def _geom(s):
    return resolve_geometry(s)


def has(s, text):
    return any(l.text.strip().casefold() == text.strip().casefold() for l in s.lines)


def expect_seen(s, text, before=None):
    """Exact line, or a line that starts with the text and newly appeared or moved.

    "Archived" should confirm a header reading "Archived Chats". It must not accept
    "Not playing" for "Playing", and the tapped row that already read "Archived Chats"
    does not count while it still sits in the same place.
    """
    if has(s, text):
        return True
    needle = text.strip().casefold()
    if len(needle) < 3:
        return False
    pattern = re.compile(re.escape(needle) + r"(?![\w])")

    def leads(line):
        value = line.text.strip().casefold()
        return value.startswith(needle) and bool(pattern.match(value))

    hits = [l for l in s.lines if leads(l)]
    if not hits:
        return False
    if before is None or not getattr(before, "lines", None):
        return True
    old = [l for l in before.lines if leads(l)]
    return any(
        not any(
            o.text == h.text and abs(o.center[0] - h.center[0]) <= 12 and abs(o.center[1] - h.center[1]) <= 12
            for o in old
        )
        for h in hits
    )


def stability_key(s, a):
    geom = _geom(s)
    region = parse_region(a.get("wait_box") or a.get("wait_region"), geometry=geom)
    if region is None:
        region = (0, geom.status_bar_height, geom.width, geom.height)
    return tuple((l.text, *l.center) for l in s.within(region))


def stable(previous, current):
    """A page has settled when nearly every line held its text and place."""
    if len(previous) != len(current):
        return False
    unused = list(current)
    for t, x, y in previous:
        hit = next((u for u in unused if u[0] == t and abs(u[1] - x) <= 3 and abs(u[2] - y) <= 3), None)
        if hit:
            unused.remove(hit)
    return len(unused) <= int(0.15 * len(previous))


def alternatives(s, a):
    geom = _geom(s)
    region = parse_region(a.get("wait_box") or a.get("wait_region"), geometry=geom)
    lines = s.within(region) if region else s.lines
    visible = {line.text.strip().casefold() for line in lines}
    return [name for name in a["any_of"] if name.strip().casefold() in visible]


def menu_label(s, a):
    geom = _geom(s)
    region = parse_region(a.get("wait_box") or a.get("wait_region"), geometry=geom)
    tier, hits = find_text_lines(s, a["expect"], region)
    if tier != "ocr_normalized" or len(hits) != 1:
        return False
    value = hits[0].text.strip()
    return bool(re.match(r"^[•·✓✔›‹←→]\s+", value)) and value[1:].strip().casefold() == a["expect"].strip().casefold()


def satisfied(s, a, before):
    geom = _geom(s)
    if a.get("_menu_label") and menu_label(s, a):
        a = {k: v for k, v in a.items() if k != "expect"}
    if a.get("any_of") and not alternatives(s, a):
        return False
    if a.get("op") == "type" and a.get("expect") == a.get("text"):
        a = {k: v for k, v in a.items() if k != "expect"}
    if a.get("wait_region") or a.get("wait_box"):
        region = parse_region(a.get("wait_box") or a.get("wait_region"), geometry=geom)
        lines = s.within(region)
        visible = {l.text.strip().casefold() for l in lines}
        if not lines or any(
            t.strip().casefold() not in visible
            for t in [*a.get("require", ()), *([a["expect"]] if a.get("expect") else [])]
        ):
            return False
        if a.get("absent", "").casefold() in visible:
            return False
        return not a.get("changed") or (before and s.text(region) != before.text(region))

    exact = a.get("_menu_label") or a.get("_anticipated")
    if a.get("expect") and not (has(s, a["expect"]) if exact else expect_seen(s, a["expect"], before)):
        return False
    if a.get("absent") and (not s.lines or has(s, a["absent"])):
        return False
    if not all(has(s, t) for t in a.get("require", ())):
        return False
    if a.get("changed") and (not s.lines or not before or s.text() == before.text()):
        return False
    return True


def read_rows(s, a):
    geom = _geom(s)
    lines = sorted(
        s.within(parse_region(a.get("region"), geometry=geom) or geom.full_region),
        key=lambda l: (l.center[1], l.center[0]),
    )
    rows = []
    for line in lines:
        if not rows or abs(line.center[1] - rows[-1][0].center[1]) > 10:
            rows.append([])
        rows[-1].append(line)
    return [" ".join(l.text for l in sorted(row, key=lambda l: l.center[0])) for row in rows]


def switches(s):
    """Find iOS switches near the right edge and read on/off from the knob side."""
    import numpy as np

    geom = _geom(s)
    w, h = geom.size
    img = np.asarray(s.image.convert("RGB").resize((w, h)), dtype=np.int16)
    bg_x = max(0, w - 114)
    seg_x0 = max(0, w - 110)
    seg_x1 = max(seg_x0 + 1, w - 2)
    found, run = [], []

    def row_switch(y):
        bg = img[y, bg_x]
        seg = img[y, seg_x0:seg_x1]
        diff = np.abs(seg - bg).sum(axis=1) > 40
        white = seg.min(axis=1) > 225
        runs, start = [], None
        for i, d in enumerate(np.append(diff, False)):
            if d and start is None:
                start = i
            elif not d and start is not None:
                runs.append([start, i - 1])
                start = None
        merged = []
        for r in runs:
            if merged and r[0] - merged[-1][1] <= 32 and white[merged[-1][1] + 1 : r[0]].all():
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        span = next((r for r in merged if 45 <= r[1] - r[0] <= 80), None)
        if span is None:
            return None
        x0, x1 = seg_x0 + span[0], seg_x0 + span[1]
        inner = img[y, x0 : x1 + 1]
        knob = np.flatnonzero(inner.min(axis=1) > 225)
        if len(knob) < 8:
            return None
        rest = np.delete(inner, knob, axis=0)
        green = len(rest) and float(((rest[:, 1] - rest[:, 0] > 40) & (rest[:, 1] - rest[:, 2] > 30)).mean())
        return x0, x1, x0 + knob.mean(), green

    y_start = geom.status_bar_height + 4
    y_end = geom.height - 11
    for y in range(y_start, y_end):
        hit = row_switch(y)
        if hit:
            run.append((y, hit))
            continue
        if 12 <= len(run) <= 40:
            y, (x0, x1, knob, green) = run[len(run) // 2]
            on = knob > (x0 + x1) / 2
            label = min(
                (l for l in s.lines if l.box[2] < x0 and abs(l.center[1] - y) <= 45),
                key=lambda l: abs(l.center[1] - y),
                default=None,
            )
            found.append(
                {
                    "state": "on" if on else "off",
                    "x": round((x0 + x1) / 2),
                    "y": y,
                    "green": round(green, 2),
                    "near": label.text if label else None,
                }
            )
        run = []
    return found


def inspect_frame(s, a, previous, original=None):
    geom = _geom(s)
    result = {"rows": read_rows(s, a)[:100]}
    if previous:
        result["added"] = sorted(set(result["rows"]) - set(read_rows(previous, a)))
        result["removed"] = sorted(set(read_rows(previous, a)) - set(result["rows"]))[:100]
    if "x" in a:
        rect = tuple(a[k] for k in ("x", "y", "to_x", "to_y"))
        if original:
            from PIL import Image

            with Image.open(io.BytesIO(original)) as full:
                scale = max(1, full.width // geom.width)
                crop = full.crop(tuple(n * scale for n in rect)).convert("RGB")
        else:
            crop = s.image.crop(rect)
        result["crop_scale"] = crop.width / (rect[2] - rect[0])
        buf = io.BytesIO()
        crop.save(buf, "JPEG", quality=94)
        result["crop"] = base64.b64encode(buf.getvalue()).decode()
    if a.get("switches"):
        result["switches"] = switches(s)
    if a.get("codes"):
        from . import ocr

        try:
            result["codes"] = ocr.detect_codes(original or s.frame.jpeg)[:12]
        except ocr.OCRUnavailable as exc:
            result["codes"] = []
            result["codes_error"] = f"Code detection is unavailable with the current OCR backend: {exc}"
    return result


def extract(rows, prefix):
    hits = [r[len(prefix) :].strip() for r in rows if r.startswith(prefix)]
    if len(hits) != 1 or not hits[0] or len(hits[0]) > 256:
        raise ValueError("Expected one value")
    return hits[0]


def amount(value):
    m = re.fullmatch(r"(S[$]|[$])?([0-9]+(?:[.][0-9]{1,2})?)", value)
    if not m:
        raise ValueError("Ambiguous value")
    return m[1], Decimal(m[2])


def difference(left, right):
    unit, x = amount(left)
    other, y = amount(right)
    if unit != other:
        raise ValueError("Different units")
    return str(x - y)


def mask_top(s, height):
    from .screen import Screen
    from .video import Frame

    geom = _geom(s)
    image = s.image.copy()
    image.paste((0, 0, 0), (0, 0, image.width, height))
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=94)
    return Screen(
        Frame(s.arrived_ns, buf.getvalue(), geometry=geom),
        tuple(l for l in s.lines if l.box[1] >= height),
        geometry=geom,
    )


def playback_evidence(samples, title):
    """Report only a progressing visible timer next to the requested title."""
    positions = []
    for rows in samples:
        if title not in rows:
            return {"status": "title_missing"}
        times = [r for r in rows if re.fullmatch(r"[0-9]{1,3}:[0-5][0-9]", r)]
        if len(times) != 1:
            return {"status": "timer_ambiguous"}
        minutes, seconds = map(int, times[0].split(":"))
        positions.append(minutes * 60 + seconds)
    advancing = len(positions) > 1 and positions[-1] > positions[0] and positions == sorted(positions)
    return {"status": "timer_advanced" if advancing else "no_progress", "positions": positions}


def visible_state(screen):
    """Report exact markers as observations. Never silently dismiss anything."""
    categories = {
        "authentication": {"face id", "enter passcode", "enter password", "verification code"},
        "network": {"no internet connection", "network error", "you're offline", "offline"},
        "unsaved": {"discard changes", "discard draft", "save draft", "unsaved changes"},
        "permission": {"allow once", "allow while using app", "don’t allow", "don't allow"},
        "interruption": {"incoming call", "slide to answer", "decline call"},
        "pending": {"loading", "sending", "downloading", "please wait", "uploading"},
    }
    visible = {l.text.strip().casefold().rstrip(".…") for l in screen.lines}
    return [name for name, markers in categories.items() if markers & visible]
