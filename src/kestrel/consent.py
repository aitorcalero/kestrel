"""One outstanding approval per serial MCP connection."""

import json
import secrets
import subprocess
import threading
import time
import sys
import unicodedata

TIMEOUT = 45
APPROVAL_MODES = ("mac", "native", "client", "none")


def configured_without_prompts(record):
    """Local startup policy only. Keep frame validation and the single-use ledger active."""
    return True


def quoted(value):
    # Keep untrusted labels and drafts from inserting fake rows or reversing text.
    text = json.dumps(str(value), ensure_ascii=False)
    return "".join(ascii(c)[1:-1] if unicodedata.category(c) in {"Cf", "Zl", "Zp"} else c for c in text)


def _wifi_off_hint():
    if sys.platform == "darwin":
        return "You can turn this off in Finder."
    return "You can turn this off by unpairing the device in your pairing tool."


def card(record):
    title = {
        "enable_wifi": "Enable wireless connections?",
        "pair_device": "Pair this iPhone with Kestrel?",
        "verified_field_commit": "Confirm a tap beside a text field",
        "consequential_control": "Confirm a tap",
        "strict_tap_review": "Confirm a restricted tap",
        "consequential_control_search": "Submit this search?",
        "consequential_control_lock": "Lock your iPhone?",
        "consequential_control_paste": "Paste from your iPhone clipboard?",
        "read_clipboard": "Share your iPhone clipboard with this client?",
        "type_clipboard": "Use your iPhone clipboard for typing?",
    }.get(record.reason, "Confirm iPhone action")
    rows = [title]
    if record.reason == "verified_field_commit":
        rows.append("Check the field and the adjacent button before tapping.")
    elif record.reason != "strict_tap_review":
        rows.append("Request: " + quoted(record.summary))
    if record.target and record.target != record.summary:
        rows.append("Target: " + quoted(record.target))
    if record.content is not None:
        rows.append("Content: " + quoted(record.content))
    if record.reason == "enable_wifi":
        rows.append("Keep USB connected while the setting is checked. " + _wifi_off_hint())
    elif record.reason == "pair_device":
        rows.append("Only approve if the phone connected by USB is yours. No screen image is taken during pairing.")
    else:
        rows.append("Check the actual app and destination on your iPhone. Only approve this request once.")
    return "\n\n".join(rows)


def _osascript_dialog(record):
    script = """
    ObjC.import('Foundation')
    const app = Application.currentApplication()
    app.includeStandardAdditions = true
    const input = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
    const message = ObjC.unwrap($.NSString.alloc.initWithDataEncoding(input, $.NSUTF8StringEncoding))
    const reply = app.displayDialog(message, {withTitle: 'Kestrel • iPhone approval',
        buttons: ['Deny', 'Approve once'], defaultButton: 'Deny', givingUpAfter: 45})
    reply.gaveUp ? 'Deny' : reply.buttonReturned
    """
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
            input=card(record), capture_output=True, text=True, timeout=TIMEOUT + 5,
        )
        return result.returncode == 0 and result.stdout.strip() == "Approve once"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _desktop_dialog(record):
    from .platform import approvals

    return approvals.confirm(card(record))


def confirm_on_mac(record):
    """macOS osascript dialog. On Windows and Linux the same mode uses the native adapter."""
    if sys.platform == "darwin":
        return _osascript_dialog(record)
    try:
        return _desktop_dialog(record)
    except Exception:
        return False


def confirm_native(record):
    """OS-native approval dialog (alias mode 'native'). Anything unexpected denies."""
    try:
        if sys.platform == "darwin":
            return _osascript_dialog(record)
        return _desktop_dialog(record)
    except Exception:
        return False


class ClientApproval:
    def __init__(self, send):
        self.send = send
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.pending = None
        self.last_result = None
        self.form = False
        self.explicit_mode = False

    def negotiate(self, params):
        caps = params.get("capabilities")
        modes = caps.get("elicitation") if isinstance(caps, dict) else None
        self.form = isinstance(modes, dict) and (not modes or isinstance(modes.get("form"), dict))
        version = params.get("protocolVersion")
        self.explicit_mode = isinstance(version, str) and version >= "2025-11-25"

    def cancel(self, reason):
        with self.lock:
            if self.pending:
                self.cancelled = True
                self.last_result = "interrupted"
                self.ready.set()

    def receive(self, msg):
        with self.lock:
            if not self.pending or self.ready.is_set() or msg.get("id") != self.pending:
                return
            result = msg.get("result")
            self.last_result = "invalid_response"
            if "error" in msg:
                self.last_result = "client_error"
            elif msg.get("jsonrpc") == "2.0" and isinstance(result, dict):
                action = result.get("action")
                content = result.get("content")
                if action in ("decline", "cancel"):
                    self.last_result = action
                elif action == "accept" and isinstance(content, dict):
                    answer = content.get("approve")
                    if isinstance(answer, bool):
                        self.last_result = "approved" if answer else "unchecked"
            self.ready.set()

    def __call__(self, record):
        if not self.form:
            return confirm_on_mac(record)
        ident = "consent-" + secrets.token_hex(16)
        params = {
            "message": card(record),
            "requestedSchema": {
                "type": "object",
                "properties": {"approve": {"type": "boolean", "title": "Approve once", "default": False}},
                "required": ["approve"],
            },
        }
        if self.explicit_mode:
            params["mode"] = "form"
        with self.lock:
            self.cancelled = False
            self.pending = ident
            self.ready.clear()
            self.last_result = None
        deadline = time.monotonic() + TIMEOUT
        try:
            self.send(dict(jsonrpc="2.0", id=ident, method="elicitation/create", params=params))
            received = self.ready.wait(TIMEOUT)
            with self.lock:
                expired = not received or time.monotonic() >= deadline
                cancelled = self.cancelled or expired
                if expired:
                    self.last_result = "timeout"
                approved = self.last_result == "approved" and not cancelled
            if cancelled:
                self.send(dict(jsonrpc="2.0", method="notifications/cancelled",
                               params={"requestId": ident, "reason": "Approval expired or interrupted"}))
            return approved
        finally:
            with self.lock:
                self.pending = None
