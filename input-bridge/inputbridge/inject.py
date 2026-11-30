# SPDX-License-Identifier: AGPL-3.0-or-later
"""Input injection: python-evdev uinput devices, or a logging dry-run backend."""

from __future__ import annotations

import logging

from .keymap import CODE_TO_KEY, KeyboardState, all_keys

log = logging.getLogger("inputbridge.inject")

HI_RES_PER_DETENT = 120


class WheelAccumulator:
    """Float hi-res units -> (hi_res_int, legacy_detents) with remainder carry.

    Emits REL_*_HI_RES for every whole unit, and the legacy REL_WHEEL/REL_HWHEEL
    detent each time the running total crosses a multiple of 120, which is what
    real high-resolution mice do and what libinput expects.
    """

    def __init__(self) -> None:
        self.frac = 0.0
        self.total = 0  # hi-res units since last detent

    def feed(self, units: float) -> tuple[int, int]:
        f = units + self.frac
        hi = int(f)
        self.frac = f - hi
        if hi == 0:
            return 0, 0
        if (self.total > 0 > hi) or (self.total < 0 < hi):
            self.total = 0  # direction change: start a fresh detent
        self.total += hi
        detents = int(self.total / HI_RES_PER_DETENT)
        self.total -= detents * HI_RES_PER_DETENT
        return hi, detents


class Injector:
    """Common front end: tracks held buttons/keys so everything can be released."""

    BUTTONS = ("left", "right", "middle")

    def __init__(self) -> None:
        self.kbd = KeyboardState()
        self.kbd_unmapped_seen: set[str] = set()
        self.buttons_down: set[str] = set()
        self.vwheel = WheelAccumulator()
        self.hwheel = WheelAccumulator()

    # backend hooks
    def _move(self, dx: int, dy: int) -> None: ...
    def _button(self, name: str, value: int) -> None: ...
    def _wheel(self, v_hi: int, v_det: int, h_hi: int, h_det: int) -> None: ...
    def _keys(self, events: list[tuple[str, int]]) -> None: ...
    def close(self) -> None: ...

    def action(self, act: tuple) -> None:
        kind = act[0]
        if kind == "move":
            self._move(act[1], act[2])
        elif kind == "button":
            name, value = act[1], act[2]
            if name not in self.BUTTONS:
                return
            if value and name not in self.buttons_down:
                self.buttons_down.add(name)
                self._button(name, 1)
            elif not value and name in self.buttons_down:
                self.buttons_down.discard(name)
                self._button(name, 0)
        elif kind == "scroll":
            v_hi, v_det = self.vwheel.feed(act[1])
            h_hi, h_det = self.hwheel.feed(act[2])
            if v_hi or h_hi:
                self._wheel(v_hi, v_det, h_hi, h_det)

    def key(self, code: str, down: bool, mods: int) -> None:
        events = self.kbd.apply(code, down, mods)
        if events:
            self._keys(events)
        elif code not in CODE_TO_KEY and code not in self.kbd_unmapped_seen:
            # (mapped codes can also yield no events: repeated down, or an up
            # for a key already released by modifier sync / release-all)
            self.kbd_unmapped_seen.add(code)
            log.info("unmapped key code %r ignored", code)

    def release_all(self) -> None:
        for name in sorted(self.buttons_down):
            self._button(name, 0)
        self.buttons_down.clear()
        events = self.kbd.release_all()
        if events:
            self._keys(events)


class DryRunInjector(Injector):
    def _move(self, dx, dy):
        log.info("move %+d %+d", dx, dy)

    def _button(self, name, value):
        log.info("button %s %s", name, "down" if value else "up")

    def _wheel(self, v_hi, v_det, h_hi, h_det):
        log.info("wheel v=%+d (detents %+d) h=%+d (detents %+d)", v_hi, v_det, h_hi, h_det)

    def _keys(self, events):
        for name, value in events:
            log.info("key %s %s", name, "down" if value else "up")


class UInputInjector(Injector):
    """A relative mouse (unless mouse=False, for touchpad mode) and a full keyboard."""

    def __init__(self, mouse: bool = True) -> None:
        super().__init__()
        from evdev import UInput, ecodes as e  # imported lazily: dry-run needs no evdev

        self.e = e
        self.btn = {"left": e.BTN_LEFT, "right": e.BTN_RIGHT, "middle": e.BTN_MIDDLE}
        rel_wheel_hi = getattr(e, "REL_WHEEL_HI_RES", 0x0B)
        rel_hwheel_hi = getattr(e, "REL_HWHEEL_HI_RES", 0x0C)
        self.rel_wheel_hi, self.rel_hwheel_hi = rel_wheel_hi, rel_hwheel_hi
        self.keycodes = {name: e.ecodes[name] for name in all_keys()}
        bus = getattr(e, "BUS_VIRTUAL", 0x06)
        self.mouse = None if not mouse else UInput(
            {e.EV_KEY: list(self.btn.values()),
             e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL, rel_wheel_hi, rel_hwheel_hi]},
            name="input-bridge mouse", bustype=bus, vendor=0x1209, product=0x0001)
        self.keyboard = UInput(
            {e.EV_KEY: sorted(set(self.keycodes.values()))},
            name="input-bridge keyboard", bustype=bus, vendor=0x1209, product=0x0002)
        # .device is None unless we may read the new /dev/input/eventN (needs
        # the input group, which we deliberately do not require)
        log.info("uinput devices created: %s",
                 ", ".join(f"{u.name!r}" + (f" ({u.device.path})" if u.device else "")
                           for u in (self.mouse, self.keyboard) if u is not None))

    def _move(self, dx, dy):
        e = self.e
        if dx:
            self.mouse.write(e.EV_REL, e.REL_X, dx)
        if dy:
            self.mouse.write(e.EV_REL, e.REL_Y, dy)
        self.mouse.syn()

    def _button(self, name, value):
        self.mouse.write(self.e.EV_KEY, self.btn[name], value)
        self.mouse.syn()

    def _wheel(self, v_hi, v_det, h_hi, h_det):
        e = self.e
        if v_hi:
            self.mouse.write(e.EV_REL, self.rel_wheel_hi, v_hi)
        if v_det:
            self.mouse.write(e.EV_REL, e.REL_WHEEL, v_det)
        if h_hi:
            self.mouse.write(e.EV_REL, self.rel_hwheel_hi, h_hi)
        if h_det:
            self.mouse.write(e.EV_REL, e.REL_HWHEEL, h_det)
        self.mouse.syn()

    def _keys(self, events):
        for name, value in events:
            self.keyboard.write(self.e.EV_KEY, self.keycodes[name], value)
            self.keyboard.syn()

    def close(self):
        try:
            self.release_all()
        finally:
            if self.mouse is not None:
                self.mouse.close()
            self.keyboard.close()
