"""First-run guidance. Never return device identifiers, screen contents or raw errors."""

import asyncio

from .approval import ApprovalRequirement
from .doctor import WIFI_HINT, host_noun, run_doctor
from .pairing import list_usb_devices, pair_device
from .state import DEVICE_FILE, device_lock, read_device_record, state_root

CONNECT = f"Connect one unlocked iPhone to this {host_noun()} by USB. Accept Trust on both devices."
DEVELOPER = "Enable Developer Mode in Settings > Privacy & Security on the iPhone. Restart and unlock it."
VERIFY = "Open Clock or another screen you are comfortable sharing. The client may forward screenshots and text to its provider."


def handoff(status, message):
    return {"status": status, "owner_action_required": True, "next": message,
            "next_call": {"op": "setup"}, "verified": False}


async def enable_wireless(serial, confirm, cancelled):
    from pymobiledevice3.lockdown import create_using_usbmux

    attempted = False
    try:
        with device_lock():
            if (read_device_record() or {}).get("udid") != serial:
                return handoff("pairing_changed", "Check the paired iPhone before continuing.")
            async with await create_using_usbmux(serial=serial, connection_type="USB", autopair=False) as device:
                if not await device.get_enable_wifi_connections():
                    request = ApprovalRequirement(required=True, reason="enable_wifi",
                        summary="Allow this paired iPhone to accept wireless connections. The setting persists after setup.")
                    if cancelled():
                        return {"error": "interrupted", "executed": False}
                    if not confirm or not confirm(request):
                        return {"error": "approval_denied", "executed": False}
                    if cancelled():
                        return {"error": "interrupted", "executed": False}
                    attempted = True
                    await device.set_enable_wifi_connections(True)
                    if not await device.get_enable_wifi_connections():
                        return handoff("finder_required", WIFI_HINT + " Unplug USB before checking Wi-Fi.")
    except BlockingIOError:
        return handoff("device_busy", "Close the other phone session before continuing.")
    except Exception:
        return dict(handoff("finder_required", WIFI_HINT + " Unplug USB before checking Wi-Fi."), uncertain=attempted)
    return handoff("unplug_usb", "Wireless connections are enabled. Keep both devices on the same Wi-Fi and unplug USB.")


async def onboard(confirm, cancelled, enable_wifi=False):
    """Resume from real USB and saved pairing state. No capture or phone input."""
    if cancelled():
        return {"error": "interrupted", "executed": False}
    saved = read_device_record()
    if not saved and (state_root() / DEVICE_FILE).exists():
        return handoff("invalid_pairing", "Review the existing Kestrel pairing record before replacing it.")
    devices = await list_usb_devices()
    if len(devices) > 1:
        return handoff("multiple_devices", "Leave only the intended iPhone connected by USB.")
    if not devices and not saved:
        return handoff("connect_usb", CONNECT)
    if saved and devices and devices[0]["udid"] != saved["udid"]:
        return handoff("different_device", "Connect the previously paired iPhone. Its pairing was preserved.")
    if enable_wifi and saved and devices:
        return await enable_wireless(saved["udid"], confirm, cancelled)
    if enable_wifi and not saved:
        return handoff("pair_first", "Complete USB pairing before enabling Wi-Fi.")
    if not saved:
        request = ApprovalRequirement(
            required=True, reason="pair_device",
            summary=f"Pair the connected iPhone with this {host_noun()} and remember it for future Kestrel sessions.",
        )
        if cancelled():
            return {"error": "interrupted", "executed": False}
        if not confirm or not confirm(request):
            return {"error": "approval_denied", "executed": False}
        if cancelled():
            return {"error": "interrupted", "executed": False}
        result = await pair_device(udid=devices[0]["udid"], verify_display=False, first_only=True)
        if not result.ok:
            if result.error == "pairing_changed":
                return handoff("pairing_changed", "Check the newly paired iPhone before continuing.")
            if result.error == "device_busy":
                return handoff("device_busy", "Close the other phone session before continuing.")
            return handoff("trust_required", CONNECT)
        if result.developer_mode is False:
            return handoff("developer_mode", DEVELOPER)
    if cancelled():
        return {"error": "interrupted", "verified": False}
    route = "usb" if devices else "wifi"
    report = await run_doctor(transport=route)
    checks = {c["name"]: c for c in report["checks"]}
    if route == "usb":
        usb = checks["usb_device"]
        if usb["status"] != "pass":
            if usb.get("details", {}).get("developer_mode") is False:
                return handoff("developer_mode", DEVELOPER)
            return handoff("trust_required", CONNECT)
        tunnel = checks["coredevice_tunnel"]
        if tunnel["status"] == "warn":
            return handoff("device_busy", "Close the other phone session before continuing.")
        if tunnel["status"] != "pass":
            return handoff("display_unavailable", "Keep the phone awake and upright. Check Developer Mode and unlock it.")
    elif checks["wifi_tunnel"]["status"] != "pass":
        return handoff("wifi_unavailable", WIFI_HINT + " Then unplug USB, or leave it attached to use USB.")
    if not report["ok"]:
        return handoff("host_check_failed", "Check kestrel doctor --offline on this Mac.")
    response = {"status": "ready_to_verify", "transport": route, "verified": False,
                "next": VERIFY, "next_call": {"op": "observe", "close": True}}
    if route == "usb":
        response["optional_wifi"] = {"if_requested": {"op": "setup", "enable_wifi": True},
                                     "fallback": WIFI_HINT}
    return response


def run_onboarding(confirm, cancelled, enable_wifi=False):
    try:
        return asyncio.run(asyncio.wait_for(onboard(confirm, cancelled, enable_wifi), timeout=90))
    except Exception as exc:
        return {"status": "setup_incomplete", "verified": False, "reason": type(exc).__name__,
                "next": "Check USB, Trust and Developer Mode. Resume setup after resolving the issue."}
