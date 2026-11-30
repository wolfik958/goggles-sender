# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTPS + WebSocket server (python-websockets) feeding gestures/keys to an injector."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from .gestures import GestureConfig, GestureRecognizer
from .inject import Injector
from .pacing import MovePacer
from .stats import RunStats, fmt, summarize

log = logging.getLogger("inputbridge.server")

STATIC = Path(__file__).parent / "static" / "index.html"
MAX_MESSAGE = 4096       # largest legitimate message is a 10-touch event, ~300 B
MAX_TOUCHES = 10
RTT_WINDOW_S = 10.0      # page pings at 20 Hz -> n ~ 200 per window


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _touches(raw) -> list[tuple[int, float, float]] | None:
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_TOUCHES:
        return None
    out = []
    for t in raw:
        if not isinstance(t, list) or len(t) != 3 or not all(_num(v) for v in t):
            return None
        out.append((int(t[0]), float(t[1]), float(t[2])))
    return out


def _frame(raw) -> list[tuple[int, float, float]] | None:
    """Touchpad-mode snapshot: possibly empty list of [id, nx, ny], nx/ny in 0..1."""
    if raw == []:
        return []
    t = _touches(raw)
    if t is None or len({i for i, _, _ in t}) != len(t):
        return None
    if not all(-0.01 <= x <= 1.01 and -0.01 <= y <= 1.01 for _, x, y in t):
        return None
    return t


class Bridge:
    def __init__(self, token: str, host: str, port: int, injector: Injector,
                 gesture_cfg: GestureConfig | None = None, stats: RunStats | None = None,
                 pacing: bool = True, touchpad=None) -> None:
        self.token = token.encode()
        self.touchpad = touchpad  # inputbridge.touchpad.Touchpad -> touchpad mode
        self.mode = "touchpad" if touchpad is not None else "mouse"
        self.host, self.port = host, port
        self.authority = f"{host}:{port}" if ":" not in host else f"[{host}]:{port}"
        self.origin = f"https://{self.authority}"
        self.injector = injector
        self.gesture_cfg = gesture_cfg or GestureConfig()
        self.stats = stats or RunStats(None, {})
        self.pacing = pacing
        self.html = STATIC.read_bytes()
        self.active: ServerConnection | None = None
        self.pacer_done = [0, 0]  # bursts, paced events from finished sessions

    # -- HTTP ------------------------------------------------------------
    def _token_ok(self, request: Request) -> bool:
        given = parse_qs(urlsplit(request.path).query).get("t", [""])[0]
        return hmac.compare_digest(given.encode(), self.token)

    @staticmethod
    def _response(status: HTTPStatus, body: bytes, ctype: str, extra=()) -> Response:
        headers = Headers([
            ("Content-Type", ctype),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"),
            ("Connection", "close"),
            *extra,
        ])
        return Response(status.value, status.phrase, headers, body)

    def process_request(self, connection: ServerConnection, request: Request):
        path = urlsplit(request.path).path
        peer = connection.remote_address[0] if connection.remote_address else "?"
        if request.headers.get("Host") != self.authority:
            log.warning("%s: rejected, Host %r", peer, request.headers.get("Host"))
            return self._response(HTTPStatus.MISDIRECTED_REQUEST, b"wrong host\n", "text/plain")
        if path not in ("/", "/ws", "/check"):
            return self._response(HTTPStatus.NOT_FOUND, b"not found\n", "text/plain")
        if not self._token_ok(request):
            log.warning("%s: rejected %s, bad or missing token", peer, path)
            return self._response(HTTPStatus.FORBIDDEN, b"forbidden\n", "text/plain")
        if path == "/check":
            # lets the page tell "token expired" (403 above) from "daemon down"
            return self._response(HTTPStatus.NO_CONTENT, b"", "text/plain")
        if path == "/ws" and request.headers.get("Origin") != self.origin:
            # blocks cross-site WebSocket hijacking even if the token leaked
            log.warning("%s: rejected, Origin %r", peer, request.headers.get("Origin"))
            return self._response(HTTPStatus.FORBIDDEN, b"bad origin\n", "text/plain")
        if path == "/":
            log.info("%s: page served", peer)
            csp = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                   f"connect-src wss://{self.authority} https://{self.authority}; img-src data:; base-uri 'none'; "
                   "form-action 'none'; frame-ancestors 'none'")
            return self._response(HTTPStatus.OK, self.html, "text/html; charset=utf-8",
                                  [("Content-Security-Policy", csp)])
        return None  # /ws with a valid token: continue the WebSocket handshake

    # -- WebSocket session -------------------------------------------------
    async def handler(self, ws: ServerConnection) -> None:
        peer = ws.remote_address[0]
        if self.active is not None:
            log.info("new client %s replaces the previous one", peer)
            await self.active.close(1000, "replaced")
        self.active = ws
        log.info("client connected: %s (%s mode)", peer, self.mode)
        await ws.send(json.dumps({"t": "hello", "mode": self.mode}))

        loop = asyncio.get_running_loop()
        rec = GestureRecognizer(self.gesture_cfg)
        pacer = MovePacer()
        gesture_timer: asyncio.TimerHandle | None = None
        pace_timer: asyncio.TimerHandle | None = None
        session_rtts: list[float] = []
        window_rtts: list[float] = []
        stats = self.stats
        send_tasks: set[asyncio.Task] = set()

        async def safe_send(msg: str) -> None:
            try:
                await ws.send(msg)
            except ConnectionClosed:
                pass

        def inject_move(dx: int, dy: int) -> None:
            if dx or dy:
                self.injector.action(("move", dx, dy))

        def pace_tick() -> None:
            nonlocal pace_timer
            pace_timer = None
            for d in pacer.tick(loop.time()):
                inject_move(*d)
            arm_pacer()

        def arm_pacer() -> None:
            nonlocal pace_timer
            if pace_timer is None and pacer.next_tick is not None:
                pace_timer = loop.call_at(pacer.next_tick, pace_tick)

        def flush_moves() -> None:
            nonlocal pace_timer
            for d in pacer.flush():
                inject_move(*d)
            if pace_timer is not None:
                pace_timer.cancel()
                pace_timer = None

        def apply(actions: list[tuple], now: float) -> str | None:
            """Inject actions; returns the hap message to send to the page, if any."""
            haptic = None
            for a in actions:
                if a[0] == "haptic":
                    haptic = '{"t":"hap","s":"tick"}' if a[1:] == ("tick",) else '{"t":"hap"}'
                elif a[0] == "move":
                    if self.pacing:
                        for d in pacer.push(a[1], a[2], now):
                            inject_move(*d)
                    else:
                        inject_move(a[1], a[2])
                else:
                    flush_moves()  # keep motion ordered before clicks/scrolls
                    self.injector.action(a)
            arm_pacer()
            return haptic

        def on_gesture_timeout() -> None:
            nonlocal gesture_timer
            gesture_timer = None
            hap = apply(rec.timeout(loop.time()), loop.time())
            arm_gesture()
            if hap:  # timer callback is sync: send without blocking it
                send_tasks.add(t := asyncio.create_task(safe_send(hap)))
                t.add_done_callback(send_tasks.discard)

        def arm_gesture() -> None:
            nonlocal gesture_timer
            if gesture_timer is not None:
                gesture_timer.cancel()
                gesture_timer = None
            if rec.deadline is not None:
                gesture_timer = loop.call_at(rec.deadline, on_gesture_timeout)

        async def rtt_logger() -> None:
            while True:
                await asyncio.sleep(RTT_WINDOW_S)
                s = stats.add_window(window_rtts)
                window_rtts.clear()
                log.info("ws rtt (last %.0fs) %s | paced bursts=%d events=%d",
                         RTT_WINDOW_S, fmt(s), pacer.bursts, pacer.paced_events)
                sync_pacer_stats()
                stats.write()

        def sync_pacer_stats() -> None:
            c = stats.counters
            c["paced_bursts"] = self.pacer_done[0] + pacer.bursts
            c["paced_events"] = self.pacer_done[1] + pacer.paced_events
            c["paced_max_pending_counts"] = max(c.get("paced_max_pending_counts", 0),
                                                pacer.max_pending)

        log_task = asyncio.create_task(rtt_logger())
        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(m, dict):
                    continue
                kind = m.get("t")
                now = loop.time()
                ms = float(m["ms"]) if _num(m.get("ms")) else now * 1000

                if self.touchpad is not None and kind in ("g", "f"):
                    if kind == "g":
                        w, h = m.get("w"), m.get("h")
                        if _num(w) and _num(h):
                            self.touchpad.configure(float(w), float(h))
                    else:
                        frame = _frame(m.get("p"))
                        if frame is not None:
                            stats.count("msg_f")
                            self.touchpad.frame(frame)
                elif self.touchpad is not None and kind in ("d", "m", "u"):
                    continue  # mouse-mode messages from a stale page
                elif kind in ("d", "m", "u"):
                    touches = _touches(m.get("p"))
                    if touches is None:
                        continue
                    stats.count("msg_" + kind)
                    fn = {"d": rec.down, "m": rec.move, "u": rec.up}[kind]
                    if kind != "m":
                        flush_moves()  # a finger landing/lifting ends any pending motion
                    hap = apply(fn(touches, ms, now), now)
                    if hap:
                        await ws.send(hap)
                    arm_gesture()
                elif kind in ("c", "rel"):
                    flush_moves()
                    apply(rec.cancel(), now)
                    arm_gesture()
                    if kind == "rel":
                        self.injector.release_all()
                        if self.touchpad is not None:
                            self.touchpad.release_all()
                elif kind == "k":
                    code, down, mods = m.get("c"), m.get("d"), m.get("m", 0)
                    if isinstance(code, str) and len(code) < 40 and isinstance(mods, int):
                        stats.count("msg_k")
                        self.injector.key(code, bool(down), mods)
                elif kind == "ping" and isinstance(m.get("i"), int):
                    await ws.send(json.dumps({"t": "pong", "i": m["i"]}))
                    r = m.get("r")  # the page's RTT for its previous ping
                    if _num(r) and 0 <= r < 60_000:
                        session_rtts.append(r)
                        window_rtts.append(r)
                        stats.add_rtt(r)
        except ConnectionClosed:
            pass
        finally:
            log_task.cancel()
            for t in (gesture_timer, pace_timer):
                if t is not None:
                    t.cancel()
            flush_moves()
            apply(rec.cancel(), loop.time())
            self.injector.release_all()
            if self.touchpad is not None:
                self.touchpad.release_all()  # lift all slots, BTN_TOUCH/TOOL/LEFT up
            sync_pacer_stats()
            self.pacer_done[0] += pacer.bursts
            self.pacer_done[1] += pacer.paced_events
            if window_rtts:
                log.info("ws rtt (partial window) %s", fmt(stats.add_window(window_rtts)))
            stats.count("sessions")
            stats.write()
            if self.active is ws:
                self.active = None
            log.info("client disconnected: %s; ws rtt this session %s", peer,
                     fmt(summarize(session_rtts)))

    def serve(self, ssl_ctx):
        return serve(
            self.handler, self.host, self.port, ssl=ssl_ctx,
            process_request=self.process_request,  # does Host, token and Origin checks
            compression=None,          # no deflate: lower latency, tiny messages anyway
            max_size=MAX_MESSAGE,
            ping_interval=20, ping_timeout=20,
        )
