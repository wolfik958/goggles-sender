# SPDX-License-Identifier: AGPL-3.0-or-later
import unittest

from inputbridge.touchpad import (NUM_SLOTS, TOOLS, Geometry, MTEncoder, Touchpad,
                                  format_frame)

G = Geometry(x_max=1000, y_max=2000, resolution=40)
SYN = ("EV_SYN", "SYN_REPORT", 0)


def A(code, v):
    return ("EV_ABS", code, v)


def K(code, v):
    return ("EV_KEY", code, v)


class GeometryTest(unittest.TestCase):
    def test_from_css_pixel10_portrait(self):
        g = Geometry.from_css(412, 915)          # Pixel-class phone in dp
        w, h = g.size_mm
        self.assertAlmostEqual(w, 65.4, delta=0.2)
        self.assertAlmostEqual(h, 145.3, delta=0.2)
        self.assertAlmostEqual(g.x_max / g.y_max, 412 / 915, places=3)

    def test_orientation(self):
        a = Geometry.from_css(412, 778)                           # with browser toolbars
        self.assertTrue(Geometry.from_css(412, 915).same_orientation(a))   # +18%: full screen
        self.assertFalse(Geometry.from_css(915, 412).same_orientation(a))  # rotated
        self.assertFalse(a.same_orientation(None))


class SlotsAndFrames(unittest.TestCase):
    def setUp(self):
        self.e = MTEncoder(G)

    def test_first_touch(self):
        f = self.e.update([(7, 0.5, 0.25)])
        self.assertEqual(f, [A("ABS_MT_TRACKING_ID", 0), A("ABS_MT_POSITION_X", 500),
                             A("ABS_MT_POSITION_Y", 500), K("BTN_TOUCH", 1),
                             K("BTN_TOOL_FINGER", 1), A("ABS_X", 500), A("ABS_Y", 500), SYN])

    def test_unchanged_snapshot_is_no_frame(self):
        self.e.update([(7, 0.5, 0.25)])
        self.assertEqual(self.e.update([(7, 0.5, 0.25)]), [])

    def test_move_emits_only_changed_axes(self):
        self.e.update([(7, 0.5, 0.25)])
        f = self.e.update([(7, 0.6, 0.25)])
        self.assertEqual(f, [A("ABS_MT_POSITION_X", 600), A("ABS_X", 600), SYN])

    def test_second_finger_gets_slot1_and_doubletap(self):
        self.e.update([(7, 0.1, 0.1)])
        f = self.e.update([(7, 0.1, 0.1), (9, 0.9, 0.9)])
        self.assertEqual(f, [A("ABS_MT_SLOT", 1), A("ABS_MT_TRACKING_ID", 1),
                             A("ABS_MT_POSITION_X", 900), A("ABS_MT_POSITION_Y", 1800),
                             K("BTN_TOOL_FINGER", 0), K("BTN_TOOL_DOUBLETAP", 1), SYN])
        # ABS_X/Y keep following the oldest contact (slot 0): not in this frame

    def test_lift_releases_slot_and_tools(self):
        self.e.update([(7, 0.1, 0.1), (9, 0.9, 0.9)])
        f = self.e.update([(9, 0.9, 0.9)])
        self.assertEqual(f, [A("ABS_MT_SLOT", 0), A("ABS_MT_TRACKING_ID", -1),
                             K("BTN_TOOL_DOUBLETAP", 0), K("BTN_TOOL_FINGER", 1),
                             A("ABS_X", 900), A("ABS_Y", 1800), SYN])  # single-touch follows survivor
        f = self.e.update([])
        self.assertEqual(f, [A("ABS_MT_SLOT", 1), A("ABS_MT_TRACKING_ID", -1),
                             K("BTN_TOUCH", 0), K("BTN_TOOL_FINGER", 0), SYN])

    def test_lowest_free_slot_and_increasing_tracking_ids(self):
        self.e.update([(1, 0.1, 0.1), (2, 0.2, 0.2), (3, 0.3, 0.3)])
        self.e.update([(1, 0.1, 0.1), (3, 0.3, 0.3)])          # slot 1 freed
        self.e.update([(1, 0.1, 0.1), (3, 0.3, 0.3), (4, 0.4, 0.4)])
        s = self.e.slots
        self.assertEqual([x.touch_id if x else None for x in s], [1, 4, 3, None, None])
        self.assertEqual(s[1].tracking_id, 3)                  # 0,1,2 used before

    def test_slot_not_reused_in_the_frame_that_freed_it(self):
        self.e.update([(1, 0.1, 0.1)])
        f = self.e.update([(2, 0.5, 0.5)])                     # 1 lifts, 2 lands, same frame
        self.assertEqual(self.e.slots[0], None)
        self.assertEqual(self.e.slots[1].touch_id, 2)
        self.assertIn(A("ABS_MT_TRACKING_ID", -1), f)
        self.assertLess(f.index(A("ABS_MT_TRACKING_ID", -1)),
                        f.index(A("ABS_MT_TRACKING_ID", 1)))
        self.assertNotIn(K("BTN_TOUCH", 0), f)                 # contact never broke

    def test_tool_per_finger_count_and_overflow(self):
        touches = []
        for n in range(1, 7):
            touches.append((n, n / 10, n / 10))
            f = self.e.update(list(touches))
            expected = TOOLS[min(n, NUM_SLOTS) - 1]
            if n <= NUM_SLOTS:
                self.assertIn(K(expected, 1), f)
        self.assertEqual(self.e.overflow, 1)                   # 6th finger got no slot
        self.assertEqual(sum(1 for s in self.e.slots if s), NUM_SLOTS)

    def _replay(self, frames):
        """Apply event lists to a model; check each SYN frame's BTN_TOOL/BTN_TOUCH
        against that frame's active-slot count. Returns (slots, tool) at the end."""
        slots, cur, tools, touch = {}, 0, set(), 0
        for f in frames:
            for _t, code, v in f:
                if code == "ABS_MT_SLOT":
                    cur = v
                elif code == "ABS_MT_TRACKING_ID":
                    if v == -1:
                        slots.pop(cur)
                    else:
                        self.assertNotIn(cur, slots, "slot reused without a -1 frame")
                        slots[cur] = v
                elif code.startswith("BTN_TOOL_"):
                    (tools.add if v else tools.discard)(code)
                elif code == "BTN_TOUCH":
                    touch = v
                elif code == "SYN_REPORT":
                    n = len(slots)
                    self.assertEqual(tools, {TOOLS[n - 1]} if n else set(),
                                     f"BTN_TOOL vs {n} active slots")
                    self.assertEqual(touch, 1 if n else 0)
        return slots, tools

    def test_six_fingers_one_lifts_leaves_five_with_quinttap(self):
        six = [(i, i / 10, i / 10) for i in range(1, 7)]
        frames = [self.e.update(six[:n]) for n in range(1, 7)]
        self.assertEqual(sum(1 for s in self.e.slots if s), 5)   # 6th waits
        lift = self.e.update(six[:2] + six[3:])                  # finger 3 (slot 2) lifts
        frames.append(lift)
        self.assertEqual(lift.count(SYN), 2)                     # lift frame, then promotion
        first = lift[:lift.index(SYN) + 1]
        self.assertIn(A("ABS_MT_TRACKING_ID", -1), first)
        self.assertIn(K("BTN_TOOL_QUADTAP", 1), first)           # 4 slots in that frame
        second = lift[lift.index(SYN) + 1:]
        self.assertIn(K("BTN_TOOL_QUINTTAP", 1), second)
        self.assertEqual(self.e.slots[2].touch_id, 6)            # 6th finger got the freed slot
        slots, tools = self._replay(frames)
        self.assertEqual((len(slots), tools), (5, {"BTN_TOOL_QUINTTAP"}))
        # the five remaining fingers keep their original tracking IDs
        self.assertEqual({s.touch_id: s.tracking_id for s in self.e.slots},
                         {1: 0, 2: 1, 4: 3, 5: 4, 6: 5})
        # all lift: everything released, tools consistent all the way
        frames.append(self.e.update([]))
        self.assertEqual(self._replay(frames), ({}, set()))

    def test_tool_always_matches_slots_in_random_sequences(self):
        import random
        rng = random.Random(1234)
        frames, down, next_id = [], {}, 0
        for _ in range(2000):
            r = rng.random()
            if r < 0.3 and len(down) < 8:
                down[next_id] = (rng.random(), rng.random()); next_id += 1
            elif r < 0.6 and down:
                down.pop(rng.choice(list(down)))
            elif down:
                k = rng.choice(list(down)); down[k] = (rng.random(), rng.random())
            frames.append(self.e.update([(k, x, y) for k, (x, y) in down.items()]))
        frames.append(self.e.update([]))
        self.assertEqual(self._replay(frames), ({}, set()))

    def test_tracking_id_wraps(self):
        self.e.next_tracking = 0xFFFF
        self.e.update([(1, 0.1, 0.1)])
        self.assertEqual(self.e.slots[0].tracking_id, 0xFFFF)
        self.e.update([(1, 0.1, 0.1), (2, 0.2, 0.2)])
        self.assertEqual(self.e.slots[1].tracking_id, 0)
        # oldest contact (0xFFFF, before the wrap) still drives ABS_X
        f = self.e.update([(1, 0.15, 0.1), (2, 0.25, 0.2)])
        self.assertIn(A("ABS_X", 150), f)

    def test_coordinates_clamped_and_scaled(self):
        self.e.update([(1, -0.005, 1.004)])
        s = self.e.slots[0]
        self.assertEqual((s.x, s.y), (0, 2000))

    def test_release_all(self):
        self.e.update([(1, 0.1, 0.1), (2, 0.2, 0.2)])
        f = self.e.release_all()
        self.assertEqual(f.count(A("ABS_MT_TRACKING_ID", -1)), 2)
        self.assertIn(K("BTN_TOUCH", 0), f)
        self.assertIn(K("BTN_TOOL_DOUBLETAP", 0), f)
        self.assertEqual(f[-2:], [K("BTN_LEFT", 0), SYN])
        self.assertEqual(self.e.slots, [None] * NUM_SLOTS)
        # nothing down: release_all still clears BTN_LEFT, and is otherwise empty
        self.assertEqual(self.e.release_all(), [K("BTN_LEFT", 0), SYN])

    def test_every_frame_ends_with_one_syn(self):
        seq = [[(1, .1, .1)], [(1, .2, .1)], [(1, .2, .1), (2, .5, .5)], [(2, .5, .6)], []]
        for snap in seq:
            f = self.e.update(snap)
            self.assertEqual(f[-1], SYN)
            self.assertEqual(f.count(SYN), 1)

    def test_names_valid_for_evdev(self):
        from evdev import ecodes
        e = MTEncoder(G)
        frames = [e.update([(1, .1, .1), (2, .2, .2), (3, .3, .3), (4, .4, .4), (5, .5, .5)]),
                  e.release_all()]
        for f in frames:
            for etype, code, _ in f:
                self.assertIn(etype, ecodes.ecodes)
                self.assertIn(code, ecodes.ecodes)


class DryRunTouchpad(unittest.TestCase):
    def test_frames_logged_after_configure(self):
        tp = Touchpad(dry_run=True)
        tp.frame([(1, .5, .5)])                 # before geometry: ignored
        self.assertEqual(tp.frames, 0)
        with self.assertLogs("inputbridge.touchpad", "INFO") as cm:
            tp.configure(412, 915)
            tp.frame([(1, .5, .5)])
            tp.release_all()
        self.assertEqual(tp.frames, 2)
        self.assertTrue(any("MT TRACKING_ID=0 X=" in line for line in cm.output))

    def test_same_orientation_resize_keeps_device_and_rescales(self):
        tp = Touchpad(dry_run=True)
        with self.assertLogs("inputbridge.touchpad", "INFO") as cm:
            tp.configure(412, 778)                 # toolbars visible
            enc, geom = tp.enc, tp.geom
            tp.frame([(1, 0.5, 1.0)])              # bottom edge of the smaller area
            tp.configure(412, 915)                 # full screen: +18% height
            self.assertIs(tp.enc, enc)             # same device/encoder, slots intact
            self.assertEqual(tp.geom, geom)
            tp.frame([(1, 0.5, 1.0)])              # bottom edge of the larger area
        self.assertEqual(enc.slots[0].y, geom.y_max)  # both map to the full ABS range
        self.assertTrue(any("keeping the portrait device" in l for l in cm.output))
        self.assertFalse(any("TRACKING_ID=-1" in l for l in cm.output))

    def test_rotation_releases_all_slots_then_recreates(self):
        tp = Touchpad(dry_run=True)
        with self.assertLogs("inputbridge.touchpad", "INFO") as cm:
            tp.configure(412, 915)
            tp.frame([(1, .2, .2), (2, .8, .8)])
            tp.configure(915, 412)                 # rotate with two fingers down
        lines = cm.output
        release = next(i for i, l in enumerate(lines) if "TRACKING_ID=-1" in l)
        created = [i for i, l in enumerate(lines) if "touchpad (dry run)" in l]
        self.assertEqual(len(created), 2)
        self.assertLess(release, created[1])       # released before the new device
        self.assertEqual(lines[release].count("TRACKING_ID=-1"), 2)
        for s in ("BTN_TOUCH=0", "TOOL_DOUBLETAP=0", "BTN_LEFT=0"):
            self.assertIn(s, lines[release])
        self.assertTrue(tp.geom.landscape)
        self.assertEqual(tp.enc.slots, [None] * NUM_SLOTS)

    def test_format_frame(self):
        s = format_frame([A("ABS_MT_SLOT", 1), A("ABS_MT_TRACKING_ID", 4),
                          K("BTN_TOOL_DOUBLETAP", 1), SYN])
        self.assertEqual(s, "SLOT=1 TRACKING_ID=4 TOOL_DOUBLETAP=1")


if __name__ == "__main__":
    unittest.main()
