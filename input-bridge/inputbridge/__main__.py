# SPDX-License-Identifier: AGPL-3.0-or-later
"""python3 -m inputbridge [--iface NAME | --bind IP] [--port N] [--dry-run]"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import secrets
import signal
import sys
from dataclasses import asdict
from pathlib import Path

from .gestures import GestureConfig
from .netutil import default_route_iface, ensure_cert, iface_ipv4, server_ssl_context

log = logging.getLogger("inputbridge")


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="inputbridge",
                                description="Phone touchpad + keyboard relay over HTTPS/WebSocket.")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--iface", help="bind to this interface's IPv4 (default: the default-route interface)")
    where.add_argument("--bind", metavar="IP", help="bind to this IP address")
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--dry-run", action="store_true", help="log input events instead of injecting them")
    p.add_argument("--mode", choices=("touchpad", "mouse"), default="touchpad",
                   help="touchpad (default): raw touches -> virtual multitouch touchpad, libinput "
                        "does the gestures; mouse: the daemon recognizes gestures and drives a "
                        "relative mouse (for hosts without libinput touchpad gestures)")
    p.add_argument("--sens", type=float, default=GestureConfig.sens, help="pointer counts per CSS px (%(default)s)")
    p.add_argument("--accel", type=float, default=GestureConfig.accel, help="acceleration strength, 0 = off (%(default)s)")
    p.add_argument("--scroll", type=float, default=GestureConfig.scroll_factor,
                   help="hi-res wheel units per CSS px; 120 = one detent (%(default)s)")
    p.add_argument("--no-natural", action="store_true", help="traditional (non-natural) scroll direction")
    p.add_argument("--no-qr", action="store_true", help="do not print the QR code")
    p.add_argument("--no-pacing", action="store_true",
                   help="apply late bursts of pointer motion instantly instead of spreading them")
    p.add_argument("--stats-json", metavar="PATH", type=Path,
                   help="write RTT/pacing stats here (rewritten every 10 s and on exit)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def resolve_bind(args) -> str:
    if args.bind:
        ip = str(ipaddress.ip_address(args.bind))
        if ipaddress.ip_address(ip).is_unspecified:
            log.warning("binding to %s exposes the daemon on every interface", ip)
        return ip
    iface = args.iface or default_route_iface()
    if not iface:
        sys.exit("no default-route interface found; pass --iface NAME or --bind IP")
    try:
        return iface_ipv4(iface)
    except OSError as e:
        sys.exit(f"interface {iface!r} has no IPv4 address ({e}); pass --iface or --bind")


def print_qr(url: str) -> None:
    try:
        import qrcode
    except ImportError:
        print("(python3-qrcode not installed: no QR code; open the URL above by hand)")
        return
    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


async def run(args) -> None:
    from .server import Bridge  # needs python3-websockets

    touchpad = None
    if args.mode == "touchpad":
        from .touchpad import Touchpad
        touchpad = Touchpad(dry_run=args.dry_run)  # device is created when the page reports its size
    if args.dry_run:
        from .inject import DryRunInjector
        injector = DryRunInjector()
    else:
        try:
            from .inject import UInputInjector
            injector = UInputInjector(mouse=args.mode == "mouse")
        except ImportError:
            sys.exit("python3-evdev is not installed (use --dry-run to test without it)")
        except OSError as e:
            sys.exit(f"cannot open /dev/uinput: {e}\nSee README.md, 'uinput access without root'.")

    host = resolve_bind(args)
    cert, key, fingerprint = ensure_cert(host)
    token = secrets.token_urlsafe(16)  # 128 bits, fresh every run
    cfg = GestureConfig(sens=args.sens, accel=args.accel, scroll_factor=args.scroll,
                        natural_scroll=not args.no_natural)
    from .stats import RunStats, fmt, summarize
    stats = RunStats(args.stats_json, {
        "bind": f"{host}:{args.port}", "dry_run": args.dry_run, "mode": args.mode,
        "pacing": not args.no_pacing,
        "gesture_config": asdict(cfg), "argv": sys.argv[1:],
    })
    bridge = Bridge(token, host, args.port, injector, cfg, stats=stats,
                    pacing=not args.no_pacing, touchpad=touchpad)
    url = f"{bridge.origin}/?t={token}"

    try:
        async with bridge.serve(server_ssl_context(cert, key)):
            print(f"\ninput-bridge listening on {bridge.origin}  [{args.mode} mode]"
                  f"{'  [DRY RUN: nothing is injected]' if args.dry_run else ''}")
            print(f"open on the phone: {url}")
            print(f"token: {token}")
            print(f"TLS cert SHA-256: {fingerprint}\n  ({cert})")
            if not args.no_qr:
                print_qr(url)
            sys.stdout.flush()
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, stop.set)
            await stop.wait()
    finally:
        injector.close()
        if touchpad is not None:
            touchpad.close()
        log.info("ws rtt over the whole run: %s", fmt(summarize(stats.rtts)))
        if args.stats_json:
            stats.write()
            log.info("stats written to %s", args.stats_json)


def main(argv=None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # websockets logs every process_request reply as "connection rejected (200 OK)"
    logging.getLogger("websockets.server").setLevel(logging.DEBUG if args.verbose else logging.WARNING)
    try:
        import websockets  # noqa: F401
    except ImportError:
        sys.exit("python3-websockets is not installed: sudo dnf install python3-websockets")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
