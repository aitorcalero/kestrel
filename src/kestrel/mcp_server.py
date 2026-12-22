"""Optional standalone MCP stdio server for Kestrel. Zero private plugin dependencies."""

import builtins
import json
import queue
import sys
import threading
import time

from . import recipes as recipe_store
from .keyboard_hid import prefer_paste, sensitive_field
from .approval import ApprovalRequirement, ApprovalError, ApprovalManager, classify_action, strip_untrusted_authorization
from .consent import ClientApproval, confirm_native, confirm_on_mac, configured_without_prompts
from . import adoption
from .config import BUILD, VERSION, build_id
from .geometry import DEFAULT_GEOMETRY, ScreenGeometry
from .guidance import START, GUIDE, POLICIES, TIPS
from .interrupt import InterruptController
from .plans import bind, reusable
from .routines import expand
from .validator import SCHEMA, expand_select, normalize, simplify, validate
from .worker import Worker

TOOL_NAME = "kestrel"

SHORT_GUIDE = START + " " + POLICIES["external"]

# Available on demand so examples do not inflate every agent turn.
EXAMPLES = {
    "navigate": {"op": "batch", "steps": [
        {"op": "launch", "app": "Clock"}, {"op": "tap", "label": "Stopwatch", "region": "bottom"}]},
    "navigate_and_find": {"op": "batch", "close": True, "steps": [
        {"op": "launch", "app": "Settings"},
        {"op": "swipe", "direction": "up", "until": "Accessibility", "max_swipes": 3},
        {"op": "tap", "label": "Accessibility", "expect": "Display & Text Size"},
        {"op": "tap", "label": "Display & Text Size"}]},
    "scroll_and_open": {"op": "batch", "steps": [
        {"op": "swipe", "direction": "up", "until": "Accessibility", "max_swipes": 3},
        {"op": "tap", "label": "Accessibility"}]},
    "wait_for_screen": {"op": "batch", "steps": [
        {"op": "launch", "app": "Clock"},
        {"op": "wait_for", "absent": "Loading", "stable_ms": 400, "wait_ms": 3500}]},
    "check_playback": {"op": "sample", "capture": "still", "count": 3, "interval_ms": 1100,
                       "label": "Track title", "close": True},
    "check_wifi": {"op": "observe", "close": True},
    "switch_apps": {"op": "batch", "final_only": False, "steps": [
        {"op": "launch", "app": "Clock"}, {"op": "launch", "app": "Settings"}]},
    "search": {"op": "routine", "routine": "search_field", "guard": "Settings",
               "label": "Search", "text": "Keyboard"},
    "scroll_to_label": {"op": "swipe", "direction": "up", "until": "Accessibility", "max_swipes": 3},
    "read_pages": {"op": "routine", "routine": "read_pages", "guard": "Settings", "count": 2},
    "draft_in_reviewed_chat": {"op": "type", "label": "Message", "guard": "Sam", "text": "Hello"},
    "check_existing_draft": {"op": "prepare_message", "frame": "latest-frame", "recipient": "Sam",
                             "text": "Hello", "field_box": [60, 700, 260, 740], "x": 330, "y": 720},
    "turn_off_alarms": {"op": "set_all", "scope": "Clock.Alarms", "target": {"role": "switch", "checked": True},
                        "desired": {"checked": False}, "max_actions": 30, "stop_on_ambiguity": True},
    "verified_control_goal": {"op": "goal", "target": {"role": "switch", "label": "6:00 AM"},
                              "precondition": {"checked": True}, "postcondition": {"checked": False}},
}

output_lock = threading.Lock()


def protocol_print(*args, **kwargs):
    with output_lock:
        builtins.print(*args, **kwargs)


def result_content(payload: dict, images: list[str] | None = None, *, is_error: bool | None = None) -> dict:
    content: list[dict] = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
    for jpeg in images or ():
        content.append({"type": "image", "mimeType": "image/jpeg", "data": jpeg})
    err = ("error" in payload) if is_error is None else bool(is_error)
    return {"content": content, "isError": err}


def interruptible(args: dict) -> bool:
    return ("steps" in args and "op" not in args) or args.get("op") in (
        "setup", "read_clipboard", "tap", "type", "control", "launch", "verified_tap", "verify_field", "prepare_message",
        "select",
        "search",
        "read_list",
        "wait_for",
        "routine",
        "batch",
        "goal",
        "set_all",
        "sample",
        "observe",
        "swipe",
    )


TYPING_RECOVERY = {
    "clipboard_permission_required": "This text needs paste because it has line breaks or non-ASCII characters. "
                                     "Nothing was typed. Drop clipboard=false or get clipboard permission, "
                                     "or type plain ASCII on one line.",
    "text_entry_unsupported": "Paste takes up to 256 characters on one line, or 1000 with multiline=true. "
                              "Nothing was typed. Split the text into smaller entries.",
}


class MCPServer:
    """Self-contained JSON-RPC 2.0 MCP stdio server for Kestrel."""

    def __init__(
        self,
        worker: Worker | None = None,
        *,
        recipes: recipe_store.Recipes | None = None,
        approvals: ApprovalManager | None = None,
        interrupts: InterruptController | None = None,
        enforce_approvals: bool = True,
        confirm=None,
        client_approval=False,
    ):
        self.client_approval = ClientApproval(
            lambda msg: protocol_print(json.dumps(msg), flush=True)
        ) if client_approval else None
        self.confirm = self.client_approval or confirm
        self.client_name = None
        # Only the stdio server records adoption, so tests and embedders never touch the owner's log.
        self.record_adoption = False
        self.policy = ("client" if client_approval else "none" if confirm is configured_without_prompts
                       else "mac" if confirm is confirm_on_mac else "native" if confirm is confirm_native
                       else "external")
        self.worker = worker or Worker(on_progress=self._send_progress)
        self.recipes = recipes or recipe_store.Recipes()
        self.approvals = approvals or ApprovalManager()
        self.interrupts = interrupts or InterruptController()
        self.interrupts.register_on_stop(lambda reason: self.approvals.revoke_all(reason))
        if self.client_approval:
            self.interrupts.register_on_stop(self.client_approval.cancel)
        self.enforce_approvals = enforce_approvals
        self.last_failure: dict = {}
        self.launched_bundle: str | None = None
        self.last_return: int | None = None
        self.last_session_id: str | None = None
        self.last_frame_id: str | None = None
        self.geometry = DEFAULT_GEOMETRY
        self.verified_scope = None

    def _send_progress(self, token, progress, total, op):
        protocol_print(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": token,
                        "progress": progress,
                        "total": total,
                        "message": op,
                    },
                }
            ),
            flush=True,
        )

    def approval_route(self):
        if self.client_approval:
            return "client" if self.client_approval.form else self._local_route("mac")
        return self._local_route(self.policy)

    @staticmethod
    def _local_route(route):
        # Off macOS the "mac" route is a native desktop dialog, so say so to the model.
        if route == "mac" and sys.platform != "darwin":
            return "native"
        return route

    def instructions(self):
        return START + " " + POLICIES[self.approval_route()]

    def guide(self):
        return self.instructions() + "\n" + GUIDE

    def tools_list(self) -> list[dict]:
        return [
            {
                "name": TOOL_NAME,
                "description": self.guide(),
                "inputSchema": SCHEMA,
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            }
        ]

    def _learn(self, op: str, planned, data: dict) -> None:
        start, self.launched_bundle = self.launched_bundle, None
        if planned:
            found = recipe_store.after_launch(planned, data.get("steps", []), start)
            if found:
                bundle, steps = found
                template = reusable(steps)
                if template:
                    self.recipes.record(bundle, template["steps"], recipe_store.succeeded(data))
        if data.get("error") or data.get("closed"):
            return
        if op in ("observe", "inspect"):
            self.launched_bundle = start
            return
        records = data.get("steps") or [{}]
        bundle = data.get("launch_hint") if op == "launch" else records[-1].get("launch_hint")
        if bundle:
            self.launched_bundle = bundle
            offered = []
            for recipe in self.recipes.offer(bundle):
                template = reusable(recipe["steps"])
                if template:
                    offered.append({**recipe, **template})
            if offered:
                data["recipes"] = offered

    def _authorize_typing(self, args):
        """Choose input after binding variables. Clipboard permission lasts one call."""
        paste = []
        for step in args.get("steps", [args]):
            is_type_goal = step.get("op") == "goal" and step.get("goal_action") == "type"
            if step.get("op") != "type" and not is_type_goal:
                continue
            target = step.get("target") if is_type_goal and isinstance(step.get("target"), dict) else step
            if any(sensitive_field(target.get(k)) for k in ("label", "exact_label", "near", "guard")):
                return "handoff_required"
            value = step["text"]
            # HID keys cover one line of US ASCII. Line breaks and other characters need paste.
            needs_paste = not value.isascii() or "\n" in value
            wants_paste = step.get("clipboard") is True or prefer_paste(value)
            if step.get("clipboard") is False or not wants_paste:
                if needs_paste:
                    return "clipboard_permission_required"
                step.pop("clipboard", None)
                continue
            if self.confirm is None:
                if needs_paste or step.get("clipboard"):
                    return "clipboard_permission_required"
                continue
            paste.append(step)
        if paste:
            request = ApprovalRequirement(
                required=True, reason="type_clipboard",
                summary=f"Temporarily use the iPhone clipboard for {len(paste)} field(s)? "
                        "Kestrel will try to restore the clipboard after each paste.",
                content="\n".join(f"{s.get('label') or s.get('near') or 'Field'}: {s['text']}" for s in paste),
            )
            if not self.confirm(request):
                return "approval_denied"
            for step in paste:
                step["clipboard"] = True
        return None

    def handle_call(self, params: dict) -> dict:
        entered = time.monotonic_ns()
        gap = None if self.last_return is None else round((entered - self.last_return) / 1e6, 2)
        worker_start = worker_end = None
        notes: list[str] = []
        raw_args = params.get("arguments", {})
        if isinstance(raw_args, dict) and "steps" in raw_args and "op" not in raw_args:
            raw_args = dict(raw_args, op="batch")
        approval_id = raw_args.get("approval_id") if isinstance(raw_args, dict) else None
        if isinstance(raw_args, dict) and raw_args.get("op") == "verified_tap" and raw_args.get("authorized") is False:
            return result_content({"error": "approval_denied", "executed": False})
        args = strip_untrusted_authorization(raw_args) if self.enforce_approvals else raw_args

        try:
            if isinstance(args, dict) and "op" in args:
                if args.get("op") == "verified_tap" and self.verified_scope:
                    session, scope = self.verified_scope
                    if (session == self.last_session_id and args.get("frame") == self.last_frame_id
                            and set(args) <= {"op", "frame", "close", "approval_id"}):
                        args = {**scope, **args}
                args = normalize(args, notes)
            geom = self.geometry if isinstance(args, dict) and args.get("op") == "prepare_message" else DEFAULT_GEOMETRY
            validate(args, geometry=geom)
            agent_op = args["op"]
            planned = [dict(step) for step in args["steps"]] if agent_op == "batch" else None
            args = simplify(bind(args), geometry=geom)
        except ValueError as exc:
            return result_content({"error": str(exc), "executed": False})

        try:
            if args["op"] == "setup":
                from .onboarding import run_onboarding
                if self.worker.proc is not None:
                    return result_content({"status": "session_open", "verified": False,
                                           "next": "Finish the current task and close the session before setup."})
                ident = params.get("_batch_id")
                def cancelled():
                    marker = self.interrupts.get_marker(str(ident))
                    return marker is None or not marker.exists()
                return result_content(run_onboarding(self.confirm, cancelled, args.get("enable_wifi", False)))
            if args["op"] == "inspect_failure":
                return result_content({"last_device_failure": self.last_failure or None, "build": BUILD})
            if args["op"] == "help":
                return result_content(
                    {"build": BUILD, "current": build_id() == BUILD, "guide": self.guide(), "examples": EXAMPLES, "tips": TIPS,
                     "approvals": self.policy, "approval_route": self.approval_route(),
                     "last_form_result": self.client_approval.last_result if self.client_approval else None}
                )
            if args["op"] in ("stop", "close") or (self.confirm and agent_op == "verified_tap"):
                self.verified_scope = None
            if args["op"] == "stop":
                self.launched_bundle = None
                self.interrupts.stop("user_stop")
                self.worker.close()
                return result_content({"stop_requested": True, "closed": True, "build": BUILD})
            if args["op"] == "close":
                self.launched_bundle = None
                self.approvals.revoke_all("session_closed")
                self.worker.close()
                self.last_frame_id = self.last_session_id = None
                return result_content({"closed": True})

            if self.enforce_approvals:
                req = classify_action(args)
                if req.required:
                    if req.reason == "batch_consequential_forbidden":
                        return result_content({"error": req.reason, "executed": False})
                    if self.confirm and (not self.last_frame_id or not self.last_session_id
                                         or args.get("frame", self.last_frame_id) != self.last_frame_id):
                        return result_content({"error": "fresh_observation_required", "executed": False})
                    if not approval_id:
                        record = self.approvals.request_approval(
                            session_id=self.last_session_id or "default",
                            frame_id=args.get("frame") or self.last_frame_id or "none",
                            action=args,
                            screen=None,
                            requirement=req,
                        )
                        if not self.confirm:
                            return result_content({"error": "approval_required", "executed": False,
                                                   "recoverable": True, "approval": record.to_event()})
                        approval_id = record.approval_id
                        try:
                            decision = "approve" if self.confirm(record) else "deny"
                            self.approvals.decide(approval_id, decision, session_id=record.session_id,
                                                  frame_id=record.frame_id)
                        except ApprovalError as exc:
                            return result_content({"error": exc.code, "executed": False})
                    try:
                        self.approvals.verify_and_consume(
                            approval_id,
                            session_id=self.last_session_id or "default",
                            frame_id=args.get("frame") or self.last_frame_id or "none",
                            action=args,
                            current_screen=None,
                        )
                        args = dict(args, _engine_approved=True)
                        # Without a prompt, the live strict locator already checks the frame,
                        # guard and pixels and can resolve OCR noise before tapping.
                        if not (self.policy == "none" and args["op"] == "tap"
                                and args.get("strict") and "field_box" not in args):
                            args["_reviewed_frame"] = self.last_frame_id
                    except ApprovalError as exc:
                        return result_content(
                            {"error": exc.code, "message": str(exc), "executed": False, "recoverable": True}
                        )

            if args["op"] == "routine":
                args = {
                    "op": "batch",
                    "steps": expand(args),
                    **{k: args[k] for k in ("capture", "close") if k in args},
                }
            elif args["op"] == "select":
                args = {
                    "op": "batch",
                    "steps": expand_select(args, mark=True),
                    **{k: args[k] for k in ("capture", "close", "budget_ms") if k in args},
                }

            if args["op"] == "batch":
                args.setdefault("final_only", not any(step.get("collect") for step in args["steps"]))
            batch_id = params.get("_batch_id")
            if args["op"] == "batch" or batch_id is not None or (self.confirm and interruptible(args)):
                marker = self.interrupts.get_marker(str(batch_id)) if batch_id is not None else None
                if marker is None or not marker.exists():
                    return result_content({"error": "interrupted", "executed": False})
                args = dict(args, _marker=str(marker))
                meta = params.get("_meta")
                if isinstance(meta, dict) and type(meta.get("progressToken")) in (str, int):
                    args["_progress_token"] = meta["progressToken"]

            error = self._authorize_typing(args)
            if error:
                reply = {"error": error, "executed": False}
                if error in TYPING_RECOVERY:
                    reply["recovery"] = TYPING_RECOVERY[error]
                return result_content(reply)
            if "_marker" in args and not marker.exists():
                return result_content({"error": "interrupted", "executed": False})
            close_after = bool(args.get("close"))
            payload = {k: v for k, v in args.items() if k not in ("close", "approval_id")}
            self.verified_scope = None
            worker_start = time.monotonic_ns()
            data = self.worker.request(payload)
            worker_end = time.monotonic_ns()

            withheld = (
                data.get("error")
                and data.get("executed") is False
                and data.get("recoverable")
                and not data.get("uncertain")
                and not data.get("executed_steps")
            )
            if close_after and withheld:
                data["closed"] = False
                data["close_deferred"] = (
                    "Nothing ran, so the session stayed open. Retry with close=true, or call op=close."
                )
            elif close_after or args.get("action") == "lock":
                self.worker.close()
                data["closed"] = True
        except Exception as exc:
            data = {"error": type(exc).__name__, "uncertain": True}

        if (agent_op in ("verify_field", "prepare_message") and data.get("verified") and data.get("frame")
                and data.get("session") and not data.get("error") and not data.get("closed")):
            keys = ("frame", "guard", "text", "x", "y", "field_box", "context_box")
            scope = {k: args[k] for k in keys if k in args}
            scope["frame"] = data["frame"]
            self.verified_scope = data["session"], scope
            data["next_after_review"] = {"op": "verified_tap", "frame": data["frame"], "close": True}
        if data.get("session"):
            self.last_session_id = data["session"]
        if data.get("frame"):
            self.last_frame_id = data["frame"]
            if data.get("size") and data.get("point_scale"):
                self.geometry = ScreenGeometry(*data["size"], data["point_scale"])

        if data.get("closed"):
            self.last_frame_id = self.last_session_id = None
            self.approvals.revoke_all("session_closed")
        self._learn(agent_op, planned, data)
        if self.record_adoption:
            adoption.record(args, data, client=self.client_name)
        if data.get("closed") and data.get("error"):
            data["recoverable"] = False
            data["recovery"] = "Session closed. Observe again before replanning. Do not replay."
        if "error" in data and not data.get("recoverable") and not data.get("closed"):
            self.worker.close()
            data["recovery"] = "Session closed. Inspect before retrying. Never repeat uncertain input."
        owner_step = {
            "Unlock the paired phone or close Notification Center before continuing": "Ask the owner to unlock the phone or close Notification Center, then observe again. Nothing was done.",
            "Wake and unlock the paired phone before continuing": "Ask the owner to wake and unlock the phone, then observe again. Nothing was done.",
            "wifi_unavailable": TIPS["wifi"],
            "screen_capture_unavailable": "The Mac lost the phone screen. Ask the owner to unplug and replug the USB cable, then observe again. Nothing was done.",
        }.get(data.get("error"))
        if data.get("error") == "Missing paired iPhone identity":
            data.update(executed=False, next_call={"op": "setup"},
                        recovery="No phone is paired. Offer first-time setup through op=setup. Do not repeat the original action.")
        if owner_step and not data.get("uncertain") and not data.get("executed_steps"):
            data.update(executed=False, recovery=owner_step, owner_action_required=True)
        if data.get("error"):
            if data.get("recoverable") and data.get("executed") is False:
                data["recovery"] = {
                    "content_changed": "Inspect the new screen. For a complete visible field, use verify_field, then tap.",
                    "context_unverified": "Inspect detail.observed_header. Check the recipient and bounds. "
                                          "Never substitute a status or guess a name.",
                    "field_unverified": "Check the entire visible field and its bounds. Never substitute a fragment.",
                    "no_unique_exact_fallback": "Choose a unique exact label or narrow the region.",
                    "target_not_found": "No line matched the label. detail.closest lists near spellings on this frame.",
                    "frame_too_old": "The screen changed while checks ran. Inspect this fresh frame and replan.",
                    **TYPING_RECOVERY,
                    "requires_video_keyboard_or_drag": "Still capture cannot type or drag. Switch this session with "
                                                       "observe(capture=video), then run only the unfinished steps.",
                    "source_disagreement": "The image and accessibility tree still disagree after a fresh frame. "
                                           "Observe again before choosing a target.",
                    "uncertain_touch_unreconciled": "An earlier input had an uncertain outcome. Observe, check whether "
                                                    "it took effect, then replan. Never replay it blindly.",
                }.get(data["error"], data.get("recovery", "Inspect the current frame before replanning."))
            self.last_failure.clear()
            self.last_failure.update(
                {
                    k: data[k]
                    for k in (
                        "error",
                        "phase",
                        "executed",
                        "uncertain",
                        "recovery",
                        "stopped_at",
                        "checkpoint",
                        "capture_retried",
                    )
                    if k in data
                }
            )
        # Keep the decision and next action visible even to clients truncating OCR output.
        first = ("error", "executed", "verified", "uncertain", "routed", "frame", "recovery", "detail", "next_after_review")
        data = {**{k: data[k] for k in first if k in data}, **data}
        images = data.pop("previews", [])
        if "crop" in data:
            images.append(data.pop("crop"))
        if "jpeg" in data:
            images.append(data.pop("jpeg"))
        if notes:
            data["normalized"] = notes
        backend = {"usb": "kestrel-usb", "wifi": "kestrel-wifi"}.get(data.get("transport"), "kestrel")
        if worker_end is not None:
            data["adapter_ms"] = dict(
                gap=gap,
                prepare=round((worker_start - entered) / 1e6, 2),
                worker=round((worker_end - worker_start) / 1e6, 2),
                finish=round((time.monotonic_ns() - worker_end) / 1e6, 2),
            )
        return result_content({"backend": backend, "build": BUILD, **data}, images=images)

    def _listen_lines(self, source):
        try:
            for line in source:
                try:
                    msg = json.loads(line)
                    if self.client_approval and isinstance(msg, dict) and "method" not in msg:
                        self.client_approval.receive(msg)
                        continue
                    params = msg.get("params", {})
                    method, ident = msg.get("method"), msg.get("id")
                    if method == "notifications/cancelled" and params.get("requestId") is not None:
                        self.interrupts.stop("interrupted", turn_id=str(params["requestId"]))
                    if (
                        method == "tools/call"
                        and params.get("name") == TOOL_NAME
                        and type(ident) in (int, str)
                    ):
                        args = params.get("arguments", {})
                        if args == {"op": "stop"} or args == {"op": "close"}:
                            self.interrupts.stop("user_stop")
                        if interruptible(args):
                            self.interrupts.create_marker(str(ident))
                            params["_batch_id"] = ident
                            line = json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
                except (ValueError, TypeError, AttributeError):
                    pass
                yield line
        finally:
            self.interrupts.stop("eof")

    def handle_rpc(self, msg: dict) -> dict | None:
        method = msg.get("method")
        ident = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
            self.client_name = info.get("name") if isinstance(info.get("name"), str) else None
            if self.client_approval:
                self.client_approval.negotiate(params)
            return {
                "jsonrpc": "2.0",
                "id": ident,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "kestrel", "version": VERSION},
                    "instructions": self.instructions(),
                },
            }
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": ident, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": ident, "result": {"tools": self.tools_list()}}
        if method == "tools/call":
            if params.get("name") != TOOL_NAME:
                return {
                    "jsonrpc": "2.0",
                    "id": ident,
                    "error": {"code": -32602, "message": f"Unknown tool: {params.get('name')}"},
                }
            try:
                res = self.handle_call(params)
            finally:
                if params.get("_batch_id") is not None:
                    self.interrupts.finish_marker(str(params["_batch_id"]))
                self.last_return = time.monotonic_ns()
            return {"jsonrpc": "2.0", "id": ident, "result": res}
        if ident is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": ident,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve(self, stdin=None) -> None:
        self.record_adoption = True
        source = stdin if stdin is not None else sys.stdin
        # Keep reading cancellations while the execution thread waits for the phone.
        incoming = queue.SimpleQueue()

        def read():
            try:
                for line in self._listen_lines(source):
                    incoming.put(line)
            finally:
                incoming.put(None)

        threading.Thread(target=read, name="kestrel-stdio", daemon=True).start()
        try:
            for line in iter(incoming.get, None):
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    protocol_print(
                        json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}),
                        flush=True,
                    )
                    continue
                reply = self.handle_rpc(msg)
                if reply is not None:
                    protocol_print(json.dumps(reply, ensure_ascii=False), flush=True)
        finally:
            self.worker.shutdown()


def main(*, approvals="none") -> None:
    worker = Worker()
    worker.enable_spare()
    confirm = confirm_native if approvals == "native" else confirm_on_mac
    if approvals == "none":
        print("Kestrel prompts disabled for this server, including clipboard, sends and purchases.", file=sys.stderr)
        confirm = configured_without_prompts
    server = MCPServer(worker, confirm=confirm, client_approval=approvals == "client")
    worker._on_progress = server._send_progress
    server.serve()


if __name__ == "__main__":
    main()
