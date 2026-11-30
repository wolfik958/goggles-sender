# SPDX-License-Identifier: AGPL-3.0-or-later
"""Loopback integration test: real TLS + WebSocket server, recording injector."""

import asyncio
import contextlib
import http.client
import json
import shutil
import ssl
import statistics
import tempfile
import time
import unittest
from pathlib import Path

try:
    import websockets
    from websockets.asyncio.client import connect
except ImportError:
    websockets = None

from inputbridge.inject import Injector
from inputbridge.netutil import ensure_cert, server_ssl_context

TOKEN = "test-token-0123456789"
HOST = "127.0.0.1"


class Recorder(Injector):
    def __init__(self):
        super().__init__()
        self.events = []

    def _move(self, dx, dy): self.events.append(("move", dx, dy))
    def _button(self, n, v): self.events.append(("button", n, v))
    def _wheel(self, *a): self.events.append(("wheel", *a))
    def _keys(self, evs): self.events.extend(("key", n, v) for n, v in evs)


@unittest.skipIf(websockets is None, "python3-websockets not installed")
@unittest.skipIf(shutil.which("openssl") is None, "openssl CLI missing")
class _Base(unittest.IsolatedAsyncioTestCase):
    TOUCHPAD = False

    async def asyncSetUp(self):
        from inputbridge.server import Bridge
        from inputbridge.touchpad import Touchpad
        self.tmp = tempfile.TemporaryDirectory()
        cert, key, _ = ensure_cert(HOST, Path(self.tmp.name))
        self.client_ctx = ssl.create_default_context(cafile=str(cert))
        self.inj = Recorder()
        self.tp = Touchpad(dry_run=True) if self.TOUCHPAD else None
        # bind port 0, then read the real port back for Host/Origin checks
        self.bridge = Bridge(TOKEN, HOST, 0, self.inj, touchpad=self.tp)
        self.server = await self.bridge.serve(server_ssl_context(cert, key)).__aenter__()
        port = self.server.sockets[0].getsockname()[1]
        self.bridge.port = port
        self.bridge.authority = f"{HOST}:{port}"
        self.bridge.origin = f"https://{HOST}:{port}"
        self.port = port

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        self.tmp.cleanup()

    def _get(self, path, headers=None):
        def go():
            c = http.client.HTTPSConnection(HOST, self.port, context=self.client_ctx, timeout=5)
            c.request("GET", path, headers=headers or {})
            r = c.getresponse()
            return r.status, r.read(), dict(r.getheaders())
        return asyncio.to_thread(go)

    async def wait_until(self, predicate, timeout=1.0, what="condition"):
        """Poll predicate() every 5 ms until true; fail the test after `timeout` s."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail(f"timed out after {timeout:.1f}s waiting for {what}")
            await asyncio.sleep(0.005)

    async def wait_disconnected(self):
        """The server's per-session cleanup (release-all etc.) has finished."""
        await self.wait_until(lambda: self.bridge.active is None, what="server-side disconnect")

    @contextlib.asynccontextmanager
    async def _ws(self, token=TOKEN, origin=None):
        async with connect(f"wss://{HOST}:{self.port}/ws?t={token}", ssl=self.client_ctx,
                           origin=origin or self.bridge.origin, compression=None) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 2))
            self.assertEqual(hello, {"t": "hello", "mode": "touchpad" if self.TOUCHPAD else "mouse"})
            yield ws


class ServerTest(_Base):
    async def test_page_requires_token(self):
        status, _, _ = await self._get("/")
        self.assertEqual(status, 403)
        status, _, _ = await self._get("/?t=wrong")
        self.assertEqual(status, 403)
        status, body, headers = await self._get(f"/?t={TOKEN}")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>input-bridge</title>", body)
        self.assertIn("Content-Security-Policy", headers)
        status, _, _ = await self._get(f"/other?t={TOKEN}")
        self.assertEqual(status, 404)
        status, _, _ = await self._get(f"/?t={TOKEN}", {"Host": "rebind.example"})
        self.assertEqual(status, 421)

    async def test_check_endpoint_distinguishes_expired_token(self):
        self.assertEqual((await self._get(f"/check?t={TOKEN}"))[0], 204)
        self.assertEqual((await self._get("/check?t=old-token"))[0], 403)
        self.assertEqual((await self._get("/check"))[0], 403)

    async def test_ws_rejects_bad_token_and_origin(self):
        with self.assertRaises(websockets.exceptions.InvalidStatus) as cm:
            async with self._ws(token="nope"):
                pass
        self.assertEqual(cm.exception.response.status_code, 403)
        with self.assertRaises(websockets.exceptions.InvalidStatus) as cm:
            async with self._ws(origin="https://evil.example"):
                pass
        self.assertEqual(cm.exception.response.status_code, 403)

    async def test_tap_key_and_ping(self):
        async with self._ws() as ws:
            await ws.send(json.dumps({"t": "d", "ms": 1000, "p": [[0, 50, 50]]}))
            await ws.send(json.dumps({"t": "u", "ms": 1060, "p": [[0, 50, 50]]}))
            self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 2)), {"t": "hap"})
            await ws.send(json.dumps({"t": "k", "c": "KeyC", "d": 1, "m": 2}))
            await ws.send(json.dumps({"t": "ping", "i": 7}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 2))
                if m["t"] == "pong":
                    break
            self.assertEqual(m["i"], 7)
            self.assertIn(("button", "left", 1), self.inj.events)
            self.assertIn(("button", "left", 0), self.inj.events)
            self.assertIn(("key", "KEY_LEFTCTRL", 1), self.inj.events)
            self.assertIn(("key", "KEY_C", 1), self.inj.events)
        # disconnect releases the held keys
        await self.wait_until(lambda: {("key", "KEY_C", 0), ("key", "KEY_LEFTCTRL", 0)}
                              <= set(self.inj.events), what="keys released on disconnect")

    async def test_garbage_is_ignored(self):
        async with self._ws() as ws:
            for junk in ["not json", "[]", '{"t":"d","p":"x"}', '{"t":"d","p":[[1,2]]}',
                         '{"t":"k","c":5}', '{"t":"spong","i":[1]}', '{"t":"ping","i":{}}']:
                await ws.send(junk)
            await ws.send(json.dumps({"t": "ping", "i": 1}))
            m = json.loads(await asyncio.wait_for(ws.recv(), 2))
            self.assertEqual(m, {"t": "pong", "i": 1})
        await self.wait_disconnected()
        self.assertEqual(self.inj.events, [])

    async def test_page_rtt_reports_are_recorded(self):
        async with self._ws() as ws:
            for i, r in enumerate([None, 12.5, 9.0, 300.0, -1, "x"]):
                msg = {"t": "ping", "i": i}
                if r is not None:
                    msg["r"] = r
                await ws.send(json.dumps(msg))
                self.assertEqual(json.loads(await asyncio.wait_for(ws.recv(), 2))["t"], "pong")
        await self.wait_until(lambda: len(self.bridge.stats.rtts) >= 3, what="3 RTT samples")
        await self.wait_disconnected()
        self.assertEqual(self.bridge.stats.rtts, [12.5, 9.0, 300.0])

    async def test_moves_then_click_stay_ordered(self):
        async with self._ws() as ws:
            send = lambda m: ws.send(json.dumps(m))
            await send({"t": "d", "ms": 0, "p": [[0, 100, 100]]})
            for i in range(1, 8):                   # sent back-to-back = a burst
                await send({"t": "m", "ms": i * 8, "p": [[0, 100 + 10 * i, 100]]})
            await send({"t": "u", "ms": 64, "p": [[0, 170, 100]]})
            await send({"t": "d", "ms": 400, "p": [[1, 170, 100]], })
            await send({"t": "u", "ms": 450, "p": [[1, 170, 100]]})
            await asyncio.wait_for(ws.recv(), 2)    # haptic for the tap
        await self.wait_until(lambda: ("button", "left", 0) in self.inj.events, what="tap release")
        await self.wait_disconnected()
        kinds = [e[0] for e in self.inj.events]
        self.assertIn("button", kinds)
        self.assertNotIn("move", kinds[kinds.index("button"):])  # no move after the click
        self.assertGreater(sum(e[1] for e in self.inj.events if e[0] == "move"), 0)

    async def test_long_press_tick_sent_from_timer(self):
        async with self._ws() as ws:
            await ws.send(json.dumps({"t": "d", "ms": 0, "p": [[0, 50, 50]]}))
            m = json.loads(await asyncio.wait_for(ws.recv(), 2))   # ~300 ms later
            self.assertEqual(m, {"t": "hap", "s": "tick"})
            self.assertEqual(self.inj.events, [("button", "left", 1)])
            await ws.send(json.dumps({"t": "m", "ms": 400, "p": [[0, 50, 90]]}))
            await ws.send(json.dumps({"t": "u", "ms": 420, "p": [[0, 50, 90]]}))
        await self.wait_until(lambda: self.inj.events[-1:] == [("button", "left", 0)],
                              what="drag release")
        await self.wait_disconnected()
        self.assertEqual(self.inj.events[-1], ("button", "left", 0))
        self.assertTrue(any(e[0] == "move" for e in self.inj.events))

    async def test_loopback_rtt(self):
        rtts = []
        async with self._ws() as ws:
            for i in range(200):
                t0 = time.perf_counter()
                await ws.send(json.dumps({"t": "ping", "i": i}))
                while json.loads(await ws.recv()).get("t") != "pong":
                    pass
                rtts.append((time.perf_counter() - t0) * 1000)
        print(f"\nloopback wss rtt: p50={statistics.median(rtts):.3f} ms max={max(rtts):.3f} ms")


class TouchpadServerTest(_Base):
    TOUCHPAD = True

    async def test_frames_reach_touchpad_and_disconnect_lifts_all(self):
        with self.assertLogs("inputbridge.touchpad", "INFO") as cm:
            async with self._ws() as ws:
                send = lambda m: ws.send(json.dumps(m))
                await send({"t": "f", "p": [[0, .5, .5]]})          # before geometry: ignored
                await send({"t": "g", "w": 412, "h": 915})
                await send({"t": "f", "p": [[0, .5, .5]]})
                await send({"t": "f", "p": [[0, .5, .5], [1, .6, .7]]})
                await send({"t": "d", "p": [[0, 1, 1]]})            # mouse-mode msg: ignored
                await send({"t": "ping", "i": 1})
                await asyncio.wait_for(ws.recv(), 2)                 # pong: all processed
            await self.wait_until(lambda: self.tp.frames >= 3, what="release frame")
            await self.wait_disconnected()
        mt = [line for line in cm.output if " MT " in line or ":MT " in line]
        self.assertEqual(len(mt), 3)                                # 2 frames + release
        self.assertIn("TOOL_DOUBLETAP=1", mt[1])
        self.assertIn("TRACKING_ID=-1", mt[2])
        self.assertIn("BTN_TOUCH=0", mt[2])
        self.assertIn("BTN_LEFT=0", mt[2])
        self.assertEqual(self.inj.events, [])                       # no mouse actions

    async def test_bad_frames_rejected(self):
        async with self._ws() as ws:
            await ws.send(json.dumps({"t": "g", "w": 412, "h": 915}))
            for bad in ([[0, 2.0, .5]], [[0, .5, .5], [0, .6, .6]], "x", [[0, .5]]):
                await ws.send(json.dumps({"t": "f", "p": bad}))
            await ws.send(json.dumps({"t": "ping", "i": 1}))
            await asyncio.wait_for(ws.recv(), 2)
        await self.wait_disconnected()
        self.assertEqual(self.tp.frames, 1)                         # only release_all

    async def test_keys_still_work(self):
        async with self._ws() as ws:
            await ws.send(json.dumps({"t": "k", "c": "KeyA", "d": 1, "m": 0}))
            await ws.send(json.dumps({"t": "ping", "i": 1}))
            await asyncio.wait_for(ws.recv(), 2)
        await self.wait_disconnected()
        self.assertIn(("key", "KEY_A", 1), self.inj.events)
        self.assertIn(("key", "KEY_A", 0), self.inj.events)          # released on disconnect


if __name__ == "__main__":
    unittest.main()
