"""Unified Kestrel command-line interface."""

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

from .consent import APPROVAL_MODES
from .config import BUILD, PROTOCOL_VERSION, VERSION
from .mcp_server import main as mcp_main
from .protocol import EngineServer
from .stream import PreviewConfig, PreviewStream
from .worker import AsyncSessionHost


def _print_json(data: dict) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _cmd_pair(args: argparse.Namespace) -> int:
    from .pairing import list_usb_devices, pair_device, unpair_device
    if args.unpair:
        res = unpair_device()
        if args.json:
            _print_json(res)
        elif res["removed"]:
            print("Unpaired Kestrel device and cleared cached app list.")
        else:
            print("No paired Kestrel device was configured.")
        return 0

    if args.list:
        devices = asyncio.run(list_usb_devices())
        if args.json:
            _print_json({"devices": devices})
        elif not devices:
            print("No USB iOS devices found.")
        else:
            for idx, dev in enumerate(devices, 1):
                print(f"{idx}. {dev['udid']} ({dev['connection_type']})")
        return 0

    outcome = asyncio.run(pair_device(udid=args.udid, verify_display=not args.skip_display))
    if args.json:
        _print_json(outcome.to_dict())
    elif outcome.ok:
        label = outcome.name or "iPhone"
        disp = (
            f"{outcome.display['width']}x{outcome.display['height']} @{outcome.display['point_scale']}x"
            if outcome.display
            else "display not verified"
        )
        print(f"Paired {label} (iOS {outcome.ios_version or 'unknown'}, {disp}).")
        print(f"Saved state to {outcome.state_path}")
        if outcome.remediation:
            print(f"Note: {outcome.remediation}")
    else:
        print(f"Pairing failed ({outcome.error}).", file=sys.stderr)
        if outcome.remediation:
            print(outcome.remediation, file=sys.stderr)
    return 0 if outcome.ok else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import run_doctor
    report = asyncio.run(run_doctor(offline=args.offline, transport=args.transport))
    if args.json:
        _print_json(report)
    else:
        print(f"Kestrel {report['version']} ({report['build']})")
        for chk in report["checks"]:
            tag = {"pass": "PASS", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}[chk["status"]]
            print(f"[{tag}] {chk['name']}: {chk['summary']}")
            if chk.get("remediation"):
                print(f"       -> {chk['remediation']}")
        s = report["summary"]
        print(f"Summary: {s['passed']} passed, {s['warned']} warned, {s['failed']} failed, {s['skipped']} skipped")
    return 0 if report["ok"] else 1


def _cmd_engine(_args: argparse.Namespace) -> int:
    from .doctor import run_doctor
    host = AsyncSessionHost()
    server = EngineServer(
        executor=host.execute_action,
        open_session=host.open_session,
        close_session=host.close_session,
        run_doctor=lambda cmd: asyncio.run(
            run_doctor(offline=bool(cmd.get("offline")), transport=cmd.get("transport", "auto"))
        ),
        get_screen=host.current_screen,
    )
    try:
        server.serve(sys.stdin)
    finally:
        host.shutdown()
    return 0


def _cmd_runner(args: argparse.Namespace) -> int:
    from .runner import diagnose_runner_setup
    report = diagnose_runner_setup(host=args.host, port=args.port)
    if args.json:
        _print_json(report)
    else:
        print(f"Optional Kestrel runner status: {report['status']} (required for Mac control: no)")
        for lim in report["limitations_before_setup"]:
            print(f"  - {lim}")
    return 0


def _cmd_mvp_check(args: argparse.Namespace) -> int:
    from .device_backend import FakeDeviceBackend, LiveDeviceBackend, run_mvp
    from .geometry import DEFAULT_GEOMETRY

    if args.fake:
        backend = FakeDeviceBackend()
        confirm_pair = lambda device: True  # noqa: E731
        ocr_fn = lambda jpeg: backend.lines()  # noqa: E731
    else:
        from . import ocr

        backend = LiveDeviceBackend()

        def confirm_pair(device):
            if not sys.stdin.isatty():
                return False  # fail closed without an interactive owner
            return input("Pair the connected iPhone with this computer? Type 'yes' to approve: ").strip() == "yes"

        def ocr_fn(jpeg):
            return [line.text for line in ocr.recognize(jpeg, DEFAULT_GEOMETRY)]

    results = [r.to_dict() for r in run_mvp(backend, confirm_pair=confirm_pair, ocr_fn=ocr_fn)]
    ok = all(r["status"] == "pass" for r in results)
    if args.json:
        _print_json({"ok": ok, "fake": bool(args.fake), "steps": results})
    else:
        for r in results:
            print(f"[{r['status']}] {r['step']}" + (f": {r['detail']}" if r["detail"] else ""))
    return 0 if ok else 1


def _cmd_mcp(_args: argparse.Namespace) -> int:
    mcp_main(approvals=_args.approvals or "none")
    return 0


def _cmd_stream(args: argparse.Namespace) -> int:
    from .session import open_phone, paired_device
    async def _run():
        serial = paired_device()
        cfg = PreviewConfig(
            enabled=True,
            max_fps=args.fps,
            quality=args.quality,
            transport="socket" if args.socket else "ndjson",
            socket_path=Path(args.socket).expanduser() if args.socket else None,
        )
        stream = PreviewStream(
            session_id="cli",
            config=cfg,
            on_event=(lambda ev: print(json.dumps(ev, separators=(",", ":")), flush=True)) if not args.socket else None,
        )
        try:
            stream.start()
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 1
        try:
            async with open_phone(serial, still=False, on_frame=stream.offer) as (route, b):
                if args.socket:
                    print(
                        json.dumps(
                            {
                                "ready": True,
                                "transport": route,
                                "geometry": b.geometry.to_dict(),
                                "socket_path": str(stream.socket_path),
                            }
                        ),
                        flush=True,
                    )
                deadline = time.monotonic() + args.duration if args.duration else None
                while deadline is None or time.monotonic() < deadline:
                    await asyncio.sleep(0.2)
        finally:
            stream.stop()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass
    return 0


def _approval_options(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--approvals", choices=APPROVAL_MODES,
                       help="none (default, no prompts), mac or native dialogs, or client forms (recommended on Windows and Linux).")
    group.add_argument("--full-access", dest="approvals", action="store_const", const="none",
                       help="Disable all Kestrel prompts, including clipboard, sends, purchases and deletions.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kestrel", description="Kestrel standalone iPhone control engine.")
    parser.add_argument("--version", action="store_true", help="Show Kestrel version and build ID.")
    sub = parser.add_subparsers(dest="command")

    from .setup import CLIENTS, setup
    wizard = sub.add_parser("setup", help="Pair, check capture and connect an MCP client.")
    wizard.add_argument("--agent", action="store_true", help="Register --client noninteractively and return JSON. Continue pairing through MCP.")
    wizard.add_argument("--client", choices=CLIENTS)
    _approval_options(wizard)
    wizard.add_argument("--dry-run", action="store_true", help="Preview client registration without accessing your phone.")
    wizard.set_defaults(func=setup)

    p_pair = sub.add_parser("pair", help="Pair and pin a USB iPhone for Kestrel.")
    p_pair.add_argument("--list", action="store_true", help="List connected USB iOS devices.")
    p_pair.add_argument("--udid", help="Select a specific USB UDID when multiple devices are connected.")
    p_pair.add_argument("--unpair", action="store_true", help="Clear the paired device record.")
    p_pair.add_argument("--skip-display", action="store_true", help="Skip live CoreDevice display check during pairing.")
    p_pair.add_argument("--json", action="store_true", help="Output JSON.")
    p_pair.set_defaults(func=_cmd_pair)

    p_doc = sub.add_parser("doctor", help="Check runtime, capture, permissions, and device readiness.")
    p_doc.add_argument("--offline", action="store_true", help="Run host checks only without touching USB or Wi-Fi.")
    p_doc.add_argument("--transport", choices=("auto", "usb", "wifi"), default="auto", help="Transport checks to run.")
    p_doc.add_argument("--json", action="store_true", help="Output JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    p_mvp = sub.add_parser("mvp-check", help="Run the nine MVP steps on a real iPhone, or with --fake on an in-memory device. After the pairing prompt, the real-device run launches apps, taps and types without further approval prompts.")
    p_mvp.add_argument("--fake", action="store_true", help="Use the in-memory fake device (no hardware).")
    p_mvp.add_argument("--json", action="store_true", help="Output JSON.")
    p_mvp.set_defaults(func=_cmd_mvp_check)

    p_eng = sub.add_parser("engine", help="Run the versioned NDJSON sidecar protocol over stdio.")
    p_eng.set_defaults(func=_cmd_engine)

    p_mcp = sub.add_parser("mcp", help="Run the optional standalone MCP stdio server.")
    _approval_options(p_mcp)
    p_mcp.set_defaults(func=_cmd_mcp)

    p_stream = sub.add_parser("stream", help="Expose the live capture preview stream over a UNIX socket or NDJSON.")
    p_stream.add_argument("--socket", help="UNIX domain socket path for binary preview frames.")
    p_stream.add_argument("--fps", type=float, default=15.0, help="Maximum preview frame rate (1-30).")
    p_stream.add_argument("--quality", type=int, default=75, help="JPEG quality (30-95).")
    p_stream.add_argument("--duration", type=float, default=None, help="Optional seconds to stream before exiting.")
    p_stream.set_defaults(func=_cmd_stream)

    p_run = sub.add_parser("runner", help="Inspect optional Kestrel on-device runner status, prerequisites, and setup guidance.")
    p_run.add_argument("--host", default="127.0.0.1", help="Runner host (loopback default).")
    p_run.add_argument("--port", type=int, default=8200, help="Runner port.")
    p_run.add_argument("--json", action="store_true", help="Output JSON.")
    p_run.set_defaults(func=_cmd_runner)

    p_ver = sub.add_parser("version", help="Print version, protocol version, and build fingerprint.")
    p_ver.add_argument("--json", action="store_true", help="Output JSON.")
    p_ver.set_defaults(
        func=lambda a: (
            _print_json({"version": VERSION, "protocol_version": PROTOCOL_VERSION, "build": BUILD})
            if a.json
            else print(f"kestrel {VERSION} (protocol {PROTOCOL_VERSION}, build {BUILD})")
        )
        or 0
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"kestrel {VERSION} ({BUILD})")
        return 0
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
