"""DeviceBackend interface plus the in-memory fake and the MVP verification flow.

LiveDeviceBackend wraps the existing engine (pairing.py for discovery and pairing, the worker
and session code built on bridge.py and still.py for screen and input). Nothing here has been
validated against a real iPhone. FakeDeviceBackend lets every step run without hardware."""

import asyncio
import base64
from dataclasses import dataclass
from typing import Callable, Protocol

# Smallest valid JPEG (1x1 gray). Enough for MCP image content; the fake never decodes it.
_TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////"
    "wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA="
)


class DeviceBackend(Protocol):
    def discover(self) -> list[dict]: ...

    def pair(self, udid: str) -> dict: ...

    def screenshot(self) -> bytes: ...

    def tap(self, label: str | None = None, x: int | None = None, y: int | None = None) -> dict: ...

    def type_text(self, text: str, label: str | None = None) -> dict: ...

    def launch_app(self, app: str) -> dict: ...

    def ax_tree(self) -> list[dict]: ...


class FakeDeviceBackend:
    """Deterministic in-memory phone. Records every call so tests can assert order."""

    def __init__(self, devices=None, apps=("Clock", "Settings")):
        self.devices = [{"udid": "FAKE-UDID-0001", "name": "Fake iPhone"}] if devices is None else list(devices)
        self.apps = tuple(apps)
        self.paired = None
        self.app = "Home"
        self.typed = ""
        self.calls: list[tuple] = []

    def _need_pair(self):
        if self.paired is None:
            raise RuntimeError("not paired")

    def discover(self):
        self.calls.append(("discover",))
        return [dict(d) for d in self.devices]

    def pair(self, udid):
        self.calls.append(("pair", udid))
        if udid not in {d["udid"] for d in self.devices}:
            return {"ok": False, "error": "device_not_found"}
        self.paired = udid
        return {"ok": True, "udid": udid}

    def lines(self):
        rows = [self.app, "Search"]
        if self.typed:
            rows.append(self.typed)
        return rows

    def screenshot(self):
        self._need_pair()
        self.calls.append(("screenshot",))
        return _TINY_JPEG

    def tap(self, label=None, x=None, y=None):
        self._need_pair()
        self.calls.append(("tap", label, x, y))
        if label and label not in self.lines():
            return {"executed": False, "error": "target_not_found"}
        return {"executed": True}

    def type_text(self, text, label=None):
        self._need_pair()
        self.calls.append(("type", text, label))
        self.typed = text
        return {"executed": True}

    def launch_app(self, app):
        self._need_pair()
        self.calls.append(("launch", app))
        if app not in self.apps:
            return {"executed": False, "error": "app_not_found"}
        self.app = app
        self.typed = ""
        return {"executed": True}

    def ax_tree(self):
        self._need_pair()
        self.calls.append(("ax_tree",))
        return [{"role": "staticText", "label": row} for row in self.lines()]


class LiveDeviceBackend:
    """Real device through the existing engine. Hardware behavior is unvalidated."""

    def __init__(self, worker=None):
        self._worker = worker

    @property
    def worker(self):
        if self._worker is None:
            from .worker import Worker

            self._worker = Worker()
        return self._worker

    def discover(self):
        from .pairing import list_usb_devices

        return asyncio.run(list_usb_devices())

    def pair(self, udid):
        from .pairing import pair_device

        outcome = asyncio.run(pair_device(udid=udid))
        return {"ok": bool(getattr(outcome, "ok", False)), "error": getattr(outcome, "error", None)}

    def _op(self, **args):
        return self.worker.request(args)

    def screenshot(self):
        data = self._op(op="observe", capture="still")
        raw = data.get("jpeg")
        if not raw:
            raise RuntimeError(data.get("error") or "no_screenshot")
        return base64.b64decode(raw)

    def tap(self, label=None, x=None, y=None):
        return self._op(op="tap", **({"label": label} if label else {"x": x, "y": y}))

    def type_text(self, text, label=None):
        return self._op(op="type", text=text, **({"label": label} if label else {}))

    def launch_app(self, app):
        return self._op(op="launch", app=app)

    def ax_tree(self):
        return self._op(op="observe", view="elements").get("elements", [])


class BackendWorker:
    """Worker-shaped adapter so the MCP server can drive any DeviceBackend."""

    proc = None

    def __init__(self, backend: DeviceBackend, ocr_fn: Callable | None = None):
        self.backend = backend
        self.ocr_fn = ocr_fn
        self._on_progress = None

    def request(self, payload):
        op = payload.get("op")
        try:
            if op == "observe":
                shot = self.backend.screenshot()
                rows = list(self.ocr_fn(shot)) if self.ocr_fn else []
                return {"executed": True, "lines": rows, "jpeg": base64.b64encode(shot).decode()}
            if op == "launch":
                return self.backend.launch_app(payload["app"])
            if op == "tap":
                return self.backend.tap(payload.get("label"), payload.get("x"), payload.get("y"))
            if op == "type":
                return self.backend.type_text(payload["text"], payload.get("label"))
        except Exception as exc:
            return {"error": type(exc).__name__, "executed": False}
        return {"error": "unsupported_op", "executed": False}

    def close(self):
        return None

    def shutdown(self):
        return None


STEPS = ("detect", "pair", "screenshot", "ocr", "open_app", "tap", "type", "mcp_exposure", "verify")


@dataclass
class StepResult:
    name: str
    status: str  # pass, fail or skip
    detail: str = ""

    def to_dict(self):
        return {"step": self.name, "status": self.status, "detail": self.detail}


def _call(server, **args):
    import json

    server.interrupts.create_marker("mvp")
    try:
        result = server.handle_call({"arguments": args, "_batch_id": "mvp"})
    finally:
        server.interrupts.finish_marker("mvp")
    return json.loads(result["content"][0]["text"]), result


def run_mvp(backend: DeviceBackend, *, confirm_pair: Callable[[dict], bool], ocr_fn: Callable | None = None,
            app: str = "Clock", tap_label: str = "Search", text: str = "Kestrel") -> list[StepResult]:
    """Run the nine MVP steps in order and stop at the first failure.

    Pairing needs explicit owner consent: confirm_pair must return True or the step fails
    closed. ocr_fn(jpeg) returns recognized line texts."""
    from .consent import configured_without_prompts
    from .mcp_server import MCPServer

    out: list[StepResult] = []

    def step(name, ok, detail=""):
        out.append(StepResult(name, "pass" if ok else "fail", "" if ok else detail))
        return ok

    devices = backend.discover()
    if not step("detect", len(devices) == 1, f"{len(devices)} device(s) found; connect exactly one"):
        return _skip_rest(out)
    if not step("pair", False if not confirm_pair(devices[0]) else backend.pair(devices[0]["udid"]).get("ok", False),
                "owner approval was denied or the phone did not accept Trust"):
        return _skip_rest(out)
    server = MCPServer(BackendWorker(backend, ocr_fn), confirm=configured_without_prompts)
    data, result = _call(server, op="observe")
    has_image = any(item["type"] == "image" for item in result["content"])
    if not step("screenshot", has_image and not data.get("error"), data.get("error") or ""):
        return _skip_rest(out)
    if not step("ocr", bool(data.get("lines")), "no text recognized"):
        return _skip_rest(out)
    data, _ = _call(server, op="launch", app=app)
    if not step("open_app", data.get("executed") is True, data.get("error") or ""):
        return _skip_rest(out)
    data, _ = _call(server, op="tap", label=tap_label, guard=app)
    if not step("tap", data.get("executed") is True, data.get("error") or ""):
        return _skip_rest(out)
    data, _ = _call(server, op="type", label=tap_label, text=text)
    if not step("type", data.get("executed") is True, data.get("error") or ""):
        return _skip_rest(out)
    tools = server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    ops = tools[0]["inputSchema"].get("properties", {}).get("op", {}).get("enum", []) if tools else []
    if not step("mcp_exposure", [t["name"] for t in tools] == ["kestrel"] and "observe" in ops, "kestrel tool or observe op missing"):
        return _skip_rest(out)
    data, _ = _call(server, op="observe")
    step("verify", text in (data.get("lines") or []), "typed text not visible after OCR")
    return out


def _skip_rest(done: list[StepResult]) -> list[StepResult]:
    seen = {r.name for r in done}
    done.extend(StepResult(n, "skip", "earlier step failed") for n in STEPS if n not in seen)
    return done
