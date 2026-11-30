# SPDX-License-Identifier: AGPL-3.0-or-later
"""Touch gesture recognition and pointer acceleration (pure logic, no I/O).

The page streams raw touches (id, x, y in CSS px, client timestamp in ms). This
module turns them into actions:

    ("move", dx, dy)            integer relative pointer counts
    ("button", name, 1|0)       name in {"left", "right", "middle"}
    ("scroll", v, h)            float high-res wheel units (120 = one detent),
                                v > 0 scrolls up, h > 0 scrolls right
    ("haptic",)                 ask the page to vibrate (click)
    ("haptic", "tick")          smaller vibration: drag mode engaged

Gestures:
    one finger move             pointer motion with acceleration
    one-finger tap              left click: down + up immediately on lift
                                (two taps = a double click, timed by the OS)
    long press (~300 ms still)  left button goes down + haptic tick ("drag
                                mode"); move to drag, lift to release
    two-finger tap              right click
    three-finger tap            middle click
    two-finger drag             scroll (natural direction by default)

Tap durations use the client's timestamps, so Wi-Fi jitter does not turn a
tap into a hold. The long-press timeout has to fire while no events arrive, so
it runs on the server clock: callers pass `now` (monotonic seconds) and call
`timeout(now)` at `deadline`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

Touch = tuple[int, float, float]  # (identifier, x, y)


@dataclass
class GestureConfig:
    sens: float = 1.5            # pointer counts per CSS px at low speed
    accel: float = 0.8           # extra gain per (px/ms) above accel_threshold
    accel_threshold: float = 0.25  # px/ms below which motion is 1:1 (x sens)
    max_gain: float = 4.0        # cap on the acceleration multiplier
    tap_ms: float = 200.0        # max one-finger tap duration
    multi_tap_ms: float = 300.0  # max two/three-finger tap duration
    tap_slop: float = 6.0        # CSS px a tap may wander
    move_slop: float = 3.0       # CSS px before pointer motion starts
    long_press_s: float = 0.30   # hold still this long to press + drag
    scroll_slop: float = 6.0     # CSS px of centroid travel before scrolling
    scroll_factor: float = 4.0   # hi-res wheel units per CSS px (30 px = 1 detent)
    natural_scroll: bool = True


class PointerAccel:
    """Velocity-dependent gain with sub-count remainder carry."""

    def __init__(self, cfg: GestureConfig) -> None:
        self.cfg = cfg
        self.reset()

    def reset(self) -> None:
        self.last_t: float | None = None
        self.v = 0.0
        self.rx = 0.0
        self.ry = 0.0

    def gain(self) -> float:
        c = self.cfg
        boost = 1.0 + c.accel * max(0.0, self.v - c.accel_threshold)
        return c.sens * min(c.max_gain, boost)

    def feed(self, dx: float, dy: float, t_ms: float) -> tuple[int, int]:
        dt = 8.0 if self.last_t is None else min(50.0, max(1.0, t_ms - self.last_t))
        self.last_t = t_ms
        v = math.hypot(dx, dy) / dt
        self.v = v if self.v == 0.0 else 0.6 * v + 0.4 * self.v  # light smoothing
        g = self.gain()
        fx = dx * g + self.rx
        fy = dy * g + self.ry
        ix, iy = int(fx), int(fy)  # truncate toward zero, carry the rest
        self.rx, self.ry = fx - ix, fy - iy
        return ix, iy


IDLE, ONE, MULTI, DRAG = "idle", "one", "multi", "drag"


class GestureRecognizer:
    def __init__(self, cfg: GestureConfig | None = None) -> None:
        self.cfg = cfg or GestureConfig()
        self.accel = PointerAccel(self.cfg)
        self.touches: dict[int, tuple[float, float]] = {}
        self.state = IDLE
        self.deadline: float | None = None
        self._reset_gesture()

    # -- helpers ---------------------------------------------------------
    def _reset_gesture(self) -> None:
        self.pointer_id: int | None = None
        self.start_t = 0.0
        self.start_pos = (0.0, 0.0)
        self.last_pos = (0.0, 0.0)
        self.moved = False
        self.pending = [0.0, 0.0]
        self.max_fingers = 0
        self.scrolling = False
        self.scroll_axis: str | None = None   # "v", "h" or None (free)
        self.scroll_acc = [0.0, 0.0]
        self.centroid: tuple[float, float] | None = None
        self.multi_disqualified = False

    def _centroid(self) -> tuple[float, float] | None:
        if not self.touches:
            return None
        xs = [p[0] for p in self.touches.values()]
        ys = [p[1] for p in self.touches.values()]
        return sum(xs) / len(xs), sum(ys) / len(ys)

    def _begin_one(self, tid: int, x: float, y: float, t: float) -> None:
        self.pointer_id = tid
        self.start_t = t
        self.start_pos = self.last_pos = (x, y)
        self.moved = False
        self.pending = [0.0, 0.0]
        self.accel.reset()

    def _begin_multi(self, t: float, disqualified: bool) -> None:
        self.state = MULTI
        if not self.max_fingers or self.pointer_id is None:
            self.start_t = t
        self.max_fingers = max(self.max_fingers, len(self.touches))
        self.multi_disqualified = disqualified
        self.scrolling = False
        self.scroll_axis = None
        self.scroll_acc = [0.0, 0.0]
        self.centroid = self._centroid()

    # -- events ----------------------------------------------------------
    def down(self, changed: list[Touch], t: float, now: float) -> list[tuple]:
        out: list[tuple] = []
        for tid, x, y in changed:
            self.touches[tid] = (x, y)
        n = len(self.touches)

        if self.state == IDLE:
            self._reset_gesture()
            if n == 1:
                tid, x, y = changed[0]
                self.state = ONE
                self.max_fingers = 1
                self._begin_one(tid, x, y, t)
                self.deadline = now + self.cfg.long_press_s  # long press -> drag
            else:
                self.start_t = t
                self._begin_multi(t, disqualified=False)
        elif self.state == ONE:
            self.deadline = None  # a second finger is never a long press
            self._begin_multi(t, disqualified=self.moved or (t - self.start_t) > self.cfg.multi_tap_ms)
        elif self.state == MULTI:
            self.max_fingers = max(self.max_fingers, n)
            self.centroid = self._centroid()
        # DRAG: extra fingers are ignored; the pointer finger keeps dragging.
        return out

    def move(self, changed: list[Touch], t: float, now: float) -> list[tuple]:
        out: list[tuple] = []
        for tid, x, y in changed:
            if tid in self.touches:
                self.touches[tid] = (x, y)

        if self.state in (ONE, DRAG) and self.pointer_id in self.touches:
            x, y = self.touches[self.pointer_id]
            dx, dy = x - self.last_pos[0], y - self.last_pos[1]
            self.last_pos = (x, y)
            if not self.moved:
                self.pending[0] += dx
                self.pending[1] += dy
                if math.hypot(x - self.start_pos[0], y - self.start_pos[1]) <= self.cfg.move_slop:
                    return out
                self.moved = True
                if self.state == ONE:
                    self.deadline = None  # moving: no long press
                dx, dy = self.pending
            ix, iy = self.accel.feed(dx, dy, t)
            if ix or iy:
                out.append(("move", ix, iy))

        elif self.state == MULTI and len(self.touches) >= 2:
            c = self._centroid()
            prev = self.centroid or c
            self.centroid = c
            dx, dy = c[0] - prev[0], c[1] - prev[1]
            if not self.scrolling:
                self.scroll_acc[0] += dx
                self.scroll_acc[1] += dy
                ax, ay = self.scroll_acc
                if math.hypot(ax, ay) <= self.cfg.scroll_slop:
                    return out
                self.scrolling = True
                if abs(ay) > 2 * abs(ax):
                    self.scroll_axis = "v"
                elif abs(ax) > 2 * abs(ay):
                    self.scroll_axis = "h"
                dx, dy = ax, ay
            if self.scroll_axis == "v":
                dx = 0.0
            elif self.scroll_axis == "h":
                dy = 0.0
            sign = 1.0 if self.cfg.natural_scroll else -1.0
            f = self.cfg.scroll_factor
            # natural: finger down -> content follows -> wheel up (+v);
            #          finger right -> content follows -> wheel left (-h)
            v, h = sign * dy * f, -sign * dx * f
            if v or h:
                out.append(("scroll", v, h))
        return out

    def up(self, changed: list[Touch], t: float, now: float) -> list[tuple]:
        out: list[tuple] = []
        for tid, x, y in changed:
            self.touches.pop(tid, None)
        remaining = len(self.touches)
        cfg = self.cfg

        if self.state == ONE:
            if remaining == 0:
                self.deadline = None
                dist = math.hypot(self.last_pos[0] - self.start_pos[0],
                                  self.last_pos[1] - self.start_pos[1])
                if (not self.moved or dist <= cfg.tap_slop) and t - self.start_t <= cfg.tap_ms:
                    out += [("button", "left", 1), ("button", "left", 0), ("haptic",)]
                self.state = IDLE
        elif self.state == DRAG:
            if self.pointer_id not in self.touches:
                out.append(("button", "left", 0))
                self.state = IDLE
                self.touches.clear()
        elif self.state == MULTI:
            if remaining == 0:
                if (not self.scrolling and not self.multi_disqualified
                        and t - self.start_t <= cfg.multi_tap_ms):
                    btn = {2: "right", 3: "middle"}.get(self.max_fingers)
                    if btn:
                        out += [("button", btn, 1), ("button", btn, 0), ("haptic",)]
                self.state = IDLE
            else:
                self.centroid = self._centroid()  # avoid a jump when a finger lifts
        return out

    def cancel(self) -> list[tuple]:
        """Touch cancelled / client gone: release anything held."""
        out: list[tuple] = []
        if self.state == DRAG:
            out.append(("button", "left", 0))
        self.touches.clear()
        self.state = IDLE
        self.deadline = None
        self._reset_gesture()
        return out

    def timeout(self, now: float) -> list[tuple]:
        """Long press reached: press left and enter drag mode (with a haptic tick)."""
        if (self.state == ONE and not self.moved and self.deadline is not None
                and now >= self.deadline and self.pointer_id in self.touches):
            self.deadline = None
            self.state = DRAG
            # re-arm the dead zone at the current spot so the press does not
            # jitter into a tiny drag before the finger deliberately moves
            self.start_pos = self.last_pos
            self.pending = [0.0, 0.0]
            self.accel.reset()
            return [("button", "left", 1), ("haptic", "tick")]
        return []
