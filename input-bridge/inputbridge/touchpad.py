# SPDX-License-Identifier: AGPL-3.0-or-later
"""Touchpad mode: the phone's raw touches become a virtual multitouch touchpad.

No gesture recognition here: libinput does tap-to-click, two-finger scroll,
pinch and swipe gestures exactly as for a laptop's own touchpad.

`MTEncoder` is pure logic. It turns successive snapshots of the touches
currently down into Linux multitouch protocol B frames, as lists of
(type, code, value) using evdev *names*:

    ABS_MT_SLOT s; ABS_MT_TRACKING_ID id|-1; ABS_MT_POSITION_X/Y ...
    BTN_TOUCH, BTN_TOOL_FINGER..QUINTTAP, ABS_X/ABS_Y (single-touch emulation)
    SYN_REPORT

Slots are assigned lowest-free-first. A slot released in a frame is not reused
in that same frame, so a slot never goes from one tracking ID straight to
another. Tracking IDs increase and wrap at 0xFFFF. Touches beyond 5 wait without
a slot. When a slot frees up while one is waiting, `update()` emits two frames
back to back: the lift, then the waiting touch taking the freed slot.
BTN_TOUCH and BTN_TOOL_* always follow the active-slot count of the same frame.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger("inputbridge.touchpad")

NUM_SLOTS = 5
TOOLS = ("BTN_TOOL_FINGER", "BTN_TOOL_DOUBLETAP", "BTN_TOOL_TRIPLETAP",
         "BTN_TOOL_QUADTAP", "BTN_TOOL_QUINTTAP")
CSS_PX_MM = 25.4 / 160   # Android CSS px == dp == 1/160 inch
RESOLUTION = 40          # units per mm (ABS resolution)

Event = tuple[str, str, int]


@dataclass(frozen=True)
class Geometry:
    """Physical touchpad size derived from the page's touch area in CSS px."""
    x_max: int
    y_max: int
    resolution: int = RESOLUTION

    @classmethod
    def from_css(cls, w_css: float, h_css: float) -> "Geometry":
        w_css = min(max(w_css, 100.0), 4000.0)
        h_css = min(max(h_css, 100.0), 4000.0)
        return cls(round(w_css * CSS_PX_MM * RESOLUTION),
                   round(h_css * CSS_PX_MM * RESOLUTION))

    @property
    def size_mm(self) -> tuple[float, float]:
        return self.x_max / self.resolution, self.y_max / self.resolution

    @property
    def landscape(self) -> bool:
        return self.x_max > self.y_max

    def same_orientation(self, other: "Geometry | None") -> bool:
        return other is not None and self.landscape == other.landscape


@dataclass
class _Slot:
    touch_id: int
    tracking_id: int
    x: int
    y: int


class MTEncoder:
    def __init__(self, geom: Geometry) -> None:
        self.geom = geom
        self.slots: list[_Slot | None] = [None] * NUM_SLOTS
        self.cur_slot = 0           # kernel's notion of the selected slot
        self.next_tracking = 0
        self.fingers = 0            # count behind the current BTN_TOOL_*
        self.single = (-1, -1)      # last ABS_X/ABS_Y
        self.overflow = 0           # touch-frames with a finger left without a slot (stats)

    def _scale(self, nx: float, ny: float) -> tuple[int, int]:
        x = round(min(max(nx, 0.0), 1.0) * self.geom.x_max)
        y = round(min(max(ny, 0.0), 1.0) * self.geom.y_max)
        return x, y

    def _select(self, out: list[Event], slot: int) -> None:
        if slot != self.cur_slot:
            out.append(("EV_ABS", "ABS_MT_SLOT", slot))
            self.cur_slot = slot

    def update(self, touches: list[tuple[int, float, float]]) -> list[Event]:
        """Snapshot of every touch currently down -> MT frame(s) ([] if unchanged).

        Normally one frame. If a slot was freed while a touch is waiting for
        one, a second frame follows that gives it the slot.
        """
        out, waiting, freed = self._frame(touches, exclude=None)
        if waiting and freed:
            second, waiting, _ = self._frame(touches, exclude=set())
            out += second
        if waiting:
            self.overflow += 1
        return out

    def _frame(self, touches, exclude):
        """One SYN frame. `exclude` = slots that may not be (re)used: None means
        'whatever this frame frees'. Returns (events, touches left unslotted,
        slots freed)."""
        out: list[Event] = []
        ids = {t[0] for t in touches}

        freed: set[int] = set()
        for i, s in enumerate(self.slots):
            if s is not None and s.touch_id not in ids:
                self._select(out, i)
                out.append(("EV_ABS", "ABS_MT_TRACKING_ID", -1))
                self.slots[i] = None
                freed.add(i)

        blocked = freed if exclude is None else exclude
        waiting = 0
        by_id = {s.touch_id: i for i, s in enumerate(self.slots) if s is not None}
        for tid, nx, ny in touches:
            x, y = self._scale(nx, ny)
            i = by_id.get(tid)
            if i is not None:
                s = self.slots[i]
                if (x, y) == (s.x, s.y):
                    continue
                self._select(out, i)
                if x != s.x:
                    out.append(("EV_ABS", "ABS_MT_POSITION_X", x))
                if y != s.y:
                    out.append(("EV_ABS", "ABS_MT_POSITION_Y", y))
                s.x, s.y = x, y
                continue
            free = [j for j, s in enumerate(self.slots) if s is None and j not in blocked]
            if not free:
                waiting += 1
                continue
            i = free[0]
            tracking = self.next_tracking
            self.next_tracking = (self.next_tracking + 1) & 0xFFFF
            self.slots[i] = _Slot(tid, tracking, x, y)
            by_id[tid] = i
            self._select(out, i)
            out += [("EV_ABS", "ABS_MT_TRACKING_ID", tracking),
                    ("EV_ABS", "ABS_MT_POSITION_X", x),
                    ("EV_ABS", "ABS_MT_POSITION_Y", y)]

        fingers = sum(1 for s in self.slots if s is not None)  # this frame's slots
        if fingers != self.fingers:
            if (fingers > 0) != (self.fingers > 0):
                out.append(("EV_KEY", "BTN_TOUCH", 1 if fingers else 0))
            if self.fingers:
                out.append(("EV_KEY", TOOLS[self.fingers - 1], 0))
            if fingers:
                out.append(("EV_KEY", TOOLS[fingers - 1], 1))
            self.fingers = fingers

        # single-touch emulation follows the oldest contact, as the kernel does
        active = [s for s in self.slots if s is not None]
        if active:
            oldest = min(active, key=lambda s: (s.tracking_id - self.next_tracking) & 0xFFFF)
            if (oldest.x, oldest.y) != self.single:
                if oldest.x != self.single[0]:
                    out.append(("EV_ABS", "ABS_X", oldest.x))
                if oldest.y != self.single[1]:
                    out.append(("EV_ABS", "ABS_Y", oldest.y))
                self.single = (oldest.x, oldest.y)

        if out:
            out.append(("EV_SYN", "SYN_REPORT", 0))
        return out, waiting, freed

    def release_all(self) -> list[Event]:
        """Lift every slot and clear BTN_TOUCH / BTN_TOOL_* / BTN_LEFT."""
        out = self.update([])
        if out:
            out.pop()  # SYN_REPORT, re-added below
        out.append(("EV_KEY", "BTN_LEFT", 0))
        out.append(("EV_SYN", "SYN_REPORT", 0))
        return out


def format_frame(frame: list[Event]) -> str:
    """Compact one-line form for --dry-run logs."""
    parts = []
    for _t, code, value in frame:
        if code == "SYN_REPORT":
            continue
        short = code.replace("ABS_MT_POSITION_", "").replace("ABS_MT_", "").replace("BTN_TOOL_", "TOOL_")
        parts.append(f"{short}={value}")
    return " ".join(parts)


class Touchpad:
    """Owns the encoder and a backend; (re)creates the device when the page's
    touch area changes size or orientation."""

    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run
        self.geom: Geometry | None = None
        self.enc: MTEncoder | None = None
        self.ui = None
        self.frames = 0

    def configure(self, w_css: float, h_css: float) -> None:
        """Create the device for this touch area, or recreate it on rotation.

        Within one orientation the device is kept: fingers arrive normalized
        to the page's current touch area, so a resized area (full screen,
        toolbars) simply maps onto the existing ABS range."""
        g = Geometry.from_css(w_css, h_css)
        if g.same_orientation(self.geom):
            if g != self.geom:
                log.info("touch area now %.0f x %.0f css px: keeping the %s device, "
                         "coordinates rescaled to its range", w_css, h_css,
                         "landscape" if g.landscape else "portrait")
            return
        self.close()  # lifts every slot before the old device goes away
        self.geom, self.enc = g, MTEncoder(g)
        w, h = g.size_mm
        if self.dry_run:
            log.info("touchpad (dry run): %d x %d units, %.0f x %.0f mm, %d units/mm",
                     g.x_max, g.y_max, w, h, g.resolution)
        else:
            self.ui = _create_uinput(g)
            log.info("touchpad device created: %.0f x %.0f mm (%d x %d, %d units/mm)",
                     w, h, g.x_max, g.y_max, g.resolution)

    def frame(self, touches: list[tuple[int, float, float]]) -> None:
        if self.enc is None:
            return  # no geometry yet
        self._emit(self.enc.update(touches))

    def release_all(self) -> None:
        if self.enc is not None:
            self._emit(self.enc.release_all())

    def _emit(self, frame: list[Event]) -> None:
        if not frame:
            return
        self.frames += 1
        if self.ui is None:
            start = 0  # one log line per SYN_REPORT frame
            for i, ev in enumerate(frame):
                if ev[1] == "SYN_REPORT":
                    log.info("MT %s", format_frame(frame[start:i + 1]))
                    start = i + 1
            return
        from evdev import ecodes as e
        for etype, code, value in frame:
            self.ui.write(e.ecodes[etype], e.ecodes[code], value)

    def close(self) -> None:
        """Release everything (logged in dry run, written to the device otherwise)."""
        try:
            self.release_all()
        finally:
            if self.ui is not None:
                self.ui.close()
                self.ui = None
            self.enc = None
            self.geom = None


def _create_uinput(g: Geometry):
    from evdev import AbsInfo, UInput, ecodes as e

    def axis(mx):
        return AbsInfo(value=0, min=0, max=mx, fuzz=0, flat=0, resolution=g.resolution)

    caps = {
        e.EV_KEY: [e.BTN_LEFT, e.BTN_TOUCH] + [e.ecodes[t] for t in TOOLS],
        e.EV_ABS: [
            (e.ABS_X, axis(g.x_max)),
            (e.ABS_Y, axis(g.y_max)),
            (e.ABS_MT_SLOT, AbsInfo(0, 0, NUM_SLOTS - 1, 0, 0, 0)),
            (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 0xFFFF, 0, 0, 0)),
            (e.ABS_MT_POSITION_X, axis(g.x_max)),
            (e.ABS_MT_POSITION_Y, axis(g.y_max)),
        ],
    }
    return UInput(caps, name="input-bridge touchpad",
                  bustype=getattr(e, "BUS_VIRTUAL", 0x06), vendor=0x1209, product=0x0003,
                  input_props=[e.INPUT_PROP_POINTER, e.INPUT_PROP_BUTTONPAD])
