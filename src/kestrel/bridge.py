"""On-demand iOS CoreDevice bridge. No resident daemon or HTTP listener."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass
import time

from pymobiledevice3.remote.core_device.app_service import AppServiceService
from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
from pymobiledevice3.remote.core_device.hid_service import UniversalHIDServiceService, touch_session
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.accessibilityaudit import AccessibilityAudit
from pymobiledevice3.usbmux import list_devices

from .geometry import DEFAULT_GEOMETRY, ScreenGeometry, resolve_geometry
from .keyboard_hid import encode_text, pasteable, type_reports
from .screen import Screen, probe, region_p90_diff
from .state import device_lock
from .still import StillTouch, still_session
from .video import Frame, live_capture_supported, video_session

_STABLE_P90 = 4
_SETTLE_P90 = 2
_DISPLAY_CACHE_S = 5.0
_KEY_INTERVAL_S = 0.012
_TAP_HOLD_S = 0.015
_FAST_TAP_HOLD_S = 0.010
_SWIPE_DURATION_S = 0.09
_SWIPE_STEPS = 5


async def usb_devices(wait=6.0):
    """Stopping screen capture makes the iPhone re-enumerate on USB for a few
    seconds, so a session opened right after another briefly sees no phone."""
    deadline = time.monotonic() + wait
    while True:
        devices = [d for d in await list_devices() if d.is_usb]
        if len(devices) == 1 or time.monotonic() >= deadline:
            return devices
        await asyncio.sleep(0.3)


async def detect_geometry(info) -> ScreenGeometry:
    """Query active display metadata and validate it against verified portrait geometries."""
    display = select_display(await info.get_display_info())
    return ScreenGeometry.from_display_info(display)


@asynccontextmanager
async def connection(*, expected_device=None, still=False, geometry: ScreenGeometry | None = None, on_frame=None):
    still = still or not live_capture_supported()
    with device_lock():
        devices = await usb_devices()
        if len(devices) != 1:
            raise RuntimeError("Connect exactly one trusted USB device")
        if expected_device is not None and devices[0].serial != expected_device:
            raise RuntimeError("USB device does not match the paired iPhone")
        geom = geometry or DEFAULT_GEOMETRY
        with (nullcontext() if still else video_session(geometry=geom, on_frame=on_frame)) as video:
            current = [d.serial for d in await list_devices() if d.is_usb]
            if current != [devices[0].serial]:
                raise RuntimeError("USB device changed during capture startup")
            async with UserspaceRsdTunnel(
                serial=devices[0].serial, autopair=False, remotepairing_fallback=False
            ) as rsd:
                async with DeviceInfoService(rsd) as info:
                    detected = await detect_geometry(info)
                    if not still and detected != geom:
                        raise RuntimeError(
                            f"Display geometry {detected.width} x {detected.height} did not match "
                            f"capture geometry {geom.width} x {geom.height}"
                        )
                    async with (
                        still_session(rsd, geometry=detected, on_frame=on_frame)
                        if still
                        else nullcontext(video)
                    ) as source:
                        yield rsd, info, source, detected


def point(x, y, geometry: ScreenGeometry = DEFAULT_GEOMETRY):
    return geometry.to_hid(x, y)


@dataclass(frozen=True)
class Result:
    preflight_ms: float
    action_ms: float
    observed_ms: float
    frames: int
    guard_age_ms: float = 0.0


async def enter_all(stack, *managers):
    """Enter independent async contexts concurrently. All successes stay registered
    on `stack` for cleanup, and the first failure is raised after every attempt ends."""

    async def enter(cm):
        return await stack.enter_async_context(cm)

    results = await asyncio.gather(*(enter(cm) for cm in managers), return_exceptions=True)
    for item in results:
        if isinstance(item, BaseException):
            raise item
    return results


class StandbyWatch:
    """A session's live lock and StandBy state from one dedicated stream.

    CoreDevice streams hold their service's request lock for their whole life and
    replies are not matched to requests, so the stream gets its own connection.
    `state()` returns None once the stream fails; callers then read once directly.
    """

    def __init__(self, service):
        self._service = service
        self._state = None
        self._error = None
        self._ready = asyncio.Event()
        self._task = None
        self._entered = False
        self.updates = 0

    async def __aenter__(self):
        """An optimization only: if the stream cannot open, callers read once directly."""
        try:
            async with asyncio.timeout(3):
                info = await self._service.__aenter__()
            self._entered = True
        except Exception as exc:
            self._error = exc
            self._ready.set()
            return self
        self._task = asyncio.create_task(self._follow(info))
        return self

    async def _follow(self, info):
        try:
            async for state in info.standby_state_updates():
                self._state = dict(state)
                self.updates += 1
                self._ready.set()
            raise EOFError("Standby stream ended")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = exc
            self._ready.set()

    @property
    def healthy(self):
        return self._error is None and self._task is not None and not self._task.done()

    async def state(self, timeout=3):
        if not self._ready.is_set():
            async with asyncio.timeout(timeout):
                await self._ready.wait()
        return self._state if self.healthy else None

    async def __aexit__(self, *exc):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._entered:
            try:
                await self._service.__aexit__(*exc)
            except Exception:
                pass
        return False


class GuardMiss(RuntimeError):
    """No input was issued. A fresh observation can safely replace this guard."""


class Bridge:
    def __init__(self, apps, info, hid, surface, video, *, geometry: ScreenGeometry | None = None):
        self.apps, self.info, self.hid, self.surface, self.video = (
            apps,
            info,
            hid,
            surface,
            video,
        )
        self.geometry: ScreenGeometry = (
            geometry if isinstance(geometry, ScreenGeometry) else resolve_geometry(video)
        )
        self._geometry_locked = geometry is not None
        self.keyboard = None
        self.attach_on_launch = False
        self.interactive_mode = False
        self.phase = "idle"
        self.before_input = None
        self.last = None
        self.owner = asyncio.current_task()
        self.stopped = False
        self._display_at = 0.0
        self.watch = None
        self.guard_screen = None
        self.rechecks = 0
        self.keyboard_ready_at = None

    async def _display(self, force=False):
        now = time.monotonic()
        if not force and self._display_at and now - self._display_at < _DISPLAY_CACHE_S:
            return
        detected = await detect_geometry(self.info)
        if self._geometry_locked and detected != self.geometry:
            raise RuntimeError(
                f"Display geometry changed from {self.geometry.width} x {self.geometry.height} "
                f"to {detected.width} x {detected.height}"
            )
        self.geometry = detected
        self._geometry_locked = True
        self._display_at = time.monotonic()

    @asynccontextmanager
    async def _operation(self, budget, guard=None, *, force_display=False, guard_timeout=None):
        """Own the session for one step. The display check overlaps the guard."""
        if self.stopped or asyncio.current_task() is not self.owner:
            raise RuntimeError("Session stopped or not owned by this task")
        self.stopped = True
        self.phase = "preflight"
        async with asyncio.timeout(budget):
            if guard is None:
                await self._display(force=force_display)
            else:
                results = await asyncio.gather(
                    self._display(force=force_display),
                    self._guard(guard) if guard_timeout is None else self._guard(guard, settle=guard_timeout),
                    return_exceptions=True,
                )
                if isinstance(results[0], BaseException):
                    raise results[0]
                if isinstance(results[1], GuardMiss) and self.interactive_mode:
                    self.stopped = False
                if isinstance(results[1], BaseException):
                    raise results[1]
                self.guard_screen = results[1]
            yield
        self.stopped = False

    async def _guard(self, guard, settle=None):
        """Act on the first screen passing `guard`, watching up to `settle` seconds
        for targets still animating in. A screen from the last 100 ms is current."""
        wait = (0.35 if self.interactive_mode else 1.0) if settle is None else settle
        try:
            async with asyncio.timeout(wait):
                return await self._until(guard, time.monotonic_ns() - 100_000_000, need=1)
        except TimeoutError:
            raise GuardMiss("Unexpected screen. Input withheld.") from None

    async def _until(self, check, since_ns, need=2, *, settle=False):
        """Watch recognized screens after `since_ns` until `check` passes."""
        seen, matches = since_ns, 0
        settled_ref = None
        limit = _SETTLE_P90 if settle else _STABLE_P90
        while True:
            screen = await asyncio.to_thread(self.video.screen, seen)
            seen = screen.arrived_ns
            ok, regions = probe(check, screen)
            if not ok:
                matches = 0
                settled_ref = None
                continue
            if need <= 1 or getattr(self.video, "still", False) is True:
                return screen
            matches += 1
            if not settle and matches >= need:
                return screen
            if self.interactive_mode:
                continue  # A verified result must carry OCR from its own frame.
            frame = getattr(screen, "frame", None)
            if isinstance(frame, Frame):
                geom = getattr(screen, "geometry", self.geometry)
                try:
                    thumb1 = frame.thumb
                    if (
                        settled_ref is not None
                        and region_p90_diff(settled_ref, thumb1, regions, geometry=geom) <= limit
                    ):
                        return screen
                    settled_ref = None
                    next_frame = await asyncio.to_thread(self.video.after, seen)
                    thumb2 = next_frame.thumb
                except (OSError, ValueError):
                    thumb1 = thumb2 = None
                if thumb1 is not None and thumb2 is not None:
                    if region_p90_diff(thumb1, thumb2, regions, geometry=geom) <= limit:
                        return Screen(next_frame, screen.lines, 0.0, geometry=geom)
                    if settle:
                        prev_frame, prev_thumb = next_frame, thumb2
                        while True:
                            cur_frame = await asyncio.to_thread(
                                self.video.after, prev_frame.arrived_ns
                            )
                            cur_thumb = cur_frame.thumb
                            if (
                                region_p90_diff(prev_thumb, cur_thumb, regions, geometry=geom)
                                <= _SETTLE_P90
                            ):
                                break
                            prev_frame, prev_thumb = cur_frame, cur_thumb
                        seen = prev_frame.arrived_ns
                        settled_ref = prev_thumb
                        matches = 0
                        continue

    async def _attach_keyboard(self):
        if self.keyboard is None:
            self.keyboard = await self.hid.create_keyboard_service()

    async def prepare_keyboard(self):
        """Register before choosing a field. Capture the resulting layout separately."""
        if self.keyboard is None:
            async with self._operation(3, force_display=True):
                self.phase = "keyboard"
                await self._attach_keyboard()

    async def _act(
        self,
        perform,
        ready,
        guard=None,
        *,
        keyboard=False,
        settle=False,
        force_display=False,
        attach_keyboard=False,
        guard_timeout=None,
        input_allowance=0,
    ):
        begin = time.monotonic()
        need = getattr(ready, "need", 2)
        self.guard_screen = None
        async with self._operation(8 + input_allowance, guard, force_display=force_display, guard_timeout=guard_timeout):
            if keyboard and self.keyboard is None:
                attached = time.monotonic_ns()
                self.keyboard = await self.hid.create_keyboard_service()
                self.guard_screen = await self._until(guard, attached)
            limit = getattr(self.video, "max_guard_age_ns", None)
            seen = self.guard_screen
            if guard is not None and isinstance(limit, int) and seen is not None:
                if time.monotonic_ns() - seen.arrived_ns > limit:
                    self.rechecks += 1
                    try:
                        seen = self.guard_screen = await self._guard(guard, settle=0.5)
                    except GuardMiss:
                        self.stopped = False
                        raise GuardMiss("frame_too_old") from None
            guard_age = (
                (time.monotonic_ns() - seen.arrived_ns) / 1e6
                if isinstance(limit, int) and seen is not None
                else 0.0
            )
            count = self.video.count
            start = time.monotonic()
            if self.before_input:
                reason = self.before_input()
                if reason:
                    self.stopped = False
                    raise GuardMiss(reason)
            self.phase = "input"
            await perform()
            ack = time.monotonic()
            self.phase = "result"
            since_ns = time.monotonic_ns()
            if attach_keyboard and self.keyboard is None:
                self.last, _ = await asyncio.gather(
                    self._until(ready, since_ns, need=need, settle=settle),
                    self._attach_keyboard(),
                )
            else:
                self.last = await self._until(ready, since_ns, need=need, settle=settle)
            result = Result(
                (start - begin) * 1000,
                (ack - start) * 1000,
                (time.monotonic() - start) * 1000,
                self.video.count - count,
                round(guard_age, 1),
            )
        return result

    async def wait(self, check, timeout, *, since_ns=None):
        """Watch the stream without acting, e.g. for a reply to finish."""
        async with self._operation(timeout):
            now = time.monotonic_ns()
            start = now if since_ns is None else max(since_ns, now - 100_000_000)
            self.last = await self._until(check, start, need=getattr(check, "need", 2))
        return self.last

    def _entry(self, text, *, paste=False):
        """Clipboard consent is obtained by the MCP host before dispatch."""
        if not paste:
            keys = encode_text(text)
            return lambda: type_reports(self.hid, self.keyboard, keys, interval=_KEY_INTERVAL_S)
        if not pasteable(text):
            raise ValueError("Expected 1 to 256 printable characters, or up to 1000 with line breaks")

        async def paste_text():
            from . import actions

            async with actions.temporary_text(self.info.rsd, text):
                await type_reports(self.hid, self.keyboard, [(227, 25)])  # Cmd+V

        return paste_text

    async def type_text(self, text, *, guard, ready, guard_timeout=None, paste=False):
        enter = self._entry(text, paste=paste)
        if not callable(guard) or not callable(ready):
            raise ValueError("Typing requires focus and result checks")
        return await self._act(
            enter,
            ready,
            guard,
            keyboard=True,
            input_allowance=0 if paste else len(text) * _KEY_INTERVAL_S,
            guard_timeout=guard_timeout,
        )

    async def focus_and_type(self, at, text, *, ready, focus_delay=0.02, guard_timeout=None, paste=False):
        enter = self._entry(text, paste=paste)
        if not callable(at) or not callable(ready):
            raise ValueError("Focus and typing require target and result checks")
        target = None

        def guard(screen):
            nonlocal target
            target = at(screen)
            return target is not None

        async def perform():
            await self.hid.multi_tap(
                [point(*target, self.geometry)], service_id=self.surface, hold=_TAP_HOLD_S
            )
            if focus_delay > 0:
                await asyncio.sleep(focus_delay)
            # Stop may have arrived while focus was moving.
            if self.before_input:
                reason = self.before_input()
                if reason:
                    raise GuardMiss(reason)
            await enter()

        return await self._act(
            perform, ready, guard, keyboard=True, guard_timeout=guard_timeout,
            input_allowance=0 if paste else len(text) * _KEY_INTERVAL_S,
        )

    async def has_label(self, label, *, limit=12):
        """Bounded inspector walk. A miss means unknown. Focus can scroll the app."""
        if not isinstance(label, str) or not label.strip() or not 1 <= limit <= 32:
            raise ValueError("Expected a label and a limit from 1 to 32")
        async with self._operation(3):
            async with AccessibilityAudit(self.hid.rsd) as audit:
                try:
                    await audit.set_show_visuals(False)
                    async for item in audit.iter_elements():
                        if item.element is not None:
                            value = await audit.element_attribute(
                                item.element.identifier, "Label"
                            )
                            if value == label:
                                return True
                        limit -= 1
                        if not limit:
                            break
                finally:
                    await audit.set_app_monitoring_enabled(False)
        return False

    async def launch(self, bundle, ready, *, attach_keyboard=False):
        return await self._act(
            lambda: self.apps.launch_application(bundle, kill_existing=False),
            ready,
            settle=not self.interactive_mode,
            force_display=True,
            attach_keyboard=attach_keyboard or self.attach_on_launch,
        )

    async def tap(self, x, y, *, guard, ready, guard_timeout=None):
        return await self.tap_on(
            lambda s: (x, y) if guard(s) else None,
            ready=ready,
            guard_timeout=guard_timeout,
        )

    async def tap_fast(self, x, y):
        """Low-latency HID tap without pre/post Vision OCR loops."""
        if self.stopped or asyncio.current_task() is not self.owner:
            raise RuntimeError("Session stopped or not owned by this task")
        begin = time.monotonic()
        self.stopped = True
        try:
            await self._display(force=False)
            if self.before_input:
                reason = self.before_input()
                if reason:
                    raise GuardMiss(reason)
            count = self.video.count
            start = time.monotonic()
            self.phase = "input"
            await self.hid.multi_tap(
                [point(x, y, self.geometry)], service_id=self.surface, hold=_FAST_TAP_HOLD_S
            )
            ack = time.monotonic()
            self.phase = "result"
            return Result(
                (start - begin) * 1000,
                (ack - start) * 1000,
                (ack - start) * 1000,
                self.video.count - count,
                0.0,
            )
        finally:
            self.stopped = False

    async def focus_and_type_fast(self, x, y, text, *, focus_delay=0.06, paste=False):
        """Low-latency focus tap + HID text entry without pre/post Vision OCR loops."""
        if self.stopped or asyncio.current_task() is not self.owner:
            raise RuntimeError("Session stopped or not owned by this task")
        begin = time.monotonic()
        enter = self._entry(text, paste=paste)
        self.stopped = True
        try:
            await self._display(force=False)
            if self.keyboard is None:
                self.keyboard = await self.hid.create_keyboard_service()
            if self.before_input:
                reason = self.before_input()
                if reason:
                    raise GuardMiss(reason)
            count = self.video.count
            start = time.monotonic()
            self.phase = "input"
            await self.hid.multi_tap(
                [point(x, y, self.geometry)], service_id=self.surface, hold=_FAST_TAP_HOLD_S
            )
            if focus_delay > 0:
                await asyncio.sleep(focus_delay)
            # Stop may have arrived while focus was moving.
            if self.before_input:
                reason = self.before_input()
                if reason:
                    raise GuardMiss(reason)
            await enter()
            ack = time.monotonic()
            self.phase = "result"
            return Result(
                (start - begin) * 1000,
                (ack - start) * 1000,
                (ack - start) * 1000,
                self.video.count - count,
                0.0,
            )
        finally:
            self.stopped = False

    async def tap_on(self, at, *, ready, guard_timeout=None):
        """Tap where `at` finds its target on the guard screen. None withholds input."""
        target = None

        def guard(screen):
            nonlocal target
            target = at(screen)
            return target is not None

        return await self._act(
            lambda: self.hid.multi_tap(
                [point(*target, self.geometry)], service_id=self.surface, hold=_TAP_HOLD_S
            ),
            ready,
            guard,
            guard_timeout=guard_timeout,
        )

    async def swipe(
        self,
        x1,
        y1,
        x2,
        y2,
        *,
        guard,
        ready,
        duration=_SWIPE_DURATION_S,
        steps=_SWIPE_STEPS,
        guard_timeout=None,
    ):
        path = (*point(x1, y1, self.geometry), *point(x2, y2, self.geometry))
        return await self._act(
            lambda: self.hid.multi_drag(
                [path], steps=steps, duration=duration, service_id=self.surface
            ),
            ready,
            guard,
            guard_timeout=guard_timeout,
        )


@asynccontextmanager
async def bridge(
    *, attach_keyboard=False, expected_device=None, still=False, geometry: ScreenGeometry | None = None, on_frame=None
):
    """Optionally register the keyboard during the first app launch."""
    still = still or not live_capture_supported()
    async with connection(
        expected_device=expected_device, still=still, geometry=geometry, on_frame=on_frame
    ) as (rsd, info, video, detected):
        async with connected_bridge(
            rsd, info, video, still=still, attach_keyboard=attach_keyboard, geometry=detected
        ) as b:
            yield b


@asynccontextmanager
async def connected_bridge(
    rsd,
    info,
    video,
    *,
    still,
    attach_keyboard=False,
    apps=None,
    hid=None,
    watch=None,
    geometry: ScreenGeometry | None = None,
):
    """Open the app, touch and standby services together unless the caller already did."""
    if still:
        touch = nullcontext(StillTouch(rsd))
    elif getattr(video, "media_active", False) is True:
        touch = UniversalHIDServiceService(rsd)
    else:
        touch = touch_session(rsd)
    async with AsyncExitStack() as stack:
        pending = [
            cm
            for cm, have in (
                (AppServiceService(rsd), apps),
                (touch, hid),
                (StandbyWatch(DeviceInfoService(rsd)), watch),
            )
            if have is None
        ]
        opened = iter(await enter_all(stack, *pending))
        apps = apps if apps is not None else next(opened)
        hid = hid if hid is not None else next(opened)
        watch = watch if watch is not None else next(opened)
        current = Bridge(
            apps,
            info,
            hid,
            None if still else await hid.active_touchscreen_service_id(),
            video,
            geometry=geometry,
        )
        current.attach_on_launch = attach_keyboard
        current.watch = watch
        try:
            yield current
        finally:
            current.stopped = True
