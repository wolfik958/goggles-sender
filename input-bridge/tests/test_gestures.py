# SPDX-License-Identifier: AGPL-3.0-or-later
import unittest

from inputbridge.gestures import GestureConfig, GestureRecognizer, PointerAccel
from inputbridge.inject import HI_RES_PER_DETENT, WheelAccumulator

LEFT_DOWN, LEFT_UP = ("button", "left", 1), ("button", "left", 0)


class Sim:
    """Drives a recognizer with client ms and server seconds kept in step."""

    def __init__(self, cfg=None):
        self.cfg = cfg or GestureConfig()
        self.r = GestureRecognizer(self.cfg)
        self.ms = 1000.0
        self.out: list[tuple] = []

    @property
    def now(self):
        return self.ms / 1000.0

    def wait(self, ms):
        self.ms += ms
        if self.r.deadline is not None and self.now >= self.r.deadline:
            self.out += self.r.timeout(self.now)

    def down(self, *touches):
        self.out += self.r.down(list(touches), self.ms, self.now)

    def move(self, *touches):
        self.out += self.r.move(list(touches), self.ms, self.now)

    def up(self, *touches):
        self.out += self.r.up(list(touches), self.ms, self.now)

    def kinds(self, kind):
        return [a for a in self.out if a[0] == kind]

    def buttons(self):
        return [a for a in self.out if a[0] == "button"]

    def total_move(self):
        return (sum(a[1] for a in self.kinds("move")), sum(a[2] for a in self.kinds("move")))


class Tap(unittest.TestCase):
    def test_tap_clicks_immediately(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(60); s.up((0, 100, 100))
        self.assertEqual(s.out, [LEFT_DOWN, LEFT_UP, ("haptic",)])
        self.assertIsNone(s.r.deadline)            # nothing pending after a tap
        self.assertEqual(s.r.state, "idle")

    def test_tap_wobble_within_slop_still_clicks(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(30); s.move((0, 102, 101)); s.wait(30); s.up((0, 102, 101))
        self.assertEqual(s.kinds("move"), [])  # below move_slop: pointer did not move
        self.assertEqual(s.buttons(), [LEFT_DOWN, LEFT_UP])

    def test_slow_tap_between_tap_and_long_press_does_nothing(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(250); s.up((0, 100, 100))   # > tap_ms, < long_press
        self.assertEqual(s.out, [])

    def test_move_is_not_a_tap(self):
        s = Sim()
        s.down((0, 100, 100))
        for i in range(1, 6):
            s.wait(8); s.move((0, 100 + 10 * i, 100))
        s.up((0, 150, 100))
        self.assertEqual(s.buttons(), [])
        self.assertGreater(s.total_move()[0], 0)

    def test_double_tap_is_two_clicks(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(50); s.up((0, 100, 100))
        s.wait(80)
        s.down((1, 100, 100)); s.wait(50); s.up((1, 100, 100))
        self.assertEqual(s.buttons(), [LEFT_DOWN, LEFT_UP, LEFT_DOWN, LEFT_UP])
        self.assertEqual(len(s.kinds("haptic")), 2)


class LongPressDrag(unittest.TestCase):
    def test_long_press_engages_drag_with_tick(self):
        s = Sim()
        s.down((0, 100, 100))
        s.wait(290)
        self.assertEqual(s.out, [])                # not yet
        s.wait(20)                                 # 310 ms: timer fires
        self.assertEqual(s.out, [LEFT_DOWN, ("haptic", "tick")])
        self.assertEqual(s.r.state, "drag")

    def test_long_press_then_move_drags_and_lift_releases(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(320)
        for i in range(1, 10):
            s.wait(16); s.move((0, 100, 100 + 8 * i))
        self.assertEqual(s.buttons(), [LEFT_DOWN])  # held for the whole drag
        s.wait(1000)                                # pausing mid-drag keeps it held
        self.assertEqual(s.buttons(), [LEFT_DOWN])
        self.assertGreater(s.total_move()[1], 0)
        s.up((0, 100, 172))
        self.assertEqual(s.buttons(), [LEFT_DOWN, LEFT_UP])
        # every motion lands between press and release
        kinds = [a[0] for a in s.out if a[0] in ("move", "button")]
        self.assertEqual((kinds[0], kinds[-1]), ("button", "button"))
        self.assertEqual(s.r.state, "idle")

    def test_long_press_without_move_is_press_and_release(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(400); s.up((0, 100, 100))
        self.assertEqual(s.buttons(), [LEFT_DOWN, LEFT_UP])
        self.assertEqual(s.kinds("move"), [])

    def test_jitter_after_engage_does_not_move(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(320)
        s.wait(16); s.move((0, 102, 101))           # within move_slop of the press spot
        self.assertEqual(s.kinds("move"), [])

    def test_moving_first_cancels_long_press(self):
        s = Sim()
        s.down((0, 100, 100))
        for i in range(1, 4):
            s.wait(16); s.move((0, 100 + 10 * i, 100))
        self.assertIsNone(s.r.deadline)
        s.wait(500)                                 # finger rests after moving
        s.up((0, 130, 100))
        self.assertEqual(s.buttons(), [])

    def test_second_finger_cancels_long_press(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(20); s.down((1, 160, 100))
        s.wait(400)
        self.assertEqual(s.buttons(), [])
        s.up((0, 100, 100), (1, 160, 100))
        self.assertEqual(s.buttons(), [])           # too slow for a right click

    def test_extra_finger_during_drag_is_ignored(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(320)
        s.down((1, 200, 100)); s.wait(16); s.move((0, 100, 140))
        s.up((1, 200, 100))
        self.assertEqual(s.buttons(), [LEFT_DOWN])
        s.up((0, 100, 140))
        self.assertEqual(s.buttons(), [LEFT_DOWN, LEFT_UP])

    def test_cancel_during_drag_releases(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(320)
        self.assertEqual(s.r.cancel(), [LEFT_UP])
        self.assertEqual(s.r.state, "idle")

    def test_timeout_after_lift_is_noop(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(60); s.up((0, 100, 100))
        self.assertEqual(s.r.timeout(s.now + 1), [])


class MultiFinger(unittest.TestCase):
    def test_two_finger_tap_right_click(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(15); s.down((1, 160, 100))
        s.wait(80); s.up((0, 100, 100)); s.wait(10); s.up((1, 160, 100))
        self.assertEqual(s.buttons(), [("button", "right", 1), ("button", "right", 0)])
        self.assertEqual(s.kinds("move"), [])
        self.assertEqual(len(s.kinds("haptic")), 1)

    def test_simultaneous_two_finger_tap(self):
        s = Sim()
        s.down((0, 100, 100), (1, 160, 100)); s.wait(90); s.up((0, 100, 100), (1, 160, 100))
        self.assertEqual(s.buttons(), [("button", "right", 1), ("button", "right", 0)])

    def test_three_finger_tap_middle_click(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(10); s.down((1, 150, 100)); s.wait(10); s.down((2, 200, 100))
        s.wait(80); s.up((0, 100, 100), (1, 150, 100), (2, 200, 100))
        self.assertEqual(s.buttons(), [("button", "middle", 1), ("button", "middle", 0)])

    def test_slow_two_finger_hold_no_click(self):
        s = Sim()
        s.down((0, 100, 100), (1, 160, 100)); s.wait(600); s.up((0, 100, 100), (1, 160, 100))
        self.assertEqual(s.buttons(), [])

    def test_moving_then_second_finger_no_right_click(self):
        s = Sim()
        s.down((0, 100, 100)); s.wait(10); s.move((0, 130, 100))
        s.wait(10); s.down((1, 200, 100)); s.wait(30); s.up((0, 130, 100), (1, 200, 100))
        self.assertEqual(s.buttons(), [])

    def test_two_finger_drag_scrolls_natural(self):
        s = Sim()
        s.down((0, 100, 300), (1, 160, 300))
        for i in range(1, 11):                      # fingers move up the screen
            s.wait(16); s.move((0, 100, 300 - 10 * i), (1, 160, 300 - 10 * i))
        s.up((0, 100, 200), (1, 160, 200))
        scroll = s.kinds("scroll")
        self.assertTrue(scroll)
        v = sum(a[1] for a in scroll)
        h = sum(a[2] for a in scroll)
        # 100 px up, natural: content follows finger up -> scroll down (negative v)
        self.assertAlmostEqual(v, -100 * s.cfg.scroll_factor, delta=1e-6)
        self.assertEqual(h, 0)                      # locked to the vertical axis
        self.assertEqual(s.buttons(), [])           # scrolling is not a right click
        self.assertEqual(s.kinds("move"), [])

    def test_traditional_scroll_direction(self):
        s = Sim(GestureConfig(natural_scroll=False))
        s.down((0, 100, 300), (1, 160, 300))
        for i in range(1, 6):
            s.wait(16); s.move((0, 100, 300 - 10 * i), (1, 160, 300 - 10 * i))
        self.assertGreater(sum(a[1] for a in s.kinds("scroll")), 0)

    def test_horizontal_scroll(self):
        s = Sim()
        s.down((0, 100, 300), (1, 100, 360))
        for i in range(1, 6):
            s.wait(16); s.move((0, 100 + 10 * i, 300), (1, 100 + 10 * i, 360))
        scroll = s.kinds("scroll")
        self.assertEqual(sum(a[1] for a in scroll), 0)
        self.assertLess(sum(a[2] for a in scroll), 0)  # finger right -> wheel left (natural)

    def test_lifting_one_finger_does_not_jump_or_move(self):
        s = Sim()
        s.down((0, 100, 300), (1, 160, 300))
        s.wait(16); s.move((0, 100, 280), (1, 160, 280))
        before = len(s.kinds("scroll"))
        s.up((1, 160, 280))
        s.wait(16); s.move((0, 100, 200))           # remaining finger wanders
        self.assertEqual(len(s.kinds("scroll")), before)
        self.assertEqual(s.kinds("move"), [])
        s.up((0, 100, 200))
        self.assertEqual(s.r.state, "idle")


class Accel(unittest.TestCase):
    def test_slow_motion_is_linear(self):
        cfg = GestureConfig(sens=1.5, accel=0.8)
        a = PointerAccel(cfg)
        t, total = 0.0, 0
        for _ in range(100):  # 1 px per 16 ms = 0.06 px/ms, below threshold
            t += 16
            total += a.feed(1.0, 0.0, t)[0]
        self.assertIn(total, (149, 150))  # 100 px * 1.5, remainder carried

    def test_fast_motion_accelerates(self):
        cfg = GestureConfig(sens=1.5, accel=0.8)
        slow, fast = PointerAccel(cfg), PointerAccel(cfg)
        ts = tf = 0.0
        s_total = f_total = 0
        for _ in range(10):                 # same 200 px distance overall
            ts += 80; s_total += slow.feed(20.0, 0.0, ts)[0]   # 0.25 px/ms
            tf += 8;  f_total += fast.feed(20.0, 0.0, tf)[0]   # 2.5 px/ms
        self.assertGreater(f_total, s_total * 1.8)

    def test_gain_capped(self):
        cfg = GestureConfig(sens=1.0, accel=10.0, max_gain=3.0)
        a = PointerAccel(cfg)
        dx, _ = a.feed(100.0, 0.0, 1.0)
        self.assertLessEqual(dx, 300)

    def test_negative_motion_symmetric(self):
        cfg = GestureConfig()
        p, n = PointerAccel(cfg), PointerAccel(cfg)
        for i in range(1, 20):
            px, _ = p.feed(3.3, 0, i * 8)
            nx, _ = n.feed(-3.3, 0, i * 8)
            self.assertEqual(px, -nx)


class Wheel(unittest.TestCase):
    def test_detent_every_120_units(self):
        w = WheelAccumulator()
        his, dets = 0, 0
        for _ in range(60):
            hi, det = w.feed(10.5)
            his += hi; dets += det
        self.assertEqual(his, 630)
        self.assertEqual(dets, 630 // HI_RES_PER_DETENT)

    def test_direction_change_resets_partial_detent(self):
        w = WheelAccumulator()
        self.assertEqual(w.feed(100), (100, 0))
        self.assertEqual(w.feed(-30), (-30, 0))   # no detent from the old +100
        self.assertEqual(w.feed(-90), (-90, -1))


if __name__ == "__main__":
    unittest.main()
