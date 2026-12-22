"""One private, on-demand Kestrel iPhone session."""

import time

PROCESS_T0 = time.monotonic()

import asyncio
import base64
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import asdict
import json
import os
from pathlib import Path
import secrets
import select
import sys
import threading

from pymobiledevice3.remote.core_device.hid_service import KEYBOARD_ATTACH_SETTLE_SECONDS

from . import actions, feeds, plans, readback, screen as ocr, visual_check, workflow
from .keyboard_hid import hid_typeable, pasteable, sensitive_field
from .bridge import (
    AppServiceService,
    DeviceInfoService,
    GuardMiss,
    StandbyWatch,
    StillTouch,
    UniversalHIDServiceService,
    UserspaceRsdTunnel,
    bridge,
    connected_bridge,
    detect_geometry,
    enter_all,
    select_display,
    usb_devices,
)
from .config import BUILD, DEFAULT_MS
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry, resolve_geometry
from .recovery_lessons import Lessons
from .screen import Screen, region_p90_diff
from .state import clear_apps, device_lock, paired_device as _paired_device, paired_geometry, read_apps, state_root, write_apps
from .still import still_session
from .targeting import (
    Match,
    Miss,
    SemanticMatch,
    SemanticMiss,
    SemanticQuery,
    find_text_lines,
    matching_lines,
    overlapping_lines,
    parse_region,
    parse_target,
    resolve_semantic_target,
    resolve_target,
    same_content,
)
from .snapshot import (
    RefRegistry,
    ScreenSnapshot,
    build_snapshot,
    crop_control_jpeg,
    format_snapshot_view,
)
from .execution import (
    ActionReceipt,
    CaptureModeManager,
    FastPathPolicy,
    IsolatedAXReader,
    LiveAXManager,
    LoopGuard,
    RevalidationCache,
    ScrollTracker,
    SingleInputDriverGuard,
    evaluate_semantic_expect,
    plan_text_entry,
)
from .action_router import ActionRouter
from .goal_executor import GoalExecutor
from .guards import PreconditionGuard
from .recovery import RecoveryEngine
from .route_memory import RouteMemory, compute_screen_key
from .verifier import TypedCondition, VerificationResult, VerifyRouter, parse_checked_state
from .world_model import WorldModel
from .video import Frame, Video, live_capture_supported
from .wireless import (
    WirelessUnavailable,
    paired_wifi,
    select_transport,
    usb_video,
    warm_wifi_tunnel,
    wifi_video,
)

TEXT_HOLD_NS = 120_000_000
DRIFT_LIMIT_S = 0.9
REACTION_S = 0.6
MARK_WAIT_S = 1.5
SWIPE_PATHS = DEFAULT_GEOMETRY.swipe_paths
_SCROLL_DURATION_S = 0.32
_SCROLL_STEPS = 12
_FOCUS_DELAY_S = 0.18
_REFOCUS_DELAY_S = 0.6
KEYBOARD_SETTLE_S = 0.4
INPUT_FLOOR_S = 0.15
LAUNCH_FLOOR_S = 0.5
FEED_WAIT_S = 0.6
SPARE_WAIT_S = 300
LOCKED = "Unlock the paired phone or close Notification Center before continuing"
STARTUP: dict = {}


class Refused(Exception):
    pass


def paired_device() -> str:
    try:
        return _paired_device()
    except LookupError as exc:
        raise Refused("Missing paired iPhone identity") from exc


def _same_control(snapshot, ctrl):
    """Find `ctrl` again on a later snapshot by AX identity, else by role, label and position."""
    if snapshot is None or ctrl is None:
        return None
    key = getattr(getattr(ctrl, "ax_node", None), "key", None)
    if key is not None:
        for c in snapshot.controls:
            if getattr(getattr(c, "ax_node", None), "key", None) == key:
                return c
    center = ctrl.center
    for c in snapshot.controls:
        if c.role != ctrl.role or c.label != ctrl.label or c.center is None or center is None:
            continue
        if abs(c.center[0] - center[0]) <= 24 and abs(c.center[1] - center[1]) <= 24:
            return c
    return None


# Worker envelope fields have already been consumed by the transport and
# cancellation checks. Never ignore unknown keys or approval/verification data.
ROUTING_METADATA = frozenset({"_marker", "_build", "_progress", "close", "capture"})

# Keys a plain label tap or type may carry and still be routed through the AX world model.
# Anything else (coordinates, near, strict, conditions, visual checks) keeps the OCR path.
AUTO_ROUTE_KEYS = frozenset({
    "op", "label", "region", "text", "clipboard", "multiline", "mode", "expect", "frame",
    "guard", "wait_ms", "_menu_label", "_anticipated",
})


COORD_ROUTE_KEYS = frozenset({"op", "x", "y", "frame", "expect", "guard", "wait_ms"})


def _control_at(snapshot, point):
    """Smallest actionable AX control containing `point`, or None if none or tied."""
    x, y = point
    hits = []
    for c in snapshot.controls:
        box = c.visible_bounds
        if box is None or c.role == "application" or c.source not in ("ax", "fused") or not c.actionable:
            continue
        if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
            hits.append(((box[2] - box[0]) * (box[3] - box[1]), c))
    if not hits:
        return None
    hits.sort(key=lambda h: h[0])
    if len(hits) > 1 and hits[1][0] == hits[0][0] and hits[1][1].visible_bounds == hits[0][1].visible_bounds:
        return None
    return hits[0][1]


def _has_ax_controls(snapshot):
    return "ax" in snapshot.sources_used and any(
        c.source in ("ax", "fused") and c.role != "application" for c in snapshot.controls
    )


_EDITABLE_ROLES = ("text_field", "text_area", "search_field", "secure_text_field")


def _unique_hint(screen, label, region):
    lines = [line for line in getattr(screen, "lines", ())
             if line.text.strip().casefold() == label.strip().casefold()
             and (region is None or line.inside(region))]
    if len(lines) != 1 or (lines[0].confidence is not None and lines[0].confidence < 0.8):
        return None
    return lines[0]


def _list_row(line, geom):
    """A left-aligned row in the body, which may carry a switch that only accessibility can find."""
    x, y = line.center
    return geom.height // 7 < y < geom.height * 0.88 and line.box[0] < geom.width * 0.3


def _field_for_hint(snapshot, screen, label, region):
    """Bind one exact visible hint to one empty, unlabeled editable control."""
    hint = _unique_hint(screen, label, region)
    if hint is None:
        return None
    hits = [c for c in snapshot.controls if c.visible_bounds and hint.inside(c.visible_bounds)
            and c.role in _EDITABLE_ROLES]
    if len(hits) != 1:
        return None
    field = hits[0]
    if (field.source != "fused" or field.secure or field.disagreement or field.label
            or field.external_process or not field.actionable or field.visible is False
            or (field.value and not field.value_matches_placeholder)):
        return None
    return field


def safe_error(exc):
    if isinstance(exc, RuntimeError) and str(exc) == "USB mirror unavailable":
        return "usb_stream_lost"
    if isinstance(exc, RuntimeError) and str(exc) == "Wi-Fi stream unavailable":
        return "wifi_stream_lost"
    if isinstance(exc, Refused):
        return str(exc)
    if isinstance(exc, RuntimeError) and (
        str(exc)
        in {
            "Display inactive",
            "Expected portrait orientation (rot0)",
            "Stale still",
            "Clipboard write unconfirmed",
            "Paste target changed",
            "Session stopped or not owned by this task",
        }
        or str(exc).startswith(("Unsupported portrait display geometry", "Display geometry changed"))
    ):
        return str(exc)
    return type(exc).__name__


async def first_standby(info):
    states = info.standby_state_updates()
    try:
        return await anext(states)
    finally:
        await states.aclose()


async def standby_state(rsd, watch=None):
    state = await watch.state() if isinstance(watch, StandbyWatch) else None
    if state is None:
        async with asyncio.timeout(3), DeviceInfoService(rsd) as info:
            state = await first_standby(info)
    return state


async def unlocked(b, cover_ok=False, *, force_display=True):
    state = await standby_state(b.info.rsd, getattr(b, "watch", None))
    if state.get("standByVisible") is not False or (
        state.get("lockScreenVisible") is not False and not cover_ok
    ):
        raise Refused(LOCKED)
    await b._display(force=force_display)
    return state.get("lockScreenVisible") is not False


async def ready_to_capture(serial) -> ScreenGeometry | None:
    """Answer a locked or dark phone quickly and return its detected ScreenGeometry."""
    with device_lock():
        if serial not in [d.serial for d in await usb_devices()]:
            return None
        async with asyncio.timeout(3), UserspaceRsdTunnel(
            serial=serial, autopair=False, remotepairing_fallback=False
        ) as rsd, DeviceInfoService(rsd) as info:
            return await check_screen(info)


async def check_screen(info, watch=None) -> ScreenGeometry:
    if isinstance(watch, StandbyWatch):
        state = await standby_state(info.rsd, watch)
    else:
        state = await first_standby(info)
    if state.get("lockScreenVisible") is not False or state.get("standByVisible") is not False:
        raise Refused(LOCKED)
    display = select_display(await info.get_display_info())
    if display.get("backlightState") != "activeOn":
        raise Refused("Wake and unlock the paired phone before continuing")
    return ScreenGeometry.from_display_info(display)


def _since(t0):
    return round(1000 * (time.monotonic() - t0))


@asynccontextmanager
async def wired_tunnel(serial):
    async with UserspaceRsdTunnel(
        serial=serial, autopair=False, remotepairing_fallback=False
    ) as rsd:
        if rsd.udid != serial or await select_transport(serial) != "usb":
            raise Refused("USB device changed during capture startup")
        yield rsd


@asynccontextmanager
async def open_phone(serial, still, *, on_frame=None):
    still = still or not live_capture_supported()
    t0 = time.monotonic()
    route = await select_transport(serial)
    STARTUP["route_ms"] = _since(t0)
    if route == "usb" and (still or os.getenv("KESTREL_USB_CAPTURE") == "avfoundation"):
        STARTUP["engine"] = "still" if still else "avfoundation"
        t = time.monotonic()
        detected = await ready_to_capture(serial)
        STARTUP["check_ms"] = _since(t)
        t = time.monotonic()
        async with bridge(
            attach_keyboard=not still,
            expected_device=serial,
            still=still,
            geometry=detected or paired_geometry(),
            on_frame=on_frame,
        ) as b:
            STARTUP["capture_ms"] = _since(t)
            STARTUP["open_ms"] = _since(t0)
            yield route, b
        return
    with device_lock():
        t = time.monotonic()
        tunnel = wired_tunnel if route == "usb" else paired_wifi
        STARTUP["engine"] = "still" if still else "mirror"
        async with tunnel(serial) as rsd, AsyncExitStack() as stack:
            STARTUP["tunnel_ms"] = _since(t)
            t = time.monotonic()
            info, watch = await enter_all(stack, DeviceInfoService(rsd), StandbyWatch(DeviceInfoService(rsd)))
            async with asyncio.timeout(5):
                geometry = await check_screen(info, watch)
            STARTUP["check_ms"] = _since(t)
            t = time.monotonic()
            if still:
                capture_cm = still_session(rsd, geometry=geometry, on_frame=on_frame)
            elif route == "usb":
                capture_cm = usb_video(rsd, geometry=geometry, on_frame=on_frame)
            else:
                capture_cm = wifi_video(rsd, geometry=geometry, on_frame=on_frame)
            touch = nullcontext(StillTouch(rsd)) if still else UniversalHIDServiceService(rsd)
            capture_stack = AsyncExitStack()
            await stack.enter_async_context(capture_stack)

            async def input_side():
                apps = await stack.enter_async_context(AppServiceService(rsd))
                hid = await capture_stack.enter_async_context(touch)
                keyboard = None if still else await hid.create_keyboard_service()
                return apps, hid, keyboard, time.monotonic()

            video_side, inputs = await asyncio.gather(
                enter_all(capture_stack, capture_cm), input_side(), return_exceptions=True
            )
            for item in (video_side, inputs):
                if isinstance(item, BaseException):
                    raise item
            (source,), (apps, hid, keyboard, attached) = video_side, inputs
            async with connected_bridge(
                rsd,
                info,
                source,
                still=still,
                attach_keyboard=not still,
                apps=apps,
                hid=hid,
                watch=watch,
                geometry=geometry,
            ) as b:
                if keyboard is not None:
                    b.keyboard = keyboard
                    b.keyboard_ready_at = attached + max(0, KEYBOARD_SETTLE_S - KEYBOARD_ATTACH_SETTLE_SECONDS)

                active_capture_stack = capture_stack
                active_still = still

                async def _release_capture() -> None:
                    nonlocal active_capture_stack
                    await active_capture_stack.aclose()
                    active_capture_stack = AsyncExitStack()
                    await stack.enter_async_context(active_capture_stack)

                async def _open_capture(target_mode: str) -> str:
                    nonlocal active_still
                    want_still = target_mode == "still"
                    new_cm = (
                        still_session(rsd, geometry=geometry, on_frame=on_frame)
                        if want_still
                        else (
                            usb_video(rsd, geometry=geometry, on_frame=on_frame)
                            if route == "usb"
                            else wifi_video(rsd, geometry=geometry, on_frame=on_frame)
                        )
                    )
                    new_touch = nullcontext(StillTouch(rsd)) if want_still else UniversalHIDServiceService(rsd)
                    new_source, new_hid = await enter_all(active_capture_stack, new_cm, new_touch)
                    new_surface = None if want_still else await new_hid.active_touchscreen_service_id()
                    new_keyboard = None if want_still else await new_hid.create_keyboard_service()
                    b.video = new_source
                    b.hid = new_hid
                    b.surface = new_surface
                    b.keyboard = new_keyboard
                    b.keyboard_ready_at = (
                        time.monotonic() + max(0, KEYBOARD_SETTLE_S - KEYBOARD_ATTACH_SETTLE_SECONDS)
                        if new_keyboard is not None
                        else None
                    )
                    active_still = want_still
                    return "still" if active_still else "video"

                b._release_capture = _release_capture
                b._open_capture = _open_capture
                STARTUP["capture_ms"] = _since(t)
                STARTUP["open_ms"] = _since(t0)
                yield route, b


def wants_cjk(a):
    return any(
        (isinstance(v, str) and ocr.CJK.search(v))
        or (k == "steps" and isinstance(v, list) and any(isinstance(st, dict) and wants_cjk(st) for st in v))
        for k, v in a.items()
    )


def target_line(s, args):
    label = args.get("label")
    if not label:
        return None
    geom = resolve_geometry(s)
    _, hits = find_text_lines(s, label, parse_region(args.get("region"), geometry=geom))
    return hits[0] if len(hits) == 1 else None


def guard_for(previous, args, geometry: ScreenGeometry | None = None):
    geom = geometry or resolve_geometry(previous)
    target = parse_target(args, geometry=geom)
    if args.get("op") == "type" and not target.label and not target.near:
        # Typing into a focused field: a blinking cursor or new message must not stop it.
        return lambda s: not target.guard or workflow.has(s, target.guard)

    if args.get("op") == "swipe" and not target.strict and not target.navigation:

        def swipe_guard(s):
            if "authentication" in workflow.visible_state(s):
                return False
            return not target.guard or workflow.has(s, target.guard)

        return swipe_guard

    def guard(s):
        return isinstance(resolve_target(target, s, previous), Match)

    return guard


def check_typing_target(screen, point):
    if ("authentication" in workflow.visible_state(screen)
            or any(sensitive_field(line.text) for line in overlapping_lines(screen, point, pad=8))):
        raise GuardMiss("handoff_required")


def _match_app(pairs, qf):
    exact = [pair for pair in pairs if pair[0].casefold() == qf or pair[1].casefold() == qf]
    if len(exact) == 1:
        return exact[0][1], None
    if len(exact) > 1:
        return None, ("ambiguous_app", exact[:8])
    sub = [pair for pair in pairs if qf in pair[0].casefold() or qf in pair[1].casefold()]
    if len(sub) == 1:
        return sub[0][1], None
    if len(sub) > 1:
        return None, ("ambiguous_app", sub[:8])
    return None, ("app_not_found", [])


def item_changed(before, after, match, guard=None):
    import difflib
    import numpy as np

    if before is None or after is None or not match.text:
        return False
    geom = resolve_geometry(after)
    dx = dy = 0
    if guard:
        old_g, new_g = before.find(guard), after.find(guard)
        if old_g is None or new_g is None:
            return False
        dx, dy = (round(n - o) for n, o in zip(new_g.center, old_g.center))
    want = (match.point[0] + dx, match.point[1] + dy)
    if not any(
        abs(l.center[0] - want[0]) <= 8
        and abs(l.center[1] - want[1]) <= 8
        and difflib.SequenceMatcher(None, l.text.casefold(), match.text.casefold()).ratio() >= 0.8
        for l in after.lines
    ):
        return False
    x0, y0, x1, y1 = match.box
    cx, half_w = (x0 + x1) / 2, max(28, (x1 - x0) / 2 + 4)
    box = [
        int(v)
        for v in (max(0, cx - half_w), max(0, y0 - 90), min(geom.width, cx + half_w), min(geom.height, y1 + 14))
    ]
    try:
        old = np.asarray(before.image.convert("L"), dtype=np.int16)[box[1] : box[3], box[0] : box[2]]
        later = np.asarray(after.image.convert("L"), dtype=np.int16)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    if old.size == 0:
        return False
    counts = []
    for sx in (dx - 1, dx, dx + 1):
        for sy in (dy - 1, dy, dy + 1):
            if box[0] + sx < 0 or box[1] + sy < 0 or box[2] + sx > later.shape[1] or box[3] + sy > later.shape[0]:
                continue
            new = later[box[1] + sy : box[3] + sy, box[0] + sx : box[2] + sx]
            counts.append(int((np.abs(old - new) > 40).sum()))
    return bool(counts) and min(counts) >= 48


def failure_detail(reason, previous, screen, args):
    import difflib

    geom = resolve_geometry(screen)
    if reason == "target_not_found" and args.get("label"):
        want = args["label"].casefold()
        scored = sorted(
            ((difflib.SequenceMatcher(None, want, l.text.casefold()).ratio(), l) for l in screen.lines),
            key=lambda item: -item[0],
        )
        close = [[l.text, round(l.center[0]), round(l.center[1])] for r, l in scored[:4] if r >= 0.6]
        return {"closest": close} if close else None
    if reason == "content_changed" and previous is not None:
        sb = geom.status_bar_height
        old = {l.text for l in previous.lines if l.center[1] >= sb}
        new = {l.text for l in screen.lines if l.center[1] >= sb}
        return {"added": sorted(new - old)[:6], "removed": sorted(old - new)[:6]}
    if reason in ("field_unverified", "field_moved") and args.get("field_box"):
        box = args["field_box"]
        inside = [
            [l.text, None if l.confidence is None else round(l.confidence, 2)]
            for l in screen.lines
            if readback.overlaps(l.box, box)
        ]
        return {"field_lines": inside[:6], "want": args.get("text")}
    if reason == "context_unverified" and args.get("guard"):
        region = tuple(args.get("context_box", geom.full_region))
        hits = [l for l in screen.within(region) if l.text.strip() == args["guard"]]
        header = (0, geom.status_bar_height, geom.width, geom.height // 7)
        observed = [{"text": l.text[:80], "box": list(map(round, l.box))}
                    for l in screen.within(header)[:5]]
        return {"guard_matches": len(hits), "context_box": list(region),
                "observed_header": observed,
                "hint": "Compare the visible recipient with the intended name. Include the whole header "
                        "in context_box. Keep the exact name even if OCR adds an icon. Stop if unclear."}
    return None


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _swipe_coords(args, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    if all(k in args for k in ("x", "y", "to_x", "to_y")):
        return args["x"], args["y"], args["to_x"], args["to_y"]
    return geometry.swipe_paths[args["direction"]]


def layout_still(a, b, tol=1.0, *, over_video=False):
    sb = resolve_geometry(a).status_bar_height
    maps = []
    for s in (a, b):
        seen = {}
        for line in s.lines:
            if line.center[1] >= sb:
                seen.setdefault(line.text, []).append(line)
        maps.append({k: v[0] for k, v in seen.items() if len(v) == 1})
    old, new = maps
    shared = old.keys() & new.keys()
    if not shared:
        return not old and not new
    if len(shared) < 0.6 * max(len(old), len(new)):
        return False
    moved = sorted(
        max(abs(old[k].center[0] - new[k].center[0]), abs(old[k].center[1] - new[k].center[1])) for k in shared
    )
    if not over_video:
        return moved[-1] <= tol
    return moved[len(moved) // 2] <= tol and moved[int(0.8 * (len(moved) - 1))] <= 2.5


def same_view(a, b):
    geom = resolve_geometry(b)
    return region_p90_diff(a.frame.thumb, b.frame.thumb, geometry=geom) <= 3 and layout_still(a, b)


async def await_reaction(video, before, after, limit_s):
    if getattr(video, "still", False) is True:
        return after, None
    if not all(isinstance(s, Screen) and isinstance(s.frame, Frame) for s in (before, after)):
        return after, None
    if not same_view(before, after):
        return after, True
    deadline = time.monotonic() + limit_s
    current = after
    while (left := deadline - time.monotonic()) > 0:
        try:
            current = await asyncio.to_thread(video.screen, current.arrived_ns, max(0.05, left))
        except TimeoutError:
            break
        if not same_view(before, current):
            return current, True
    return current, False


def _line_fields(screen):
    return {
        "low_confidence": {
            i: round(line.confidence, 2)
            for i, line in enumerate(screen.lines[:80])
            if line.confidence is not None and line.confidence < 0.9
        },
        "truncated": len(screen.lines) > 80,
        "lines": [[line.text, *map(round, line.center)] for line in screen.lines][:80],
    }


async def preview(video, screen, *, typing=False, regions=None, fast=False, launch=False):
    if getattr(video, "still", False) is True:
        return screen
    if launch:
        quiet_ns = 100_000_000
        limit_s = 0.85
    elif fast:
        quiet_ns = 50_000_000
        limit_s = 0.16
    elif typing:
        quiet_ns = 220_000_000
        limit_s = 0.55
    else:
        quiet_ns = 80_000_000
        limit_s = 0.50
    begin = time.monotonic()
    deadline = begin + limit_s
    drift_deadline = deadline if fast else begin + max(limit_s, DRIFT_LIMIT_S)
    drifting = False
    reference = screen
    text_settle = not typing and not launch
    held_since = None
    geom = resolve_geometry(screen)
    while time.monotonic() < (drift_deadline if drifting else deadline):
        try:
            latest = await asyncio.to_thread(video.screen, screen.arrived_ns)
        except TimeoutError:
            return screen
        if region_p90_diff(reference.frame.thumb, latest.frame.thumb, regions, geometry=geom) > 3:
            reference = latest
            drifting = layout_still(screen, latest, 3.0) and not layout_still(screen, latest)
            if text_settle and latest.lines and layout_still(screen, latest, over_video=True):
                held_since = screen.arrived_ns if held_since is None else held_since
                if latest.arrived_ns - held_since >= max(quiet_ns, TEXT_HOLD_NS):
                    return latest
            else:
                held_since = None
        elif not layout_still(reference, latest):
            reference = latest
            held_since = None
            drifting = True
        elif latest.arrived_ns - reference.arrived_ns >= quiet_ns:
            return latest
        screen = latest
    return screen


class Session:
    def __init__(self, device, serial=None, *, require_engine_approval: bool = False):
        self.device = device
        self.serial = serial
        self.require_engine_approval = require_engine_approval
        self._apps_disk = False
        self._stages = {}
        self.token = None
        self.previous = None
        self.stop_reason = lambda: None
        self._deadline = None
        self._in_batch = False
        self._fast_preview = False
        self._skip_preview = False
        self._defer_image = False
        self._apps_cache = None
        self.last_launch = None
        self.search = None
        self.progress = None
        self.proof = None
        self._ax_proof = None
        self.lessons = Lessons()
        self.history = []
        self.device.interactive_mode = True
        self.session_id = secrets.token_hex(4)
        self.cover_open = False
        self.refs = RefRegistry()
        self.ax_reader = IsolatedAXReader()
        self.live_ax = LiveAXManager(self.ax_reader)
        self.fast_path = FastPathPolicy()
        self.reval_cache = RevalidationCache()
        self.scroll_tracker = ScrollTracker(self.geometry)
        self.loop_guard = LoopGuard()
        self.input_guard = SingleInputDriverGuard("hid")
        self._input_generation = 0
        self.world = WorldModel(self.geometry)
        self.verifier = VerifyRouter()
        self.guard = PreconditionGuard(self.verifier)
        self.recovery = RecoveryEngine(
            self.verifier, input_guard=self.input_guard, loop_guard=self.loop_guard
        )
        self.route_memory = RouteMemory()
        self.action_router = ActionRouter(device=self.device, input_guard=self.input_guard)
        self.goal_executor = GoalExecutor(
            world=self.world,
            guard=self.guard,
            router=self.action_router,
            verifier=self.verifier,
            recovery=self.recovery,
            route_memory=self.route_memory,
            loop_guard=self.loop_guard,
            scroll_tracker=self.scroll_tracker,
            refs=self.refs,
        )
        initial_mode = "still" if getattr(getattr(self.device, "video", None), "still", False) is True else "video"
        self.capture_manager = CaptureModeManager(initial_mode)
        self._live_ax_start_task: asyncio.Task | None = None
        self._route_note: str | None = None

    def start_live_ax(self, *, transport: str = "unknown") -> None:
        """Start AX notifications alongside capture so the first read can use a fresh push."""
        if os.getenv("KESTREL_LIVE_AX", "1") == "0":
            return
        rsd = getattr(getattr(self.device, "info", None), "rsd", None)
        if rsd is None or self.live_ax.subscription_active:
            return
        if self._live_ax_start_task is not None and not self._live_ax_start_task.done():
            return
        self._live_ax_start_task = asyncio.create_task(
            self.live_ax.start(rsd, self.world, transport=transport, geometry=self.geometry)
        )

    async def aclose(self):
        task, self._live_ax_start_task = self._live_ax_start_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.live_ax.stop()
        self.refs.invalidate()
        self.reval_cache.invalidate("session_closed")

    def _note_input_dispatched(self, reason: str = "input") -> int:
        gen = self.world.advance_input_generation(reason)
        self._input_generation = gen
        self.live_ax.mark_input()
        return gen

    def _sync_goal_input(self) -> None:
        """Sync session and live AX counters after GoalExecutor advances world.input_generation."""
        self._input_generation = self.world.input_generation
        self.live_ax.mark_input()

    async def switch_capture_mode(self, target_mode: str) -> dict:
        """Switch between Mirror video and still capture inside a live session without tearing down the tunnel."""
        if target_mode not in ("video", "still"):
            raise Refused(f"Unsupported capture mode: {target_mode}")
        if target_mode == "video" and not live_capture_supported():
            raise Refused("Continuous video is unavailable on this system. Use still capture.")
        if target_mode == self.capture_manager.current_mode:
            return {"switched": False, "mode": target_mode}
        release = getattr(self.device, "_release_capture", None)
        opener = getattr(self.device, "_open_capture", None)
        if release is None or opener is None:
            raise Refused("Close the current capture session before switching modes")

        async def _refresh_after_switch():
            screen = await asyncio.to_thread(self.device.video.screen)
            self.previous = screen
            self.token = secrets.token_hex(8)
            self.world.ingest_frame(
                screen,
                frame_id=self.token,
                capture_mode=target_mode,  # type: ignore[arg-type]
                rebuild_snapshot=True,
            )
            return screen

        info = await self.capture_manager.switch_mode(
            target_mode,  # type: ignore[arg-type]
            release_stream=release,
            open_mode=opener,
            refresh_screen=_refresh_after_switch,
        )
        self.reval_cache.invalidate("capture_mode_switched")
        return info

    async def _refresh_world(
        self,
        need_ocr: bool = False,
        *,
        ax_hint: str | None = None,
        transport: str = "unknown",
    ) -> ScreenSnapshot:
        """Refresh WorldModel using live AX subscription (or polling) + latest visual frame."""
        b = self.device
        geom = self.geometry
        rsd = getattr(getattr(b, "info", None), "rsd", None)

        # Consult RouteMemory: skip AX probes on screens already proven to have no AX coverage
        skip_ax_by_route = False
        if ax_hint is None and self.world.snapshot is not None:
            bundle_id = self.world.snapshot.app.get("bundle_id") or self.last_launch
            hint = self.route_memory.lookup(bundle_id, compute_screen_key(self.world.snapshot))
            if hint is not None and hint.ax_coverage == "none" and hint.successes >= 1:
                skip_ax_by_route = True

        self.world.set_expected_bundle(self.last_launch)
        ax_tree = None
        if rsd is not None and ax_hint != "off" and not skip_ax_by_route:
            mode = "snapshot" if ax_hint == "snapshot" else "dump"
            ax_tree, _ = await self.live_ax.get_fresh_tree(
                rsd,
                self.world,
                transport=transport,
                geometry=geom,
                mode=mode,
            )

        # Capturing a frame does NOT force OCR when AX already covers the screen and OCR wasn't requested.
        ax_covers_screen = ax_tree is not None and len(ax_tree.nodes) > 3 and not ax_tree.truncated
        frame_id = self.token or secrets.token_hex(8)
        screen = None
        raw_frame_getter = (
            b.video.latest_frame
            if hasattr(b.video, "latest_frame") and callable(b.video.latest_frame)
            else (b.video.frame if hasattr(b.video, "frame") and callable(b.video.frame) else None)
        )
        if not need_ocr and ax_covers_screen and raw_frame_getter is not None:
            raw_frame = await asyncio.to_thread(raw_frame_getter)
            self.world.ingest_frame(
                raw_frame,
                frame_id=frame_id,
                capture_mode=self.capture_manager.current_mode,
                ocr_ran=False,
                rebuild_snapshot=False,
            )
        else:
            screen = await asyncio.to_thread(b.video.screen)

        snap = build_snapshot(
            observation_seq=self.refs.next_seq(),
            input_generation=self._input_generation,
            frame_id=frame_id,
            geometry=geom,
            ax_tree=ax_tree,
            screen=screen,
            expected_bundle=self.last_launch,
        )
        self.refs.record(snap)
        self.world.set_expected_bundle(self.last_launch)
        self.world.ingest_snapshot(
            snap,
            ax_tree=ax_tree,
            screen=screen,
            capture_mode=self.capture_manager.current_mode,
        )
        self.reval_cache.sync_context(
            app_bundle=snap.app.get("bundle_id"),
            modal_state=snap.modal_state,
            geometry=snap.geometry,
            input_generation=self._input_generation,
        )
        return snap

    async def _build_structured_snapshot(
        self, screen, *, ax_hint=None, view="elements", transport="unknown", after_ns=None,
    ):
        decision = self.fast_path.decide(
            op="observe",
            view=view,
            ax_hint=ax_hint,
            bundle_id=self.last_launch,
        )
        self.world.set_expected_bundle(self.last_launch)
        ax_tree = None
        ax_fallback_code = None
        rsd = getattr(getattr(self.device, "info", None), "rsd", None)
        if decision.read_ax and rsd is not None:
            mode = "dump" if decision.mode == "subscribed_dump" else "snapshot"
            ax_tree, ax_fallback_code = await self.live_ax.get_fresh_tree(
                rsd,
                self.world,
                transport=transport,
                geometry=self.geometry,
                after_ns=after_ns,
                mode=mode,
            )
        snap = build_snapshot(
            observation_seq=self.refs.next_seq(),
            input_generation=self._input_generation,
            frame_id=self.token,
            geometry=self.geometry,
            ax_tree=ax_tree,
            screen=screen,
            expected_bundle=self.last_launch,
        )
        self.refs.record(snap)
        self.world.set_expected_bundle(self.last_launch)
        self.world.ingest_snapshot(
            snap,
            ax_tree=ax_tree,
            screen=screen,
            capture_mode=self.capture_manager.current_mode,
        )
        self.reval_cache.sync_context(
            app_bundle=snap.app.get("bundle_id"),
            modal_state=snap.modal_state,
            geometry=snap.geometry,
            input_generation=self._input_generation,
        )
        return snap, ax_fallback_code

    @property
    def geometry(self) -> ScreenGeometry:
        return resolve_geometry(self.device)

    def _stage(self, name, t0):
        self._stages[name] = self._stages.get(name, 0) + 1000 * (time.monotonic() - t0)

    async def _installed_apps(self, fresh=False):
        if fresh or self._apps_cache is None:
            cached = None if fresh or not self.serial else read_apps(self.serial)
            if cached:
                self._apps_cache, self._apps_disk = cached, True
                return self._apps_cache
            async with asyncio.timeout(8):
                apps = await self.device.apps.list_apps(
                    include_hidden_apps=False, include_internal_apps=False
                )
            self._apps_cache = [
                (app.get("name") or "", app.get("bundleIdentifier") or "")
                for app in apps
                if app.get("bundleIdentifier")
            ]
            self._apps_disk = False
            if self.serial:
                write_apps(self.serial, self._apps_cache)
        return self._apps_cache

    async def _resolve_bundle(self, a):
        if a.get("bundle"):
            return a["bundle"], None
        qf = a["app"].strip().casefold()
        found = _match_app(await self._installed_apps(), qf)
        if found[1] and self._apps_disk:
            found = _match_app(await self._installed_apps(fresh=True), qf)
        return found

    def _remaining(self, default):
        if self._deadline is None:
            return default
        return max(0.15, min(default, self._deadline - time.monotonic()))

    async def _next_screen(self, since_ns, timeout):
        video = self.device.video
        if getattr(video, "still", False) is True:
            return await asyncio.to_thread(video.screen, since_ns)
        return await asyncio.to_thread(video.screen, since_ns, timeout)

    def _uses_lazy_video(self) -> bool:
        video = getattr(self.device, "video", None)
        return (
            isinstance(video, Video)
            and bool(getattr(video, "lazy_ocr", False))
            and getattr(video, "still", False) is not True
            and os.getenv("KESTREL_LAZY_OCR", "1") != "0"
        )

    async def _raw_screen(self, since_ns=None, timeout=None):
        """Grab a frame-backed Screen without running Vision OCR when lazy OCR is enabled."""
        video = self.device.video
        if self._uses_lazy_video():
            return await asyncio.to_thread(video.raw_screen, since_ns, timeout)
        if since_ns is None:
            return await asyncio.to_thread(video.screen)
        return await self._next_screen(since_ns, timeout)

    async def _ensure_ocr_screen(self, screen):
        """Lazily run Vision OCR on a raw Screen only when an OCR fallback or overlay check needs it."""
        if screen is None or getattr(screen, "ocr_ran", True):
            return screen
        video = self.device.video
        frame = getattr(screen, "frame", None)
        if isinstance(video, Video) and frame is not None:
            return await asyncio.to_thread(video.recognize_frame, frame)
        return await asyncio.to_thread(video.screen)

    def _screen_with_ax_update(self, snap: ScreenSnapshot, ctrl, fresh_node) -> ScreenSnapshot:
        """Build a lightweight updated ScreenSnapshot from a single-RTT AX attribute read."""
        from dataclasses import replace as _replace
        from .snapshot import _distinct_value_vs_placeholder

        val, ph, val_is_ph = _distinct_value_vs_placeholder(
            fresh_node.value, fresh_node.placeholder, fresh_node.label
        )
        updated_ctrl = _replace(
            ctrl,
            value=None if ctrl.secure else val,
            placeholder=ph,
            value_matches_placeholder=val_is_ph,
            enabled=fresh_node.enabled if fresh_node.enabled is not None else ctrl.enabled,
            visible=fresh_node.visible if fresh_node.visible is not None else ctrl.visible,
            focused=fresh_node.focused if fresh_node.focused is not None else ctrl.focused,
            selected=fresh_node.selected if fresh_node.selected is not None else ctrl.selected,
            ax_node=fresh_node,
        )
        new_controls = tuple(updated_ctrl if c.ref == ctrl.ref else c for c in snap.controls)
        now_ns = time.monotonic_ns()
        new_ts = dict(snap.timestamps)
        new_ts["built_ns"] = now_ns
        new_ts["ax_arrived_ns"] = now_ns
        seq = self.refs.next_seq()
        return _replace(
            snap,
            observation_id=f"s{seq}",
            observation_seq=seq,
            input_generation=self._input_generation,
            frame_id=self.token,
            controls=new_controls,
            timestamps=new_ts,
        )

    async def _wait_screen(self, screen, check, timeout_s):
        """Return the first screen passing `check` within `timeout_s`, else the newest seen."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while not check(screen) and time.monotonic() < deadline:
            since = getattr(screen, "arrived_ns", None) or time.monotonic_ns()
            try:
                screen = await self._next_screen(since, max(0.05, deadline - time.monotonic()))
            except TimeoutError:
                break
        return screen

    async def _auto_route(self, a):
        """Route a plain label tap or type through the AX world model when one AX control matches.

        Returns `(args, note)`. `note` is "ax" when routed, "ocr:<reason>" when it stays on the
        OCR path, or None when routing does not apply. Routing never widens what the OCR path
        allows: consequential or sensitive labels, still capture and unusual arguments stay put.
        """
        if a.get("op") not in ("tap", "type") or plans.semantic_target(a):
            return a, None
        coord = a["op"] == "tap" and "x" in a and "y" in a and not a.get("label")
        if not coord and not a.get("label"):
            return a, None
        if os.getenv("KESTREL_AUTO_AX", "1") == "0":
            return a, "ocr:disabled"
        if set(a) - ROUTING_METADATA - (COORD_ROUTE_KEYS if coord else AUTO_ROUTE_KEYS):
            return a, "ocr:args"
        label = a.get("label")
        if label and sensitive_field(label):
            return a, "ocr:sensitive_label"
        if coord:
            point = (a["x"], a["y"])
            # Coordinates were chosen on a frame. Only route when that frame is the latest one.
            if self.previous is None or (a.get("frame") and a["frame"] != self.token):
                return a, "ocr:stale_frame"
        b = self.device
        if getattr(b.video, "still", False) is True:
            return a, "ocr:still_capture"
        if getattr(getattr(b, "info", None), "rsd", None) is None:
            return a, "ocr:no_ax"
        geom = self.geometry
        snap, ax_error = self.refs.latest, None
        # A vision-only observation or an empty transition is not evidence that an
        # entire app lacks accessibility. Never carry it across screens.
        arrived = (snap.timestamps.get("ax_arrived_ns") if snap else None) or 0
        max_cache_ms = getattr(self.live_ax, "quiet_subscription_ms", self.live_ax.stale_subscription_ms)
        vis_state = self.world.visual_state
        cache_window_ms = (
            max_cache_ms
            if (vis_state is not None and vis_state.input_generation == self._input_generation and vis_state.stable)
            else self.live_ax.stale_subscription_ms
        )
        screen = None
        if (snap is None or snap.input_generation != self._input_generation
                or not _has_ax_controls(snap)
                or time.monotonic_ns() - arrived > cache_window_ms * 1e6):
            # A fresh tree costs about a second on the phone. Coordinates need none, and text
            # that is visible exactly once is tapped from the pixels in well under that.
            if coord:
                return a, "ocr:coordinates"
            screen = await self._raw_screen()
            if a["op"] == "tap":
                seen = await self._ensure_ocr_screen(screen)
                line = _unique_hint(seen, label, parse_region(a.get("region"), geometry=geom))
                if line is not None and not _list_row(line, geom):
                    return a, "ocr:visible_text"
            snap, ax_error = await self._build_structured_snapshot(screen, view="elements")
        if not _has_ax_controls(snap):
            if ax_error:
                return a, "ocr:ax_unavailable"
            return a, "ocr:no_ax_controls"
        if coord:
            ctrl = _control_at(snap, point)
            if ctrl is None:
                return a, "ocr:no_control_at_point"
            if ctrl.disagreement and not ctrl.can_recheck_ax:
                return a, "ocr:source_disagreement"
            if ctrl.label and sensitive_field(ctrl.label):
                return a, "ocr:sensitive_label"
            routed = {k: v for k, v in a.items() if k not in ("x", "y", "frame")}
            # Tap the agent's exact point. A row's center can do something different from its checkbox.
            routed.update(ref=ctrl.ref, _auto_routed=True, _tap_point=point, _frame_guard=True)
            return routed, "ax"
        region = parse_region(a.get("region"), geometry=geom)
        query = SemanticQuery(exact_label=label, region=region)
        for attempt in range(2):
            res = resolve_semantic_target(
                query, snap, registry=self.refs, geometry=geom,
                live_tap=a["op"] == "tap", match_row_title=a["op"] == "tap",
            )
            if a["op"] != "type":
                break
            if isinstance(res, SemanticMiss):
                if res.reason != "target_not_found":
                    break
            elif res.control.source in ("ax", "fused") and res.control.role in _EDITABLE_ROLES:
                break

            # A chat or feed can have a large, truncated explicit tree. Its
            # visible composer may exist only in the subscription's compact tree.
            # Unlabeled editable fields need a lazy OCR check to match their placeholder hint.
            hint_screen = self.world.latest_screen
            if hint_screen is not None and not getattr(hint_screen, "ocr_ran", True):
                has_unlabeled = any(
                    c.source in ("ax", "fused")
                    and c.role in _EDITABLE_ROLES
                    and not c.label
                    and c.visible is not False
                    for c in snap.controls
                )
                if has_unlabeled:
                    hint_screen = await self._ensure_ocr_screen(hint_screen)
            field = _field_for_hint(snap, hint_screen, label, region)
            if field is not None:
                routed = {k: v for k, v in a.items() if k not in ("label", "frame", "_menu_label", "_anticipated")}
                routed.update(ref=field.ref, _auto_routed=True, _visual_hint=label)
                return routed, "ax"
            if attempt or self.stop_reason():
                break
            screen = await asyncio.to_thread(b.video.screen)
            if _unique_hint(screen, label, region) is None:
                break
            prior_bundle = snap.app.get("bundle_id")
            self.live_ax.prefer_dump(prior_bundle)
            snap, ax_error = await self._build_structured_snapshot(
                screen, ax_hint="dump", after_ns=snap.timestamps.get("ax_arrived_ns") or 0,
            )
            if ax_error or not _has_ax_controls(snap):
                return a, "ocr:ax_unavailable" if ax_error else "ocr:no_ax_controls"
            if prior_bundle and snap.app.get("bundle_id") != prior_bundle:
                return a, "ocr:source_disagreement"
        if isinstance(res, SemanticMiss):
            return a, f"ocr:{res.reason}"
        ctrl = res.control
        if ctrl.source not in ("ax", "fused"):
            return a, "ocr:vision_only"
        if ctrl.label and sensitive_field(ctrl.label):
            return a, "ocr:sensitive_label"
        if a["op"] == "type" and ctrl.role not in _EDITABLE_ROLES:
            return a, "ocr:not_editable"
        if a["op"] == "type" and ctrl.value and not ctrl.value_matches_placeholder:
            # The OCR path types at the cursor. The semantic path refuses to replace text.
            return a, "ocr:field_has_value"
        routed = {k: v for k, v in a.items() if k not in ("label", "frame", "_menu_label", "_anticipated")}
        routed.update(ref=ctrl.ref, _auto_routed=True)
        return routed, "ax"

    async def snapshot(self, screen, start, timing=None, *, frame_id=None):
        t = time.monotonic()
        if not await unlocked(self.device, self.cover_open, force_display=False):
            self.cover_open = False
        self._stage("final_check", t)
        self.previous = screen
        self.token = frame_id or secrets.token_hex(8)
        stages, self._stages = self._stages, {}
        stages = {k: round(v) for k, v in stages.items()}
        if isinstance(screen.frame, Frame):
            stages["frame_age"] = round((time.monotonic_ns() - screen.arrived_ns) / 1e6)
            stages["ocr"] = round(screen.ocr_ms)
        mirror = getattr(self.device.video, "mirror", None)
        if _number(getattr(mirror, "stalls", None)):
            stages[
                "usb_stalls" if getattr(self.device.video, "wired", False) is True else "wifi_stalls"
            ] = mirror.stalls
        if _number(getattr(self.device, "rechecks", None)):
            stages["guard_rechecks"] = self.device.rechecks
        source = getattr(screen.frame, "source_ns", None)
        if isinstance(source, int):
            stages["source_age_ms"] = round((time.monotonic_ns() - source) / 1e6)
            stages["static_repeat"] = source != screen.arrived_ns
        decoder = getattr(mirror, "_transcoder", None)
        if isinstance(getattr(decoder, "peak_queue", None), int):
            stages["decoder_peak"] = decoder.peak_queue
            stages["decoder_pending"] = decoder._inq.qsize()
        t = time.monotonic()
        encoded = {} if self._defer_image else {"jpeg": base64.b64encode(screen.frame.jpeg).decode()}
        stages["encode_ms"] = round(1000 * (time.monotonic() - t), 2)
        geom = resolve_geometry(screen, self.geometry)
        ocr_ran = getattr(screen, "ocr_ran", True)
        if ocr_ran:
            warnings = workflow.visible_state(screen) if screen.lines else ["no_readable_text"]
        else:
            snap_int = list(self.world.snapshot.interruptions) if self.world.snapshot is not None else []
            warnings = snap_int
        return {
            "stages": stages,
            "frame": self.token,
            "session": self.session_id,
            "received_ns": screen.arrived_ns,
            "launch_hint": self.last_launch,
            "warnings": warnings,
            "size": [geom.width, geom.height],
            "point_scale": geom.point_scale,
            "ms": round(1000 * (time.monotonic() - start)),
            "timing": asdict(timing) if timing else None,
            **_line_fields(screen),
            **encoded,
        }

    async def _live_header(self, rsd, snapshot, a):
        """Re-read the conversation header element behind a reviewed send, in one round trip."""
        ctrl = readback.ax_header_anchor(snapshot, a, geometry=self.geometry) if snapshot else None
        if rsd is None or ctrl is None or ctrl.ax_node is None or ctrl.ax_node.translation is None:
            return None
        fresh, _ = await self.ax_reader.read_element_state(rsd, ctrl.ax_node, timeout_s=1.2)
        return fresh

    async def add_lines(self, result):
        """Fill in the text of a result whose frame has not been read yet.

        Lazy OCR skips reading between steps. The agent still needs the text of the frame
        it is handed, or it spends another call to get it.
        """
        screen = self.previous
        if (result.get("frame") != self.token or result.get("lines") or screen is None
                or getattr(screen, "ocr_ran", True) or not isinstance(screen.frame, Frame)):
            return
        self.previous = screen = await self._ensure_ocr_screen(screen)
        result.update(_line_fields(screen))

    async def withheld(self, reason, start, *, candidates=(), args=None):
        screen = await asyncio.to_thread(self.device.video.screen)
        previous = self.previous
        data = await self.snapshot(screen, start)
        data.update(
            error=reason,
            phase="guard",
            executed=False,
            recoverable=True,
            recovery="Input withheld. Inspect this fresh frame and replan.",
        )
        if candidates:
            data["candidates"] = [list(c) for c in candidates]
        detail = failure_detail(reason, previous, screen, args or {})
        if detail:
            data["detail"] = detail
        return data

    def _make_locator(self, target, previous, *, in_batch=False, scope=None):
        state = {"match": None, "miss": None, "pending": None, "pending_ns": None}

        def was_stationary(res):
            if previous is None:
                return False
            if abs(res.shifted[0]) > 4 or abs(res.shifted[1]) > 4:
                return False
            if res.method in (
                "visual_static",
                "ocr_static",
                "strict_point",
                "strict_detail",
                "strict_banner",
                "anchor_static",
                "layout_static",
                "scoped_point",
                "navigation",
            ):
                return True
            if res.text:
                _, prev_hits = find_text_lines(previous, res.text, target.region)
                return any(
                    abs(line.center[0] - res.point[0]) <= 5 and abs(line.center[1] - res.point[1]) <= 5
                    for line in prev_hits
                )
            return False

        def locate(screen):
            risks = set(workflow.visible_state(screen))
            if "authentication" in risks:
                raise GuardMiss("handoff_required")
            res = (
                readback.protected_target(previous, screen, scope)
                if scope
                else resolve_target(target, screen, previous)
            )
            if scope and isinstance(res, Miss):
                state["miss"] = res
                raise GuardMiss(res.reason)
            if isinstance(res, Miss):
                state["miss"] = res
                state["pending"] = None
                return None
            if target.op == "type":
                check_typing_target(screen, res.point)
            is_live_frame = isinstance(getattr(screen, "frame", None), Frame)
            if is_live_frame and not was_stationary(res):
                prev_pt = state["pending"]
                if (
                    prev_pt is None
                    or abs(res.point[0] - prev_pt[0]) > 3
                    or abs(res.point[1] - prev_pt[1]) > 3
                ):
                    state["pending"] = res.point
                    state["pending_ns"] = screen.arrived_ns
                    return None
                if screen.arrived_ns - state["pending_ns"] < 80_000_000:
                    return None
            if target.op == "type":
                state["before"] = screen
            state["match"] = res
            state["screen"] = screen
            return res.point

        return locate, state

    async def _run_scroll_until(self, a, start, *, fast_preview=False):
        b = self.device
        geom = self.geometry
        until = a["until"]
        region = parse_region(a.get("region"), geometry=geom)
        max_swipes = int(a.get("max_swipes", 5))
        x1, y1, x2, y2 = _swipe_coords(a, geometry=geom)
        swipe_guard = guard_for(self.previous, a, geometry=geom)

        screen = await asyncio.to_thread(b.video.screen, time.monotonic_ns() - 100_000_000)
        if not swipe_guard(screen):
            return await self.withheld("guard_changed", start)
        _, existing = find_text_lines(screen, until, region)
        if existing:
            data = await self.snapshot(screen, start)
            data.update(
                executed=False,
                verified=True,
                swipes=0,
                found_at=[round(existing[0].center[0]), round(existing[0].center[1])],
            )
            return data

        collected = workflow.read_rows(screen, a) if a.get("collect") else []
        previews = []
        swipes = 0
        timing = None
        end_of_list = False
        found = None

        async def stopped(reason):
            result = await self.withheld(reason, start)
            result.update(previews=previews, executed=bool(swipes), swipes=swipes, verified=False)
            if swipes:
                result["recovery"] = "Partial scroll. Inspect current position before continuing."
            return result

        for attempt in range(1, max_swipes + 1):
            reason = self.stop_reason()
            if reason:
                return await stopped(reason)
            before = screen
            deadline = None

            def ready(s):
                nonlocal deadline
                now = time.monotonic()
                if deadline is None:
                    deadline = now + self._remaining(0.30)
                if self.stop_reason():
                    return True
                _, hits = find_text_lines(s, until, region)
                return bool(hits) or now >= deadline

            try:
                timing = await b.swipe(
                    x1,
                    y1,
                    x2,
                    y2,
                    guard=swipe_guard,
                    ready=ready,
                    duration=a.get("duration_ms", 320) / 1000,
                    steps=_SCROLL_STEPS,
                    guard_timeout=self._remaining(0.6),
                )
            except GuardMiss:
                return await stopped(self.stop_reason() or "guard_changed")
            swipes = attempt
            screen = await preview(b.video, b.last, fast=True)
            previews.append(base64.b64encode(screen.frame.jpeg).decode())
            if a.get("collect"):
                collected.extend(workflow.read_rows(screen, a))
            _, hits = find_text_lines(screen, until, region)
            if hits:
                found = hits[0]
                break
            if (
                region_p90_diff(before.frame.thumb, screen.frame.thumb, geometry=geom) <= 2
                and before.lines == screen.lines
            ):
                end_of_list = True
                break

        if found is None and not fast_preview:
            screen = await preview(b.video, screen, fast=True)
            _, hits = find_text_lines(screen, until, region)
            found = hits[0] if hits else None
        data = await self.snapshot(screen, start, timing)
        if previews and previews[-1] == data["jpeg"]:
            previews.pop()
        data["previews"] = previews
        if collected:
            collected.extend(workflow.read_rows(screen, a))
            data["rows"] = list(dict.fromkeys(collected))[:300]
        data.update(executed=swipes > 0, verified=found is not None, swipes=swipes)
        if found is not None:
            data["found_at"] = [round(found.center[0]), round(found.center[1])]
        else:
            if end_of_list:
                data["no_progress"] = True
            data.update(
                error="expectation_missed",
                phase="result",
                recoverable=True,
                recovery="Target not visible after scrolling. Inspect the returned frame.",
            )
        return data

    async def _pick(self, a, start):
        b, x, y = self.device, a["x"], a["y"]
        geom = self.geometry
        want = a["value"].strip().casefold()
        if not workflow.has(self.previous or await asyncio.to_thread(b.video.screen), a["guard"]):
            return await self.withheld("guard_changed", start)
        for _ in range(a.get("max_swipes", 8)):
            s = await asyncio.to_thread(b.video.screen)
            if not workflow.has(s, a["guard"]):
                return await self.withheld("guard_changed", start)
            hits = [
                l
                for l in s.lines
                if abs(l.center[0] - x) <= 60 and (l.text.strip().casefold().split() or [""])[0] == want
            ]
            hit = min(hits, key=lambda l: abs(l.center[1] - y), default=None)
            if hit and abs(hit.center[1] - y) <= 12:
                data = await self.snapshot(s, start)
                data.update(executed=True, verified=True, evidence="matched")
                return data
            if hit:
                y1, y2 = hit.center[1], y
            else:
                column = [l for l in s.lines if abs(l.center[0] - x) <= 60]
                current = min(column, key=lambda l: abs(l.center[1] - y), default=None)
                direction = a.get("direction", "up")
                head = (current.text.split() or [""])[0] if current else ""
                if head.isdigit() and want.isdigit():
                    direction = "up" if int(want) > int(head) else "down"
                rows = 3 if not (head.isdigit() and want.isdigit()) else min(6, max(1, abs(int(want) - int(head))))
                step = -35 * rows if direction == "up" else 35 * rows
                y1, y2 = y, y + step
            y_min, y_max = geom.status_bar_height + 4, geom.home_indicator_top
            y1, y2 = (min(y_max, max(y_min, v)) for v in (y1, y2))
            await b.swipe(x, y1, x, y2, guard=lambda _: True, ready=lambda _: True, duration=0.7, steps=28)
            await asyncio.sleep(0.5)
        s = await asyncio.to_thread(b.video.screen)
        data = await self.snapshot(s, start)
        data.update(
            executed=True,
            verified=False,
            evidence="missed",
            error="expectation_missed",
            recoverable=True,
            recovery="Inspect the wheel. Values move; do not replay blindly.",
        )
        return data

    async def series(self, a):
        images, rows, records = [], [], []
        sample = a["op"] == "sample"
        step = {"op": "observe"} if sample else {k: v for k, v in a.items() if k != "count"}
        seen = []
        data = {}
        for i in range(a.get("count", 3)):
            if self.stop_reason():
                if i and "jpeg" in data:
                    images.append(data.pop("jpeg"))
                data = await self.withheld(self.stop_reason(), time.monotonic())
                break
            if i:
                if sample:
                    await asyncio.sleep(a.get("interval_ms", 750) / 1000)
                else:
                    step["frame"] = self.token
                if "jpeg" in data:
                    images.append(data.pop("jpeg"))
            try:
                data = await self.run(step)
            except Exception as exc:
                data = {
                    "error": safe_error(exc),
                    "phase": self.device.phase,
                    "uncertain": self.device.phase in ("input", "result"),
                    "cause": type(exc.__cause__).__name__ if exc.__cause__ else None,
                    "mirror_error": getattr(self.device.video, "mirror_error", None)
                    if isinstance(self.device.video, Video) else None,
                    "verified": False,
                }
                break
            if sample or a.get("collect"):
                rows.append(workflow.read_rows(self.previous, a)[:80])
            if not sample and self.previous and self.previous.lines:
                state = self.previous.text()
                if state in seen and not data.get("error"):
                    data.update(error="repeated_screen", recoverable=True, verified=False)
                seen.append(state)
            if set(data.get("warnings", [])) - {"pending", "no_readable_text"}:
                data.setdefault("error", "handoff_required")
            records.append({k: data.get(k) for k in ("executed", "verified", "error")})
            if data.get("error"):
                break
        data.update(
            previews=images, samples=rows, attempts=records, executed=any(r["executed"] for r in records)
        )
        if sample and a.get("label") and not data.get("error"):
            data["playback"] = workflow.playback_evidence(rows, a["label"])
            data["verified"] = data["playback"]["status"] == "timer_advanced"
            data["evidence"] = data["playback"]["status"]
        if not sample:
            data.update(
                swipes=sum(bool(r["executed"]) for r in records),
                verified=all(r["verified"] for r in records) and not data.get("error"),
            )
        return data

    async def run(self, a):
        self._route_note = None
        data = await self._run_op(a)
        if self._route_note and isinstance(data, dict):
            data["routed"] = self._route_note
        # A pending uncertain touch blocks new input until a fresh observation. An explicit observe
        # that returned a screen is that observation, so the agent can replan from it.
        if a.get("op") == "observe" and not data.get("error") and data.get("frame"):
            self.input_guard.reconcile_after_observation()
        return data

    async def _run_op(self, a):
        a = plans.checked_expectation(a)
        if wants_cjk(a):
            ocr.use_cjk()
        b, op = self.device, a["op"]
        geom = self.geometry
        in_batch = self._in_batch
        fast_preview = self._fast_preview
        skip_preview = self._skip_preview
        start = time.monotonic()
        self._stages = {}
        if isinstance(b.video, Video):
            b.video.wake()
        if op in ("tap", "type", "swipe", "control", "launch", "goal", "set_all") and self.input_guard.uncertain_touch_pending:
            out = await self.withheld("uncertain_touch_unreconciled", start, args=a)
            out["recovery"] = "An earlier input had an uncertain outcome. Observe, check whether it took effect, then replan."
            out["next_call"] = {"op": "observe"}
            return out
        b.phase = "preflight"
        proof, self.proof = self.proof, None
        ax_proof, self._ax_proof = self._ax_proof, None
        pending, self.search = self.search, None
        ax_scoped_verified = False
        if a.get("_reviewed_frame"):
            if self.token != a["_reviewed_frame"] or self.previous is None:
                return await self.withheld("stale_frame", start)
            from .targeting import same_content
            sig_review = tuple(a.get(k) for k in ("field_box", "context_box", "guard", "text", "x", "y"))
            scoped_review = (op == "tap" and "field_box" in a and a.get("_engine_approved")
                             and readback.header_scope(self.previous, a))
            ax_proof_match = (
                op == "tap"
                and "field_box" in a
                and ax_proof is not None
                and ax_proof[0] == self.token
                and ax_proof[1] == sig_review
            )
            if ax_proof_match:
                _, _, proof_ctrl, proof_snap = ax_proof
                current_raw = await self._raw_screen(time.monotonic_ns())
                rsd_rev = getattr(getattr(b, "info", None), "rsd", None)
                fresh_field = None
                if (
                    proof_ctrl is not None
                    and proof_ctrl.ax_node is not None
                    and proof_ctrl.ax_node.translation is not None
                    and rsd_rev is not None
                ):
                    fresh_field, _ = await self.ax_reader.read_element_state(
                        rsd_rev, proof_ctrl.ax_node, timeout_s=1.2
                    )
                fresh_header = await self._live_header(rsd_rev, proof_snap, a)
                ax_check = readback.protected_target_ax(
                    self.previous, current_raw, a, proof_snap, fresh_field=fresh_field, fresh_header=fresh_header
                )
                if isinstance(ax_check, Miss) and ax_check.reason == "ax_unavailable":
                    current_ocr = await self._ensure_ocr_screen(current_raw)
                    prev_ocr = await self._ensure_ocr_screen(self.previous)
                    ax_check = readback.protected_target_ax(
                        prev_ocr, current_ocr, a, proof_snap, fresh_field=fresh_field, fresh_header=fresh_header
                    )
                if isinstance(ax_check, Miss):
                    return await self.withheld("approval_context_changed", start)
                ax_scoped_verified = True
            else:
                current = await asyncio.to_thread(b.video.screen, time.monotonic_ns())
                prev_for_review = await self._ensure_ocr_screen(self.previous)
                unchanged = (readback.stable_header(prev_for_review, current, a) if scoped_review
                             else same_content(prev_for_review, current))
                if (not unchanged
                        or "authentication" in workflow.visible_state(current)):
                    return await self.withheld("approval_context_changed", start)
        if op in ("launch", "control"):
            self.lessons.launch(None)
        elif op in ("tap", "type", "swipe"):
            self.lessons.reset()
        if getattr(b.video, "still", False) is True and (
            op == "type" or a.get("action") in (*actions.KEYS, "search", "paste", "drag")
        ):
            out = await self.withheld("requires_video_keyboard_or_drag", start)
            out["recovery"] = (
                "Still capture cannot type or drag. Switch this session with observe(capture=video), "
                "then run only the unfinished steps."
            )
            out["next_call"] = {"op": "observe", "capture": "video"}
            return out
        if self.last_launch and op in ("control", "tap", "swipe", "inspect"):
            self.last_launch = None
        if a.get("changed") and self.previous is None:
            return {"error": "baseline_required", "executed": False, "recoverable": True}
        if op == "sample" or "count" in a:
            return await self.series(a)
        t = time.monotonic()
        observe_since = None
        if (
            op == "observe"
            and getattr(b.video, "media_active", False) is True
            and b.keyboard is not None
            and b.keyboard_ready_at is None
        ):
            observe_since = time.monotonic_ns()
        await unlocked(b, self.cover_open)
        geom = self.geometry
        self._stage("state", t)
        timing = None
        if (
            b.keyboard is None
            and op != "launch"
            and "frame" not in a
            and getattr(b.video, "still", False) is not True
        ):
            t = time.monotonic()
            await b.prepare_keyboard()
            await asyncio.sleep(KEYBOARD_SETTLE_S)
            self._stage("keyboard", t)
        ready_at = _number(getattr(b, "keyboard_ready_at", None))
        if ready_at is not None:
            b.keyboard_ready_at = None
            if op != "launch" and ready_at > time.monotonic():
                t = time.monotonic()
                await asyncio.sleep(ready_at - time.monotonic())
                self._stage("keyboard", t)
        if op == "inspect":
            label = await b.has_label(a["label"]) if "label" in a else None
            current = await asyncio.to_thread(b.video.screen)
            original = b.video.original if getattr(b.video, "still", False) is True else None
            result = await asyncio.to_thread(workflow.inspect_frame, current, a, self.previous, original)
            if label is not None:
                result["accessibility_label"] = "present" if label else "unknown"
            result.update(await self.snapshot(current, start))
            if a.get("ref") or a.get("crop_ref"):
                snap = self.refs.latest
                if snap is None or snap.input_generation != self._input_generation:
                    snap, _ = await self._build_structured_snapshot(current, view="elements")
                target_ref = a.get("crop_ref") or a.get("ref")
                try:
                    ctrl, re_res = self.refs.resolve_ref(target_ref, snap)
                    result["control"] = ctrl.to_compact_dict()
                    result["re_resolved"] = re_res
                    if a.get("subtree"):
                        result["subtree"] = [n.to_compact_dict() for n in snap.subtree(ctrl.ref)]
                    if a.get("crop_ref"):
                        crop_b64, crop_err = crop_control_jpeg(current, ctrl)
                        if crop_b64:
                            result["crop"] = crop_b64
                        elif crop_err:
                            result["crop_error"] = crop_err
                except Exception as exc:
                    result["control_error"] = getattr(exc, "code", "unknown_reference")
                    result["control_detail"] = str(exc)
            result["history"] = list(self.history)
            return result
        if op == "read_clipboard":
            async with actions.PasteboardService(b.info.rsd) as service:
                text = await service.get_text()
            return {"clipboard": None if text is None else text[:4000], "truncated": bool(text and len(text) > 4000)}
        if op == "pick":
            return await self._pick(a, start)
        if op == "apps":
            names = await self._installed_apps()
            return {
                "apps": [list(pair) for pair in names if a["query"].casefold() in str(pair).casefold()][:20]
            }

        bundle = None
        if op == "launch":
            bundle, app_err = await self._resolve_bundle(a)
            if app_err:
                reason, candidates = app_err
                data = {
                    "error": reason,
                    "phase": "preflight",
                    "executed": False,
                    "recoverable": True,
                    "recovery": "Pass the exact bundle ID or installed app name.",
                }
                if candidates:
                    data["candidates"] = [list(c) for c in candidates]
                return data

        prev_screen = self.previous
        scoped = op == "tap" and "field_box" in a
        if scoped or op == "verify_field":
            signature = tuple(a.get(k) for k in ("field_box", "context_box", "guard", "text", "x", "y"))
            if not self.token or self.token != a.get("frame") or in_batch:
                return await self.withheld("stale_frame", start)
            if op == "verify_field":
                rsd_vf = getattr(getattr(b, "info", None), "rsd", None)
                current_raw = await self._raw_screen()
                ax_checked = None
                ax_snap = None
                field_ctrl = None
                fresh_field = None
                if rsd_vf is not None and getattr(b.video, "still", False) is not True:
                    cached_snap = self.refs.latest
                    arrived_vf = (cached_snap.timestamps.get("ax_arrived_ns") if cached_snap else None) or 0
                    vf_cache_ms = getattr(self.live_ax, "quiet_subscription_ms", 15000.0)
                    if (
                        cached_snap is not None
                        and cached_snap.input_generation == self._input_generation
                        and _has_ax_controls(cached_snap)
                        and time.monotonic_ns() - arrived_vf <= vf_cache_ms * 1e6
                    ):
                        ax_snap = cached_snap
                    else:
                        ax_snap, _ = await self._build_structured_snapshot(current_raw, view="elements")
                    if ax_snap is not None and _has_ax_controls(ax_snap):
                        field_ctrl = readback.ax_field_control(ax_snap, a["field_box"], geometry=geom)
                        if (
                            field_ctrl is not None
                            and field_ctrl.ax_node is not None
                            and field_ctrl.ax_node.translation is not None
                        ):
                            fresh_field, _ = await self.ax_reader.read_element_state(
                                rsd_vf, field_ctrl.ax_node, timeout_s=1.2
                            )
                        fresh_header = await self._live_header(rsd_vf, ax_snap, a)
                        ax_checked = readback.protected_target_ax(
                            prev_screen, current_raw, a, ax_snap, fresh_field=fresh_field,
                            fresh_header=fresh_header,
                        )
                        if not isinstance(ax_checked, Miss):
                            self.lessons.record(current_raw, a, None)
                            data = await self.snapshot(current_raw, start)
                            self.proof = (self.token, signature)
                            self._ax_proof = (self.token, signature, field_ctrl, ax_snap)
                            return dict(
                                data,
                                executed=False,
                                verified=True,
                                evidence="field_and_control_stable",
                                verify_source="ax_state",
                            )
                        if ax_checked.reason != "ax_unavailable":
                            self.lessons.record(current_raw, a, ax_checked.reason)
                            return await self.withheld(ax_checked.reason, start, args=a)
                # Lazy OCR fallback when AX lacks the field value or header anchor.
                current = await self._ensure_ocr_screen(current_raw)
                prev_ocr = await self._ensure_ocr_screen(prev_screen)
                if ax_snap is not None and field_ctrl is not None:
                    # AX has the field, only header anchor needed OCR; still trust AX for draft text.
                    ax_retry = readback.protected_target_ax(
                        prev_ocr, current, a, ax_snap, fresh_field=fresh_field, fresh_header=fresh_header
                    )
                    if not isinstance(ax_retry, Miss):
                        self.lessons.record(current, a, None)
                        data = await self.snapshot(current, start)
                        self.proof = (self.token, signature)
                        self._ax_proof = (self.token, signature, field_ctrl, ax_snap)
                        return dict(
                            data,
                            executed=False,
                            verified=True,
                            evidence="field_and_control_stable",
                            verify_source="ax_state",
                        )
                checked = readback.protected_target(prev_ocr, current, a)
                self.lessons.record(current, a, checked.reason if isinstance(checked, Miss) else None)
                if isinstance(checked, Miss):
                    return await self.withheld(checked.reason, start, args=a)
                data = await self.snapshot(current, start)
                self.proof = (self.token, signature)
                return dict(data, executed=False, verified=True, evidence="field_and_control_stable")
            approved = bool(a.get("_engine_approved")) if self.require_engine_approval else bool(a.get("_engine_approved") or a.get("authorized"))
            if not a.get("strict") or not approved or proof != (self.token, signature):
                return await self.withheld("field_verification_required", start)
            if (
                scoped
                and ax_proof is not None
                and ax_proof[0] == self.token
                and ax_proof[1] == signature
            ):
                if not ax_scoped_verified:
                    _, _, proof_ctrl, proof_snap = ax_proof
                    current_raw = await self._raw_screen(time.monotonic_ns())
                    rsd_tap = getattr(getattr(b, "info", None), "rsd", None)
                    fresh_field = None
                    if (
                        proof_ctrl is not None
                        and proof_ctrl.ax_node is not None
                        and proof_ctrl.ax_node.translation is not None
                        and rsd_tap is not None
                    ):
                        fresh_field, _ = await self.ax_reader.read_element_state(
                            rsd_tap, proof_ctrl.ax_node, timeout_s=1.2
                        )
                    fresh_header = await self._live_header(rsd_tap, proof_snap, a)
                    ax_check = readback.protected_target_ax(
                        prev_screen, current_raw, a, proof_snap, fresh_field=fresh_field,
                        fresh_header=fresh_header,
                    )
                    if isinstance(ax_check, Miss) and ax_check.reason == "ax_unavailable":
                        current_ocr = await self._ensure_ocr_screen(current_raw)
                        prev_ocr = await self._ensure_ocr_screen(prev_screen)
                        ax_check = readback.protected_target_ax(
                            prev_ocr, current_ocr, a, proof_snap, fresh_field=fresh_field,
                            fresh_header=fresh_header,
                        )
                    if isinstance(ax_check, Miss):
                        return await self.withheld(ax_check.reason, start, args=a)
                self.input_guard.begin_touch("hid")
                self._note_input_dispatched("verified_tap_ax")
                if hasattr(b, "tap_fast"):
                    timing = await b.tap_fast(a["x"], a["y"])
                else:
                    timing = await b.tap(a["x"], a["y"], guard=lambda _s: True, ready=lambda _s: True)
                if self._uses_lazy_video():
                    await asyncio.sleep(0.25)
                post_screen = await self._raw_screen(time.monotonic_ns())
                data = await self.snapshot(post_screen, start, timing)
                data.update(
                    executed=True,
                    verified=False,
                    outcome="check_separately_do_not_replay",
                    evidence="unchecked",
                    resolved={"point": [a["x"], a["y"]], "method": "scoped_point_ax"},
                )
                self.history = (self.history + [{"op": "tap", "frame": self.token, "verified": False}])[-12:]
                return data
        fast_mode = bool(a.get("fast", os.getenv("KESTREL_SPEED", "fast").lower() != "strict")) and not a.get("strict")
        if op == "observe" and a.get("view") in ("elements", "changes_since", "combined") and not any(
            a.get(k) for k in ("expect", "absent", "require", "changed", "stable_ms", "any_of", "verify_box")
        ):
            view_mode = a["view"]
            prev_snap = (
                self.refs.get_snapshot(a["since_observation"])
                if a.get("since_observation")
                else self.refs.latest
            )
            ax_hint = a.get("ax")
            rsd = getattr(getattr(b, "info", None), "rsd", None)
            t_obs = time.monotonic()
            if ax_hint == "only" and rsd is not None:
                ax_tree, ax_fallback = await self.live_ax.get_fresh_tree(
                    rsd, self.world, transport="unknown", geometry=geom, mode="dump"
                )
                screen = None if ax_tree is not None else await asyncio.to_thread(b.video.screen)
            elif rsd is not None and ax_hint != "off":
                mode = "snapshot" if ax_hint == "snapshot" else "dump"
                ax_task = self.live_ax.get_fresh_tree(
                    rsd, self.world, transport="unknown", geometry=geom, mode=mode
                )
                vis_task = self._raw_screen()
                (ax_tree, ax_fallback), screen = await asyncio.gather(ax_task, vis_task)
                if screen is not None and not getattr(screen, "ocr_ran", True):
                    self.world.ingest_frame(
                        screen,
                        capture_mode=self.capture_manager.current_mode,
                        ocr_ran=False,
                        rebuild_snapshot=False,
                    )
                    ax_sparse = ax_tree is None or len(ax_tree.nodes) <= 3
                    if ax_sparse or self.world.needs_lazy_ocr() == "unexpected_banner_pixels":
                        screen = await self._ensure_ocr_screen(screen)
            else:
                ax_tree, ax_fallback = None, None
                screen = await asyncio.to_thread(b.video.screen)
            self._stage("observe_concurrent", t_obs)
            struct_snap = build_snapshot(
                observation_seq=self.refs.next_seq(),
                input_generation=self._input_generation,
                frame_id=secrets.token_hex(8),
                geometry=geom,
                ax_tree=ax_tree,
                screen=screen,
                expected_bundle=self.last_launch,
            )
            self.refs.record(struct_snap)
            self.world.set_expected_bundle(self.last_launch)
            self.world.ingest_snapshot(
                struct_snap,
                ax_tree=ax_tree,
                screen=screen,
                capture_mode=self.capture_manager.current_mode,
            )
            self.reval_cache.sync_context(
                app_bundle=struct_snap.app.get("bundle_id"),
                modal_state=struct_snap.modal_state,
                geometry=struct_snap.geometry,
                input_generation=self._input_generation,
            )
            if screen is not None:
                prev_defer = self._defer_image
                if view_mode in ("elements", "changes_since") or a.get("include_image") is False:
                    self._defer_image = True
                try:
                    data = await self.snapshot(screen, start, frame_id=struct_snap.frame_id)
                finally:
                    self._defer_image = prev_defer
            else:
                self.token = struct_snap.frame_id
                data = {
                    "stages": {k: round(v) for k, v in self._stages.items()},
                    "frame": self.token,
                    "session": self.session_id,
                    "size": [geom.width, geom.height],
                    "point_scale": geom.point_scale,
                    "ms": round(1000 * (time.monotonic() - start)),
                    "warnings": [],
                }
            data.update(executed=False, verified=True)
            view_payload = format_snapshot_view(struct_snap, view=view_mode, previous=prev_snap)
            if ax_fallback:
                view_payload["ax_fallback"] = ax_fallback
            view_payload["live_ax"] = self.live_ax.telemetry()
            data.update(view_payload)
            if view_mode in ("elements", "changes_since"):
                data.pop("jpeg", None)
            return data

        if (
            op == "observe"
            and not a.get("view")
            and not any(
                a.get(k)
                for k in (
                    "expect",
                    "absent",
                    "require",
                    "changed",
                    "stable_ms",
                    "any_of",
                    "verify_box",
                    "collect",
                    "mask_top",
                    "source_box",
                )
            )
            and self._uses_lazy_video()
        ):
            since_obs = observe_since if observe_since is not None else (
                time.monotonic_ns() if self._in_batch else None
            )
            raw_obs = await self._raw_screen(since_obs)
            self.world.ingest_frame(
                raw_obs,
                capture_mode=self.capture_manager.current_mode,
                ocr_ran=False,
                rebuild_snapshot=False,
            )
            if self.world.needs_lazy_ocr() == "unexpected_banner_pixels":
                raw_obs = await self._ensure_ocr_screen(raw_obs)
                self.world.ingest_frame(
                    raw_obs,
                    capture_mode=self.capture_manager.current_mode,
                    ocr_ran=True,
                    rebuild_snapshot=False,
                )
            prev_defer = self._defer_image
            if a.get("include_image") is False:
                self._defer_image = True
            try:
                data = await self.snapshot(raw_obs, start)
            finally:
                self._defer_image = prev_defer
            data.update(executed=False, verified=False, evidence="unchecked")
            return data

        if op == "set_all":
            goal_res = await self.goal_executor.execute_set_all(
                a,
                refresh=self._refresh_world,
                stop_check=self.stop_reason,
                mark_input=self._sync_goal_input,
            )
            final_vis = self.world.latest_screen if hasattr(self.world.latest_screen, "lines") else await asyncio.to_thread(b.video.screen)
            snap_data = await self.snapshot(final_vis, start)
            return {**snap_data, **goal_res, "frame": snap_data["frame"]}

        if op == "goal":
            goal_payload = dict(a)
            if "goal_action" in goal_payload:
                goal_payload["action"] = goal_payload.pop("goal_action")
            goal_res = await self.goal_executor.execute_single_goal(
                goal_payload,
                refresh=self._refresh_world,
                mark_input=self._sync_goal_input,
            )
            final_vis = self.world.latest_screen if hasattr(self.world.latest_screen, "lines") else await asyncio.to_thread(b.video.screen)
            snap_data = await self.snapshot(final_vis, start)
            return {**snap_data, **goal_res, "frame": snap_data["frame"]}

        if op in ("tap", "type") and not plans.semantic_target(a):
            try:
                a, self._route_note = await self._auto_route(a)
            except (TimeoutError, RuntimeError) as exc:
                # A failed AX read never blocks the OCR path.
                self._route_note = f"ocr:{type(exc).__name__}"
            if self._route_note == "ocr:source_disagreement":
                return await self.withheld("source_disagreement", start, args=a)
        if plans.semantic_target(a):
            if "frame" in a and a["frame"] != self.token:
                return await self.withheld("stale_frame", start)
            t_snap = time.monotonic()
            active_snap = self.refs.latest
            if active_snap is None or active_snap.input_generation != self._input_generation:
                current_vis = await self._raw_screen()
                active_snap, _ = await self._build_structured_snapshot(current_vis, view="elements")
            snap_ms = (time.monotonic() - t_snap) * 1000.0
            if "authentication_prompt" in active_snap.interruptions:
                return await self.withheld("handoff_required", start, args=a)
            query = SemanticQuery(
                ref=a.get("ref"),
                role=a.get("role"),
                exact_label=a.get("exact_label"),
                label=a.get("label"),
                identifier=a.get("identifier"),
                state=a.get("state"),
                within=a.get("within"),
                region=parse_region(a.get("region"), geometry=geom),
                index=a.get("index"),
            )
            live_tap = op == "tap" and not a.get("strict") and not a.get("_reviewed_frame")
            sem_res = resolve_semantic_target(query, active_snap, registry=self.refs, geometry=geom,
                                              live_tap=live_tap)
            if isinstance(sem_res, SemanticMiss) and sem_res.reason == "source_disagreement":
                # AX and the video frame disagree, usually because the frame lags a transition AX
                # already reports. Wait for one newer frame and re-fuse once before giving up.
                t_fresh = time.monotonic()
                try:
                    fresh_vis = await asyncio.to_thread(b.video.screen, time.monotonic_ns())
                except TimeoutError:
                    fresh_vis = None
                if fresh_vis is not None:
                    active_snap, _ = await self._build_structured_snapshot(fresh_vis, view="elements")
                    sem_res = resolve_semantic_target(query, active_snap, registry=self.refs, geometry=geom)
                snap_ms += (time.monotonic() - t_fresh) * 1000.0
            if isinstance(sem_res, SemanticMiss):
                receipt = ActionReceipt(
                    op=op,
                    status="withheld",
                    outcome="withheld",
                    chosen_source="fused" if "ax" in active_snap.sources_used else "vision",
                    target={k: a[k] for k in ("ref", "role", "exact_label", "identifier", "within") if k in a},
                    state_before=active_snap.safe_diagnostic_summary(),
                    state_after=active_snap.safe_diagnostic_summary(),
                    stage_ms={"snapshot": snap_ms},
                    reason=sem_res.reason,
                    recovery="Observe again or choose one of the ranked alternatives.",
                )
                out = await self.withheld(sem_res.reason, start, args=a)
                out["alternatives"] = list(sem_res.alternatives)
                out["receipt"] = receipt.to_dict()
                return out

            ctrl = sem_res.control
            if op == "type" and (ctrl.secure or sensitive_field(ctrl.label)):
                return await self.withheld("handoff_required", start, args=a)

            expect_val = {"absent": a["absent"]} if "absent" in a else a.get("expect")
            typed_expect = TypedCondition.from_dict(expect_val) if isinstance(expect_val, dict) else None
            # A routed tap on a toggle or an unselected tab checks its own result through AX.
            implicit = False
            if a.get("_auto_routed") and op == "tap" and expect_val is None:
                state = parse_checked_state(ctrl) if ctrl.role in ("switch", "checkbox") else None
                if state is not None:
                    expect_val, implicit = {"checked": not state}, True
                elif ctrl.role == "tab" and ctrl.selected is False:
                    expect_val, implicit = {"selected": True}, True
                if implicit:
                    typed_expect = TypedCondition.from_dict(expect_val)

            # Already-satisfied short-circuit for explicit typed control state expectations (e.g. switch already off)
            if (
                typed_expect is not None
                and op == "tap"
                and any(getattr(typed_expect, k) is not None for k in ("checked", "value_equals", "selected"))
                and not a.get("strict")
            ):
                already = self.verifier.evaluate(typed_expect, self.world, target_control=ctrl)
                if already.met:
                    cur_vis = self.world.latest_screen if hasattr(self.world.latest_screen, "lines") else await asyncio.to_thread(b.video.screen)
                    data = await self.snapshot(cur_vis, start)
                    data.update(
                        outcome="already_satisfied",
                        executed=False,
                        verified=True,
                        uncertain=False,
                        unverifiable=False,
                        observation_id=active_snap.observation_id,
                        verification=already.to_dict(),
                        receipt=ActionReceipt(
                            op=op,
                            status="verified",
                            outcome="already_satisfied",
                            chosen_source=ctrl.source,
                            verify_source=already.channel,
                            target={"ref": ctrl.ref, "role": ctrl.role, "point": list(sem_res.point)},
                            state_before=active_snap.safe_diagnostic_summary(),
                            state_after=active_snap.safe_diagnostic_summary(),
                            stage_ms={"snapshot": snap_ms},
                            reason="desired_state_already_present",
                        ).to_dict(),
                    )
                    return data

            # Live AX revalidation (Candidate B): always run for strict or explicitly requested
            # targets; skip the redundant 3-RTT check on fresh snapshots in fast mode.
            t_reval = time.monotonic()
            rsd = getattr(getattr(b, "info", None), "rsd", None)
            snap_ts = active_snap.timestamps.get("ax_arrived_ns") or active_snap.timestamps.get("built_ns")
            snap_age_s = (time.monotonic_ns() - int(snap_ts)) / 1e9 if snap_ts else 999.0
            need_reval = bool(
                ctrl.can_recheck_ax
                or a.get("_visual_hint")
                or a.get("strict")
                or a.get("revalidate")
                or not fast_mode
                or (a.get("ref") and not a.get("_auto_routed"))
                or snap_age_s > 2.0
            )
            if ctrl.can_recheck_ax and (ctrl.ax_node is None or rsd is None):
                return await self.withheld("source_disagreement", start, args=a)
            if need_reval and ctrl.ax_node is not None and rsd is not None:
                ok_reval, reval_reason, fresh = await self.ax_reader.revalidate(
                    rsd, ctrl.ax_node, geometry=geom
                )
                if ok_reval and ctrl.can_recheck_ax:
                    # Never let an old point win when a row moved or was recycled.
                    x, y = a.get("_tap_point") or sem_res.point
                    box = fresh.box if fresh is not None else None
                    if (not box or fresh.label != ctrl.ax_node.label or fresh.pid != ctrl.ax_node.pid
                            or fresh.secure or fresh.external_process or fresh.role != ctrl.ax_node.role
                            or not (box[0] <= x <= box[2] and box[1] <= y <= box[3])):
                        ok_reval, reval_reason = False, "source_disagreement"
                if not ok_reval:
                    out = await self.withheld(reval_reason, start, args=a)
                    out["receipt"] = ActionReceipt(
                        op=op,
                        status="withheld",
                        outcome="withheld",
                        chosen_source=ctrl.source,
                        target={"ref": ctrl.ref, "point": list(sem_res.point)},
                        state_before=active_snap.safe_diagnostic_summary(),
                        state_after=active_snap.safe_diagnostic_summary(),
                        stage_ms={"snapshot": snap_ms, "revalidation": (time.monotonic() - t_reval) * 1000.0},
                        reason=reval_reason,
                        recovery="Target changed or is covered; observe again before acting.",
                    ).to_dict()
                    return out
            reval_ms = (time.monotonic() - t_reval) * 1000.0

            current = await self._raw_screen()
            if not getattr(current, "ocr_ran", True):
                self.world.ingest_frame(
                    current,
                    capture_mode=self.capture_manager.current_mode,
                    ocr_ran=False,
                    rebuild_snapshot=False,
                )
                need_pre_ocr = bool(
                    a.get("guard")
                    or a.get("_visual_hint")
                    or a.get("_frame_guard")
                    or self.world.needs_lazy_ocr(ctrl) in ("unexpected_banner_pixels", "target_pixels_changed")
                )
                if need_pre_ocr:
                    current = await self._ensure_ocr_screen(current)
            if getattr(current, "ocr_ran", True):
                if "authentication" in workflow.visible_state(current):
                    return await self.withheld("handoff_required", start)
                if a.get("guard") and not workflow.has(current, a["guard"]):
                    return await self.withheld("guard_changed", start)
                if a.get("_visual_hint"):
                    field = _field_for_hint(active_snap, current, a["_visual_hint"],
                                            parse_region(a.get("region"), geometry=geom))
                    if field is not ctrl:
                        return await self.withheld("guard_changed", start)
                if a.get("_frame_guard") and self.previous is not None:
                    tx, ty = a["_tap_point"]
                    prev_fg = await self._ensure_ocr_screen(self.previous)
                    if not guard_for(prev_fg, {"op": "tap", "x": tx, "y": ty}, geometry=geom)(current):
                        return await self.withheld("guard_changed", start)
            plan = None
            if op == "type":
                if getattr(current, "ocr_ran", True):
                    try:
                        check_typing_target(current, sem_res.point)
                    except GuardMiss:
                        return await self.withheld("handoff_required", start)
                # Plan and refuse before marking input so a withheld type leaves no phantom generation.
                plan = plan_text_entry(
                    text=a.get("text", ""),
                    mode=a.get("mode", "replace"),
                    control=ctrl,
                    keyboard_visible=active_snap.keyboard_visible,
                    clipboard_authorized=bool(a.get("clipboard")),
                    context_label=ctrl.label,
                )
                if plan.entry_refusal:
                    return await self.withheld(plan.entry_refusal, start, args=a)
                if plan.needs_select_all_clear or plan.mode in ("clear", "submit"):
                    return await self.withheld("field_review_required", start, args=a)
            self.input_guard.begin_touch("hid")
            self._note_input_dispatched(f"semantic_{op}")
            pt_x, pt_y = a.get("_tap_point") or sem_res.point
            t_act = time.monotonic()
            use_fast_hid = fast_mode and hasattr(b, "tap_fast") and hasattr(b, "focus_and_type_fast")
            if op == "tap":
                if use_fast_hid:
                    timing = await b.tap_fast(pt_x, pt_y)
                else:
                    timing = await b.tap(pt_x, pt_y, guard=lambda _s: True, ready=lambda _s: True)
            else:
                if use_fast_hid:
                    timing = await b.focus_and_type_fast(
                        pt_x,
                        pt_y,
                        plan.text,
                        focus_delay=0.06,
                        paste=plan.use_paste,
                    )
                else:
                    timing = await b.focus_and_type(
                        lambda _s: (pt_x, pt_y),
                        plan.text,
                        ready=lambda _s: True,
                        focus_delay=_FOCUS_DELAY_S,
                        paste=plan.use_paste,
                    )
            act_ms = (time.monotonic() - t_act) * 1000.0
            post_view = a.get("view")
            need_post_ax = bool(
                expect_val is not None
                or post_view in ("elements", "combined", "changes_since")
                or (op == "type" and a.get("_auto_routed"))
            )
            if fast_mode and not need_post_ax and a.get("include_image") is False:
                self.token = secrets.token_hex(8)
                data = {
                    "frame": self.token,
                    "session": self.session_id,
                    "ms": round(1000 * (time.monotonic() - start)),
                    "executed": True,
                    "verified": False,
                    "resolved": {
                        "ref": ctrl.ref,
                        "point": [pt_x, pt_y],
                        "method": sem_res.method,
                        "evidence": list(sem_res.evidence),
                    },
                    "receipt": ActionReceipt(
                        op=op,
                        status="dispatched",
                        chosen_source=ctrl.source,
                        target={"ref": ctrl.ref, "role": ctrl.role, "point": [pt_x, pt_y]},
                        state_before=active_snap.safe_diagnostic_summary(),
                        state_after=active_snap.safe_diagnostic_summary(),
                        stage_ms={"snapshot": snap_ms, "revalidation": reval_ms, "action": act_ms},
                    ).to_dict(),
                }
                return data
            # Plain-text expectations keep the OCR engine's exact-line semantics and wait on the
            # stream like a label tap does. Routed typing verifies via single-RTT AX first.
            text_expect = isinstance(expect_val, str)
            routed_type = op == "type" and bool(a.get("_auto_routed")) and expect_val is None and plan is not None
            has_check = expect_val is not None or routed_type
            wait_s = self._remaining(a.get("wait_ms", 2500) / 1000)
            text_ok = None
            early_ax = False
            probe_snap = None
            if routed_type and ctrl.ax_node is not None and ctrl.ax_node.translation is not None and rsd is not None:
                # Overlap post-input raw frame capture with the first 1-RTT AX element read.
                after_vis, (fresh_el, _) = await asyncio.gather(
                    self._raw_screen(time.monotonic_ns()),
                    self.ax_reader.read_element_state(rsd, ctrl.ax_node, timeout_s=1.2),
                )
                for poll_idx in range(2):
                    if poll_idx > 0:
                        await asyncio.sleep(0.18)
                        fresh_el, _ = await self.ax_reader.read_element_state(rsd, ctrl.ax_node, timeout_s=1.2)
                    if (
                        fresh_el is not None
                        and fresh_el.value is not None
                        and readback.same_value(fresh_el.value, plan.expected_final_value)
                    ):
                        early_ax = True
                        probe_snap = self._screen_with_ax_update(active_snap, ctrl, fresh_el)
                        self.refs.record(probe_snap)
                        self.world.ingest_snapshot(
                            probe_snap,
                            screen=after_vis,
                            capture_mode=self.capture_manager.current_mode,
                        )
                        break
                    if self.stop_reason():
                        break
            else:
                # Fast input leaves b.last pointing at a pre-action screen.
                after_vis = await self._raw_screen(time.monotonic_ns())
            if (text_expect or routed_type) and not early_ax:
                after_vis = await self._ensure_ocr_screen(after_vis)
                before_ocr = await self._ensure_ocr_screen(current)
                type_args = {"op": "type", "text": plan.text} if routed_type else None

                def _text_check(screen_now):
                    if text_expect:
                        return workflow.expect_seen(screen_now, expect_val, before_ocr)
                    return readback.typed_value(before_ocr, screen_now, type_args, (pt_x, pt_y))

                if routed_type and not _text_check(after_vis):
                    # The AX value is the strongest evidence for typed text. Check it before waiting on OCR.
                    probe_snap, _ = await self._build_structured_snapshot(after_vis, view="elements")
                    probe = _same_control(probe_snap, ctrl)
                    early_ax = (
                        probe is not None
                        and probe.value is not None
                        and readback.same_value(probe.value, plan.expected_final_value)
                    )
                if not early_ax:
                    after_vis = await self._wait_screen(after_vis, _text_check, wait_s)
                text_ok = _text_check(after_vis)
            prev_defer = self._defer_image
            if post_view in ("elements", "changes_since") or a.get("include_image") is False:
                self._defer_image = True
            try:
                data = await self.snapshot(after_vis, start, timing)
            finally:
                self._defer_image = prev_defer
            # Keep a confirmed AX readback. A second poll can lose the evidence
            # if the field closes or the connection times out.
            if early_ax and probe_snap is not None and post_view is None:
                after_snap, ax_fb = probe_snap, None
            elif not need_post_ax and not has_check and post_view is None:
                after_snap, ax_fb = active_snap, None
                self.world.ingest_frame(
                    after_vis,
                    frame_id=self.token,
                    capture_mode=self.capture_manager.current_mode,
                    ocr_ran=getattr(after_vis, "ocr_ran", True),
                    rebuild_snapshot=False,
                )
            else:
                after_snap, ax_fb = await self._build_structured_snapshot(
                    after_vis,
                    ax_hint=a.get("ax") if need_post_ax else "off",
                    view=post_view or "elements",
                )
            control_check = typed_expect is not None and any(
                getattr(typed_expect, k) is not None
                for k in ("checked", "value_equals", "value_contains", "value_empty", "enabled", "selected", "focused")
            )

            def _evaluate():
                return self.verifier.evaluate(
                    expect_val,
                    self.world,
                    target_control=ctrl if control_check else None,
                    before_screen=current,
                )

            if text_expect:
                ver_res = VerificationResult(
                    met=bool(text_ok),
                    outcome="verified" if text_ok else "failed",
                    channel="ocr",
                    confidence=0.9 if text_ok else 0.6,
                    reason=None if text_ok else "expected_text_not_seen",
                )
            elif routed_type:
                same = _same_control(after_snap, ctrl)
                ax_ok = (
                    same is not None
                    and same.value is not None
                    and readback.same_value(same.value, plan.expected_final_value)
                )
                ver_res = VerificationResult(
                    met=bool(text_ok or ax_ok),
                    outcome="verified" if (text_ok or ax_ok) else "failed",
                    channel="ax_state" if ax_ok else "ocr",
                    confidence=0.95 if ax_ok else (0.85 if text_ok else 0.5),
                    reason=None if (text_ok or ax_ok) else "typed_value_not_confirmed",
                )
            else:
                ver_res = _evaluate()
                # Typed conditions often need a transition to finish. Re-observe within the budget.
                deadline_v = time.monotonic() + wait_s
                while expect_val is not None and not ver_res.met and not ver_res.unverifiable and time.monotonic() < deadline_v:
                    try:
                        after_vis = await self._next_screen(time.monotonic_ns(), max(0.1, deadline_v - time.monotonic()))
                    except TimeoutError:
                        break
                    after_snap, ax_fb = await self._build_structured_snapshot(
                        after_vis,
                        ax_hint=a.get("ax") if need_post_ax else "off",
                        view=post_view or "elements",
                    )
                    ver_res = _evaluate()
                if expect_val is not None and ver_res.met and after_vis is not None:
                    prev_defer = self._defer_image
                    if post_view in ("elements", "changes_since") or a.get("include_image") is False:
                        self._defer_image = True
                    try:
                        data = await self.snapshot(after_vis, start, timing)
                    finally:
                        self._defer_image = prev_defer
            if not text_expect and not early_ax and getattr(b.video, "still", False) is not True:
                # The frame above was taken right after the input, possibly mid-transition
                # and before a slow tree read. Deliver the settled screen instead.
                after_vis = await preview(b.video, await self._raw_screen())
                prev_defer = self._defer_image
                if post_view in ("elements", "changes_since") or a.get("include_image") is False:
                    self._defer_image = True
                try:
                    data = await self.snapshot(after_vis, start, timing)
                finally:
                    self._defer_image = prev_defer
            data["executed"] = True
            data["verified"] = has_check and ver_res.met
            data["unverifiable"] = ver_res.unverifiable
            data["outcome"] = ver_res.outcome if has_check else "dispatched"
            data["observation_id"] = after_snap.observation_id
            data["resolved"] = {
                "ref": ctrl.ref,
                "point": [pt_x, pt_y],
                "method": sem_res.method,
                "evidence": list(sem_res.evidence),
            }
            if has_check:
                data["verification"] = ver_res.to_dict()
            if post_view in ("elements", "combined", "changes_since"):
                view_payload = format_snapshot_view(after_snap, view=post_view, previous=active_snap)
                if ax_fb:
                    view_payload["ax_fallback"] = ax_fb
                data.update(view_payload)
            receipt_status = (
                "verified"
                if data["verified"]
                else ("uncertain" if ver_res.outcome == "uncertain" else "dispatched")
            )
            data["receipt"] = ActionReceipt(
                op=op,
                status=receipt_status,
                outcome=data["outcome"],
                unverifiable=ver_res.unverifiable,
                verify_source=ver_res.channel,
                chosen_source=ctrl.source,
                target={"ref": ctrl.ref, "role": ctrl.role, "point": [pt_x, pt_y]},
                state_before=active_snap.safe_diagnostic_summary(),
                state_after=after_snap.safe_diagnostic_summary(),
                stage_ms={"snapshot": snap_ms, "revalidation": reval_ms, "action": act_ms},
                reason=ver_res.reason,
            ).to_dict()
            # Record verified route (or confirmed unverifiable canvas) in RouteMemory
            if has_check and (ver_res.met or ver_res.unverifiable):
                bundle_id = after_snap.app.get("bundle_id") or active_snap.app.get("bundle_id")
                ax_obs = self.world.observation("ax")
                self.route_memory.record_outcome(
                    bundle_id=bundle_id,
                    screen_key=compute_screen_key(active_snap),
                    act_channel="hid_ax" if ctrl.source in ("ax", "fused") else "hid_ocr",
                    verify_channel=ver_res.channel,
                    ax_coverage=ax_obs.coverage if ax_obs else "none",
                    outcome=ver_res.outcome,
                    latency_ms=snap_ms + reval_ms + act_ms,
                    unverifiable=ver_res.unverifiable,
                )
            if implicit and not ver_res.met:
                data["implicit_check"] = "unconfirmed"
            elif has_check and not ver_res.met and not ver_res.unverifiable:
                data["error"] = "expectation_missed"
                data["unmet_condition"] = ver_res.reason
                data["recoverable"] = True
                if routed_type:
                    diagnosis = readback.diagnose(current, after_vis, {"op": "type", "text": plan.text}, (pt_x, pt_y))
                    data["readback"] = diagnosis
                    data["recovery"] = readback.RECOVERY[diagnosis["status"]]
            return data

        # Direct low-latency coordinate tap fast-path (e.g. keypad digits) when include_image is False
        if (
            fast_mode
            and op == "tap"
            and "x" in a
            and "y" in a
            and not a.get("label")
            and not a.get("near")
            and not a.get("strict")
            and not a.get("guard")
            and not any(a.get(k) for k in ("expect", "absent", "require", "changed", "stable_ms", "any_of", "verify_box"))
            and a.get("include_image") is False
            and hasattr(b, "tap_fast")
        ):
            if "frame" in a and self.token and a["frame"] != self.token:
                return await self.withheld("stale_frame", start)
            self._note_input_dispatched("tap_fast")
            timing = await b.tap_fast(a["x"], a["y"])
            self.token = secrets.token_hex(8)
            return {
                "frame": self.token,
                "session": self.session_id,
                "ms": round(1000 * (time.monotonic() - start)),
                "executed": True,
                "verified": False,
            }

        if op in ("tap", "swipe", "type", "control"):
            if "frame" in a:
                if not self.token or a["frame"] != self.token:
                    return await self.withheld("stale_frame", start)
                self.token = None
            elif a.get("strict") or (
                op in ("tap", "type")
                and not a.get("label")
                and not a.get("near")
                and not a.get("focused")
            ):
                return await self.withheld("stale_frame", start)

        if op == "launch" and fast_mode and a.get("include_image") is False and not any(
            a.get(k) for k in ("expect", "absent", "require", "changed", "stable_ms", "any_of", "verify_box")
        ):
            await b.apps.launch_application(bundle, kill_existing=False)
            self.last_launch = bundle
            self._note_input_dispatched("launch")
            self.token = secrets.token_hex(8)
            return {
                "frame": self.token,
                "session": self.session_id,
                "launch_hint": bundle,
                "ms": round(1000 * (time.monotonic() - start)),
                "executed": True,
                "verified": False,
            }

        if op == "swipe" and a.get("until"):
            return await self._run_scroll_until(a, start, fast_preview=fast_preview)

        target = parse_target(a, geometry=geom) if op in ("tap", "swipe", "type") else None
        # A field placeholder at the supplied point can be focused by live label.
        # Never turn an arbitrary coordinate or unrelated guard into a tap.
        if (op == "type" and prev_screen and target.hint and target.guard and not
                (target.strict or target.label or target.near or a.get("focused"))):
            field = prev_screen.find(target.guard)
            x, y = target.hint
            if (field and field.confidence is not None and field.confidence >= 0.7
                    and field.box[0] <= x <= field.box[2] and field.box[1] <= y <= field.box[3]
                    and target.guard.casefold() in {"message", "search", "type a message", "write a message"}):
                target = parse_target(dict(a, label=target.guard), geometry=geom)
        raw_type = op == "type" and (
            a.get("focused") or target.strict or (not target.label and not target.near)
        )
        locate_state = None
        refocused = False
        if raw_type and a.get("focused") and "y" not in a:
            return await self.withheld("focus_coordinates_required", start)
        if raw_type and b.keyboard is None:
            await b.prepare_keyboard()
            fresh = await preview(b.video, await asyncio.to_thread(b.video.screen), fast=True)
            if not guard_for(prev_screen, a, geometry=geom)(fresh):
                return await self.withheld("keyboard_layout_changed", start)

        pixels = a.get("_pixels")
        if "source_box" in a:
            pixels = visual_check.reference(prev_screen, a["source_box"], a["verify_box"])
        if "verify_box" in a and pixels is None:
            return await self.withheld("visual_reference_unusable", start)
        expected = a.get("expect") or (a["text"] if op == "type" else None)
        checking = bool(
            expected or any(a.get(k) for k in ("absent", "require", "changed", "stable_ms", "any_of", "verify_box"))
        )
        feed_check = None
        if (
            op == "swipe"
            and not checking
            and a.get("direction") in ("up", "down")
            and not target.strict
            and not target.navigation
            and prev_screen is not None
            and getattr(prev_screen, "lines", None)
            and feeds.feed(prev_screen)
        ):
            feed_check = feeds.advanced(prev_screen)
        reacts = not checking and not feed_check and not a.get("mark") and op in ("tap", "swipe", "control")
        quiet_since = None
        last_text = None
        visual = None

        start_ns = int(start * 1e9)

        def confirmed(s):
            nonlocal quiet_since, last_text, visual
            visual = None
            source_ns = getattr(getattr(s, "frame", None), "source_ns", None)
            if op != "observe" and isinstance(source_ns, int) and source_ns < start_ns:
                return False
            if op == "swipe" and a.get("changed") and prev_screen is not None:
                previous = getattr(prev_screen.frame, "source_ns", None)
                if isinstance(previous, int):
                    if getattr(s.frame, "source_ns", previous) <= previous:
                        return False
                    # Status bar changes alone cannot prove scrolling.
                    body = (0, geom.status_bar_height, geom.width, geom.height)
                    if s.text(body) == prev_screen.text(body) or layout_still(prev_screen, s, 4):
                        return False
            if not workflow.satisfied(s, a, prev_screen):
                quiet_since = None
                return False
            if pixels is not None:
                visual = visual_check.compare(pixels, s, a["verify_box"])
                if not visual["matched"]:
                    quiet_since = None
                    return False
            if a.get("stable_ms"):
                now = time.monotonic()
                key = workflow.stability_key(s, a)
                if quiet_since is None or not workflow.stable(last_text, key):
                    last_text = key
                    quiet_since = now
                if not last_text or now - quiet_since < a["stable_ms"] / 1000:
                    return False
            if op == "type":
                match = locate_state["match"] if locate_state else None
                fy = match.point[1] if match else a.get("y")
                if fy is None:
                    return False
                fx = match.point[0] if match else a.get("x")
                before = locate_state.get("before", prev_screen) if locate_state else prev_screen
                if not readback.typed_value(before, s, a, (fx, fy)):
                    return False
            return checking

        deadline = None

        def ready(s):
            nonlocal deadline
            now = time.monotonic()
            if deadline is None:
                if op == "observe":
                    wait = a.get("wait_ms", 5000) / 1000
                elif op == "launch":
                    wait = 4.0 if checking else LAUNCH_FLOOR_S
                elif checking:
                    wait = 3.0
                elif feed_check:
                    wait = FEED_WAIT_S
                elif a.get("mark"):
                    wait = MARK_WAIT_S
                else:
                    wait = _number(getattr(b.video, "input_floor_s", None)) or INPUT_FLOOR_S
                if op != "observe":
                    wait += a.get("stable_ms", 0) / 1000
                deadline = now + self._remaining(wait)
            if self.stop_reason():
                return True
            source_ns = getattr(getattr(s, "frame", None), "source_ns", None)
            if op != "observe" and isinstance(source_ns, int) and source_ns < start_ns:
                return now >= deadline
            if confirmed(s) or (feed_check and feed_check(s)):
                return True
            if a.get("mark") and locate_state and locate_state.get("match"):
                if item_changed(locate_state.get("screen"), s, locate_state["match"], a.get("guard")):
                    return True
            return now >= deadline or (op == "observe" and not checking)

        ready.need = 2 if checking else 1

        try:
            if op == "control":
                if a["action"] in actions.KEYS or a["action"] == "paste":
                    await b.prepare_keyboard()
                # Without a guard word the point is simply used; key presses have no target at all.
                check = guard_for(prev_screen, a, geometry=geom) if a.get("guard") else (lambda _s: True)

                def control_guard(s):
                    if "authentication" in workflow.visible_state(s) or not check(s):
                        return False
                    return True

                async def perform_control():
                    if a["action"] == "paste":
                        async with actions.temporary_text(b.info.rsd, a["text"]):
                            current = await asyncio.to_thread(b.video.screen)
                            if not control_guard(current):
                                raise RuntimeError("Paste target changed")
                            await actions.paste(b)
                    else:
                        await actions.perform(b, a)

                if a["action"] == "lock":
                    async with b._operation(4, control_guard, guard_timeout=1.2):
                        b.phase = "input"
                        await actions.perform(b, a)
                        b.phase = "result"
                    return {"executed": True, "verified": False, "evidence": "lock_requested"}
                timing = await b._act(perform_control, ready, control_guard, guard_timeout=1.2)
                if a["action"] == "notifications":
                    self.cover_open = True
            elif op == "launch":
                self.last_launch = None
                try:
                    timing = await b.launch(bundle, ready)
                except GuardMiss:
                    raise
                except Exception:
                    if self._apps_disk and not a.get("bundle"):
                        clear_apps()
                    raise
                self.last_launch = bundle
                self.lessons.launch(bundle)
            elif op == "tap":
                locate, locate_state = self._make_locator(
                    target, prev_screen, in_batch=in_batch, scope=a if scoped else None
                )
                g_wait = 0.35 if target.strict else 1.5 if (target.label or target.near) else 0.75
                timing = await b.tap_on(locate, ready=ready, guard_timeout=self._remaining(g_wait))
            elif op == "swipe":
                x1, y1, x2, y2 = _swipe_coords(a, geometry=geom)
                swipe_guard = guard_for(prev_screen, a, geometry=geom)
                is_scroll = a.get("direction") in ("up", "down")
                timing = await b.swipe(
                    x1,
                    y1,
                    x2,
                    y2,
                    guard=swipe_guard,
                    ready=ready,
                    duration=a.get(
                        "duration_ms", feeds.SWIPE_MS if feed_check else 320 if is_scroll else 120
                    )
                    / 1000,
                    steps=(
                        max(6, a["duration_ms"] // 25)
                        if "duration_ms" in a
                        else feeds.SWIPE_STEPS if feed_check else (_SCROLL_STEPS if is_scroll else 6)
                    ),
                    guard_timeout=self._remaining(0.35 if target.strict else 0.75),
                )
            elif op == "type":
                paste = a.get("clipboard", False)
                input_method = "paste" if paste else "hid"
                refusal = None
                if paste and not pasteable(a["text"]):
                    refusal = "text_entry_unsupported"
                elif not paste and not hid_typeable(a["text"]):
                    refusal = "clipboard_permission_required"
                if refusal:
                    return await self.withheld(refusal, start, args=a)
                if raw_type:
                    field_guard = guard_for(prev_screen, a, geometry=geom)

                    def guard(screen):
                        check_typing_target(screen, (a["x"], a["y"]))
                        return field_guard(screen)

                    timing = await b.type_text(
                        a["text"], paste=paste,
                        guard=guard,
                        ready=ready,
                        guard_timeout=self._remaining(0.35 if target.strict else 1.0),
                    )
                else:
                    locate, locate_state = self._make_locator(target, prev_screen, in_batch=in_batch)
                    g_wait = 1.5 if (target.label or target.near) else 0.75
                    timing = await b.focus_and_type(
                        locate,
                        a["text"],
                        ready=ready,
                        focus_delay=_FOCUS_DELAY_S,
                        paste=paste,
                        guard_timeout=self._remaining(g_wait),
                    )
                    # The field can still be animating in (e.g. a chat just opened), so the
                    # tap misses focus and the keys go nowhere. Refocus once, slower, only
                    # when the field reads exactly as before and the value is nowhere.
                    match = locate_state["match"]
                    if (
                        timing
                        and match is not None
                        and not self.stop_reason()
                        and b.last is not None
                        and not confirmed(b.last)
                        and readback.diagnose(prev_screen, b.last, a, match.point)["status"] == "absent"
                        and hid_typeable(a["text"])
                        and readback.untouched(prev_screen, b.last, match.point)
                    ):
                        # On a live video stream, wait briefly for one genuinely fresher frame so
                        # preview lag never triggers a duplicate keystroke replay.
                        should_refocus = True
                        if isinstance(b.video, Video):
                            await asyncio.sleep(0.35)
                            try:
                                settled = await self._next_screen(time.monotonic_ns(), 1.0)
                                b.last = settled
                                if (
                                    confirmed(settled)
                                    or readback.diagnose(prev_screen, settled, a, match.point)["status"] != "absent"
                                    or not readback.untouched(prev_screen, settled, match.point)
                                ):
                                    should_refocus = False
                            except TimeoutError:
                                should_refocus = False
                        if should_refocus:
                            deadline = None
                            locate, locate_state = self._make_locator(target, prev_screen, in_batch=in_batch)
                            timing = await b.focus_and_type(
                                locate,
                                a["text"],
                                ready=ready,
                                focus_delay=_REFOCUS_DELAY_S,
                                paste=False,
                                guard_timeout=self._remaining(g_wait),
                            )
                            refocused = True
                            if paste:
                                input_method = "paste_then_hid"
            elif op == "observe":
                timeout = self._remaining(a.get("wait_ms", 5000) / 1000 + 0.5)
                if observe_since and not checking:
                    await b.wait(ready, timeout, since_ns=observe_since)
                else:
                    await b.wait(ready, timeout)
            else:
                raise Refused("Unknown operation")
        except GuardMiss as exc:
            miss = locate_state["miss"] if locate_state else None
            reason = (
                self.stop_reason()
                or (miss.reason if miss else None)
                or (
                    str(exc)
                    if str(exc) in ("handoff_required", "frame_too_old")
                    else None
                )
                or "guard_changed"
            )
            return await self.withheld(reason, start, candidates=miss.candidates if miss else (), args=a)

        preview_regions = None
        if expected and op != "launch" and b.last is not None:
            hits = matching_lines(b.last, expected)
            if hits:
                preview_regions = [line.box for line in hits[:4]]
        reacted = None
        if timing and reacts:
            t = time.monotonic()
            b.last, reacted = await await_reaction(b.video, getattr(b, "guard_screen", None), b.last, REACTION_S)
            self._stage("reaction", t)
        t = time.monotonic()
        screen = (
            await preview(
                b.video,
                b.last,
                typing=(op == "type" and not fast_preview),
                regions=preview_regions,
                fast=fast_preview,
                launch=(op == "launch" and not (fast_preview and checking and confirmed(b.last))),
            )
            if timing and not skip_preview
            else b.last
        )
        self._stage("preview", t)
        if a.get("mask_top"):
            screen = workflow.mask_top(screen, a["mask_top"])
        verified = confirmed(screen)
        marked = None
        if a.get("mark") and timing and locate_state and locate_state["match"]:
            marked = any(
                item_changed(locate_state.get("screen"), s, locate_state["match"], a.get("guard"))
                for s in (screen, b.last)
                if s is not None
            )
            verified = marked and (verified or not checking)
        prev_defer = self._defer_image
        if a.get("include_image") is False or (op == "observe" and a.get("view") in ("elements", "changes_since")):
            self._defer_image = True
        try:
            data = await self.snapshot(screen, start, timing)
        finally:
            self._defer_image = prev_defer
        data.update(executed=bool(timing), verified=verified)
        if timing:
            self._note_input_dispatched(op)
        if op == "observe" and a.get("view") and a["view"] != "legacy":
            view_mode = a["view"]
            prev_snap = (
                self.refs.get_snapshot(a["since_observation"])
                if a.get("since_observation")
                else self.refs.latest
            )
            struct_snap, ax_fallback = await self._build_structured_snapshot(
                screen, ax_hint=a.get("ax"), view=view_mode
            )
            view_payload = format_snapshot_view(struct_snap, view=view_mode, previous=prev_snap)
            if ax_fallback:
                view_payload["ax_fallback"] = ax_fallback
            view_payload["live_ax"] = self.live_ax.telemetry()
            data.update(view_payload)
            if view_mode in ("elements", "changes_since"):
                data.pop("jpeg", None)
        if visual is not None:
            data["visual"] = visual
        if a.get("any_of"):
            data["matched_labels"] = workflow.alternatives(screen, a)
        if op == "type" and timing and not data["warnings"]:
            self.lessons.suggest(screen, data, a["text"])
        if feed_check and timing:
            data["advanced"] = bool(feed_check(screen))
        if reacted is False:
            data["no_visible_change"] = True
        if op == "type" and timing:
            data["input_method"] = input_method
        if refocused:
            data["refocused"] = True
        if marked is not None:
            data["marked"] = marked
        if scoped:
            data["outcome"] = "check_separately_do_not_replay"
        if locate_state and locate_state["match"]:
            m = locate_state["match"]
            resolved = {"point": list(m.point), "method": m.method}
            if m.shifted != (0, 0):
                resolved["shifted"] = list(m.shifted)
            if m.text:
                resolved["text"] = m.text
            data["resolved"] = resolved
        if op in ("launch", "tap", "swipe", "type", "control"):
            self.history = (self.history + [{"op": op, "frame": self.token, "verified": verified}])[-12:]
        data["evidence"] = "matched" if verified else ("missed" if checking else "unchecked")
        if marked is not None:
            data["evidence"] = "item_changed" if marked else "item_unchanged"
        if a.get("collect"):
            data["rows"] = workflow.read_rows(screen, a)
        # Generic verified search-field rule (replaces app-specific Carousell rule):
        # a verified type into a named Search field in the upper search band enables Return.
        if (
            verified
            and op == "type"
            and readback.search_field(a)
            and locate_state
            and locate_state["match"]
            and locate_state["match"].method in ("ocr_exact", "ocr_normalized")
            and locate_state["match"].point[1] < geom.search_band_bottom
            and screen.find(a["text"])
            and not any(a.get(k) for k in ("offset_x", "offset_y"))
            and not screen.has(r"(?i)\b(send|message|password|checkout|sign in|payment|post|offer)\b")
        ):
            self.search = a["text"]
            data["search_ready"] = True
        if marked is False:
            data.update(
                error="selection_unconfirmed",
                phase="result",
                recoverable=True,
                recovery="The tap ran but nothing near the item changed. Inspect before tapping it "
                "again; a second tap can undo a selection.",
            )
        elif checking and not data["verified"]:
            data.update(
                error="expectation_missed",
                phase="result",
                recoverable=True,
                recovery="Inspect the returned frame. Do not replay completed input.",
            )
            if op == "type" and timing:
                match = locate_state["match"] if locate_state else None
                point = match.point if match else (a.get("x"), a.get("y"))
                before = locate_state.get("before", prev_screen) if locate_state else prev_screen
                if point[1] is not None:
                    diagnosis = readback.diagnose(before, screen, a, point)
                    data["readback"] = diagnosis
                    data["recovery"] = readback.RECOVERY[diagnosis["status"]]
        if reason := self.stop_reason():
            data.update(error=reason, verified=False, recoverable=True, evidence="interrupted")
        return data

    async def batch(self, request, *, scope=None):
        """Use a monotonic admission deadline or TaskScope. Never cancel in-flight HID reports."""
        if wants_cjk(request):
            ocr.use_cjk()
        started = time.monotonic()
        deadline = started + request.get("budget_ms", DEFAULT_MS if "steps" in request else 25000) / 1000
        marker = Path(request["_marker"]) if request.get("_marker") else None

        def check():
            if scope is not None:
                reason = scope.stop_reason()
                if reason:
                    return reason
            if marker and (not marker.exists() or os.getppid() == 1):
                return "interrupted"
            if time.monotonic() >= deadline:
                return "budget_exhausted"
            return None

        self.stop_reason = self.device.before_input = check
        self._deadline = deadline
        try:
            if request.get("op", "batch") != "batch":
                return await self.run(request)
            return await self._plan(request, started)
        finally:
            self._deadline = None
            self.device.before_input = None
            self.stop_reason = lambda: None

    async def _plan(self, request, started):
        images, records = [], []
        values = {}
        reference = None
        steps = request["steps"]
        if "source_box" in request:
            if not self.token or request.get("frame") != self.token or self.previous is None:
                return await self.withheld("stale_frame", started)
            reference = self.previous, request["source_box"]
            for step in steps:
                if "verify_box" in step and visual_check.reference(*reference, step["verify_box"]) is None:
                    return await self.withheld("visual_reference_unusable", started)
        for index, step in enumerate(steps):
            if self.progress:
                self.progress(index, len(steps), step["op"])
            args = step.copy()
            if index + 1 < len(steps):
                following = steps[index + 1]
                if request.get("anticipate"):
                    plans.anticipate(args, following)
                plans.transition(args, following)
            try:
                reason = self.stop_reason()
                if reason:
                    data = await self.withheld(reason, time.monotonic())
                    break
                if "verify_box" in args and reference is not None:
                    args["_pixels"] = visual_check.reference(*reference, args["verify_box"])
                if "use" in args:
                    variable = values.get(args["use"])
                    if variable is None:
                        data = await self.withheld("unknown_variable", time.monotonic())
                        break
                    args["expect"] = variable["value"]
                if "when" in args:
                    await unlocked(self.device, self.cover_open)
                    fresh = await asyncio.to_thread(self.device.video.screen)
                    if not workflow.has(fresh, args["when"]):
                        data = await self.snapshot(fresh, time.monotonic())
                        data.update(executed=False, verified=False, skipped=True)
                        records.append({"op": args["op"], "skipped": True, "executed": False})
                        if index + 1 < len(steps):
                            images.append(data.pop("jpeg"))
                        continue
                    if args["op"] in ("tap", "swipe", "type"):
                        args.setdefault("guard", args["when"])
                if index == 0 and "frame" in request and args["op"] in ("tap", "swipe", "type"):
                    args["frame"] = request["frame"]
                elif index > 0 and args["op"] in ("tap", "swipe", "type") and self.token:
                    args["frame"] = self.token
            except Exception as exc:
                data = {"error": safe_error(exc), "phase": "preflight", "executed": False}
                break
            has_next = index + 1 < len(steps)
            next_op = steps[index + 1]["op"] if has_next else None
            next_is_live = next_op in ("tap", "type", "swipe", "launch")
            self._defer_image = bool(request.get("final_only") and has_next
                                     and "until" not in args and "count" not in args
                                     and args["op"] != "sample")
            self._in_batch = True
            self._fast_preview = next_is_live and not args.get("mark")
            chain_scroll = (args["op"] == next_op == "swipe" and args.get("changed")
                            and args.get("direction") in ("up", "down")
                            and following.get("direction") == args["direction"]
                            and not any(k in args for k in ("strict", "stable_ms", "verify_box", "until")))
            self._skip_preview = (
                (next_op in ("observe", "launch") or chain_scroll)
                and not any(k in args for k in ("mark", "remember_box", "save"))
            )
            try:
                data = await self.run(args)
            except Exception as exc:
                data = {
                    "error": safe_error(exc),
                    "phase": self.device.phase,
                    "uncertain": self.device.phase in ("input", "result"),
                }
            finally:
                self._defer_image = False
                self._in_batch = False
                self._fast_preview = False
                self._skip_preview = False
            if "remember_box" in args and data.get("verified") and not data.get("error"):
                reference = self.previous, args["remember_box"]
            images.extend(data.pop("previews", []))
            if "save" in args and not data.get("error"):
                try:
                    value = workflow.extract(workflow.read_rows(self.previous, args), args["prefix"])
                    if "subtract" in args:
                        value = workflow.difference(value, values[args["subtract"]]["value"])
                    values[args["save"]] = {"value": value, "step": index + 1, "frame": self.token}
                except (KeyError, ValueError):
                    data.update(error="capture_failed", recoverable=True, verified=False)
            reason = self.stop_reason()
            if reason and data.get("error") == "expectation_missed":
                data.update(error=reason, recovery="Inspect the last frame. Do not replay input.")
            records.append(
                {
                    "op": step["op"],
                    **{
                        k: data[k]
                        for k in (
                            "ms",
                            "stages",
                            "timing",
                            "executed",
                            "verified",
                            "uncertain",
                            "error",
                            "resolved",
                            "input_method",
                            "refocused",
                            "readback",
                            "matched_labels",
                            "visual",
                            "swipes",
                            "rows",
                            "attempts",
                            "samples",
                            "evidence",
                            "no_visible_change",
                            "routed",
                            "implicit_check",
                        )
                        if k in data
                    },
                }
            )
            if step["op"] == "launch" and data.get("launch_hint"):
                records[-1]["launch_hint"] = data["launch_hint"]
            if has_next and set(data.get("warnings", [])) - {"pending", "no_readable_text"}:
                data.setdefault("error", "handoff_required")
                records[-1]["error"] = data["error"]
            if "error" in data or index == len(steps) - 1:
                break
            if "jpeg" in data:
                images.append(data.pop("jpeg"))
        if data.get("frame") and "jpeg" not in data and data["frame"] == self.token:
            data["jpeg"] = base64.b64encode(self.previous.frame.jpeg).decode()
        if len(records) < index + 1:
            records.append({"op": step["op"], "executed": False, "error": data["error"]})
        data.update(
            values=values,
            steps=records,
            step_count=len(records),
            previews=[] if request.get("final_only") and data.get("jpeg") else images,
            executed_steps=sum(r.get("executed") is True for r in records),
            completed_steps=sum("error" not in r and r.get("verified") is True for r in records),
            total_ms=round((time.monotonic() - started) * 1000),
        )
        notes = [r["routed"] for r in records if r.get("routed")]
        if notes:
            # The last step's own note would otherwise stand for the whole batch.
            data["routed"] = {"ax": notes.count("ax"), "ocr": len(notes) - notes.count("ax")}
        if "error" in data:
            data["stopped_at"] = index + 1
        data["checkpoint"] = {
            "build": BUILD,
            "attempted": len(records),
            "observed": [
                i
                for i, r in enumerate(records, 1)
                if r["op"] == "observe" and not r.get("skipped") and "error" not in r
            ],
            "skipped": [i for i, r in enumerate(records, 1) if r.get("skipped")],
            "executed": [i for i, r in enumerate(records, 1) if r.get("executed")],
            "verified": [i for i, r in enumerate(records, 1) if r.get("verified") and not r.get("error")],
            "unverified": [
                i for i, r in enumerate(records, 1) if r.get("executed") and not r.get("verified")
            ],
            "uncertain": any(r.get("uncertain") for r in records),
            "unattempted_after_stop": max(0, len(steps) - len(records)),
        }
        return data


def receive(timeout=60):
    if not select.select([sys.stdin], [], [], timeout)[0]:
        return None
    line = sys.stdin.readline()
    return json.loads(line) if line else None


def compact_lines(result, last, delivered=True):
    lines = result.get("lines")
    key = json.dumps(lines) if isinstance(lines, list) and result.get("frame") else None
    if key is not None and key == last:
        result.pop("lines")
        result["lines_unchanged"] = True
    return key if key is not None and delivered else last


async def main():
    threading.Thread(target=ocr.warm, daemon=True).start()
    spare = os.getenv("KESTREL_SPARE") == "1"
    warm = []
    if spare:

        def hold():
            with suppress(Refused):
                warm.append(warm_wifi_tunnel(paired_device()))

        threading.Thread(target=hold, daemon=True).start()
    try:
        await serve(spare)
    finally:
        for session in filter(None, warm):
            session.close()


async def serve(spare):
    waited = time.monotonic()
    request = receive(SPARE_WAIT_S if spare else 60)
    if not request:
        return
    main_t0 = time.monotonic()
    if request.get("_build") != BUILD:
        raise Refused("Kestrel version changed. Restart the engine.")
    still = request.get("capture") == "still"
    serial = paired_device()
    async with open_phone(serial, still) as (route, b):
        session = Session(b, serial, require_engine_approval=True)
        session.start_live_ax(transport=route)
        startup = dict(STARTUP)
        startup["import_ms"] = round(1000 * (waited - PROCESS_T0))
        startup["spare_idle_ms"] = round(1000 * (main_t0 - waited)) if spare else None
        last_lines = None

        def report(index, total, op):
            if request.get("_progress"):
                print(json.dumps({"_progress": index, "total": total, "op": op}), flush=True)

        session.progress = report
        try:
            while request:
                switch_info = None
                try:
                    if request.get("_build") != BUILD:
                        raise Refused("Kestrel version changed. Restart the engine.")
                    if request.get("capture") and (request["capture"] == "still") != still:
                        switch_info = await session.switch_capture_mode(request["capture"])
                        still = session.capture_manager.current_mode == "still"
                    if route == "wifi" and not still:
                        b.video.retryable_read = bool(request.get("_retryable_read"))
                    if request["op"] == "batch" or request.get("_marker"):
                        result = await session.batch(request)
                    else:
                        result = await session.run(request)
                except Exception as exc:
                    print(
                        json.dumps(
                            {
                                "error": safe_error(exc),
                                "transport": route,
                                "phase": b.phase,
                                "uncertain": b.phase in ("input", "result"),
                            }
                        ),
                        flush=True,
                    )
                    return
                if route == "wifi" and not still:
                    b.video.retryable_read = False
                result["transport"] = route
                result["capture"] = "still" if still else "video"
                if switch_info is not None:
                    result["capture_switched"] = switch_info
                if startup is not None:
                    startup.update(vision_warm_ms=ocr.WARM_MS, first_result_ms=_since(main_t0))
                    result["startup"] = {k: v for k, v in startup.items() if v is not None}
                    startup = None
                cancelled = bool(request.get("_marker")) and not Path(request["_marker"]).exists()
                if not cancelled:
                    with suppress(Exception):
                        await session.add_lines(result)
                last_lines = compact_lines(result, last_lines, delivered=not cancelled)
                print(json.dumps(result), flush=True)
                request = await asyncio.to_thread(receive)
        finally:
            await session.aclose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        from pymobiledevice3.remote.core_device.display_service import is_media_in_use_error

        reason = "media_in_use" if is_media_in_use_error(error) else type(error).__name__
        if str(error) == "USB stream unavailable":
            reason = "screen_capture_unavailable"
        if str(error) == "USB mirror unavailable":
            reason = "usb_stream_lost"
        if str(error) == "Wi-Fi stream unavailable":
            reason = "wifi_stream_lost"
        if isinstance(error, Refused):
            reason = str(error)
        elif isinstance(error, WirelessUnavailable):
            reason = "wifi_unavailable"
        elif isinstance(error, BlockingIOError):
            reason = "device_busy"
        elif isinstance(error, RuntimeError) and str(error).startswith(
            (
                "Connect exactly",
                "Expected active",
                "Expected portrait",
                "Unsupported portrait",
                "Display geometry",
                "Unexpected screen",
                "USB device",
            )
        ):
            reason = str(error)
        print(json.dumps({"error": reason}), flush=True)
