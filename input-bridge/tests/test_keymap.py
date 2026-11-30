# SPDX-License-Identifier: AGPL-3.0-or-later
import re
import unittest
from pathlib import Path

from inputbridge.keymap import CODE_TO_KEY, KeyboardState, all_keys

HEADER = Path("/usr/include/linux/input-event-codes.h")


def header_codes() -> dict[str, int]:
    defs = dict(re.findall(r"^#define\s+(KEY_\w+)\s+(\S+)", HEADER.read_text(), re.M))
    out: dict[str, int] = {}

    def resolve(name, depth=0):
        v = defs[name]
        if v in defs and depth < 5:
            return resolve(v, depth + 1)
        return int(v, 0)

    for name in defs:
        try:
            out[name] = resolve(name)
        except (ValueError, KeyError):
            pass
    return out


class KeymapTable(unittest.TestCase):
    @unittest.skipUnless(HEADER.exists(), "kernel headers not installed")
    def test_every_name_is_a_kernel_keycode(self):
        codes = header_codes()
        missing = [k for k in all_keys() if k not in codes]
        self.assertEqual(missing, [])
        self.assertEqual(codes["KEY_A"], 30)
        self.assertEqual(codes["KEY_102ND"], 86)

    def test_every_name_known_to_python_evdev(self):
        try:
            from evdev import ecodes
        except ImportError:
            self.skipTest("python3-evdev not installed")
        self.assertEqual([k for k in all_keys() if k not in ecodes.ecodes], [])

    def test_full_keyboard_coverage(self):
        for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            self.assertEqual(CODE_TO_KEY[f"Key{c}"], f"KEY_{c}")
        for d in range(10):
            self.assertEqual(CODE_TO_KEY[f"Digit{d}"], f"KEY_{d}")
            self.assertEqual(CODE_TO_KEY[f"Numpad{d}"], f"KEY_KP{d}")
        for f in range(1, 25):
            self.assertEqual(CODE_TO_KEY[f"F{f}"], f"KEY_F{f}")
        for code in ("Enter", "Escape", "Backspace", "Tab", "Space", "Minus", "Equal",
                     "BracketLeft", "BracketRight", "Backslash", "Semicolon", "Quote",
                     "Backquote", "Comma", "Period", "Slash", "CapsLock", "PrintScreen",
                     "ScrollLock", "Pause", "Insert", "Home", "PageUp", "Delete", "End",
                     "PageDown", "ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp",
                     "NumLock", "NumpadDivide", "NumpadMultiply", "NumpadSubtract",
                     "NumpadAdd", "NumpadEnter", "NumpadDecimal", "IntlBackslash",
                     "ContextMenu", "ShiftLeft", "ShiftRight", "ControlLeft",
                     "ControlRight", "AltLeft", "AltRight", "MetaLeft", "MetaRight"):
            self.assertIn(code, CODE_TO_KEY)

    def test_specific_mappings(self):
        self.assertEqual(CODE_TO_KEY["Quote"], "KEY_APOSTROPHE")
        self.assertEqual(CODE_TO_KEY["Backquote"], "KEY_GRAVE")
        self.assertEqual(CODE_TO_KEY["Period"], "KEY_DOT")
        self.assertEqual(CODE_TO_KEY["PrintScreen"], "KEY_SYSRQ")
        self.assertEqual(CODE_TO_KEY["AltRight"], "KEY_RIGHTALT")
        self.assertEqual(CODE_TO_KEY["MetaLeft"], "KEY_LEFTMETA")
        self.assertEqual(CODE_TO_KEY["IntlBackslash"], "KEY_102ND")

    def test_power_keys_not_forwarded(self):
        for code in ("Power", "Sleep", "WakeUp", "Fn"):
            self.assertNotIn(code, CODE_TO_KEY)


SHIFT, CTRL, ALT, META = 1, 2, 4, 8


class Modifiers(unittest.TestCase):
    def setUp(self):
        self.k = KeyboardState()

    def test_plain_key(self):
        self.assertEqual(self.k.apply("KeyA", True, 0), [("KEY_A", 1)])
        self.assertEqual(self.k.apply("KeyA", False, 0), [("KEY_A", 0)])

    def test_shift_sequence_from_browser(self):
        # what Chrome sends for Shift+A
        self.assertEqual(self.k.apply("ShiftLeft", True, SHIFT), [("KEY_LEFTSHIFT", 1)])
        self.assertEqual(self.k.apply("KeyA", True, SHIFT), [("KEY_A", 1)])
        self.assertEqual(self.k.apply("KeyA", False, SHIFT), [("KEY_A", 0)])
        self.assertEqual(self.k.apply("ShiftLeft", False, 0), [("KEY_LEFTSHIFT", 0)])

    def test_swallowed_modifier_down_is_synthesized(self):
        # Android ate the Ctrl keydown, but the 'c' event says ctrl is held
        self.assertEqual(self.k.apply("KeyC", True, CTRL), [("KEY_LEFTCTRL", 1), ("KEY_C", 1)])

    def test_stuck_modifier_is_released(self):
        self.k.apply("AltLeft", True, ALT)
        # Alt keyup lost (e.g. Alt+Tab on the phone); the next key says alt is up
        self.assertEqual(self.k.apply("KeyX", True, 0), [("KEY_LEFTALT", 0), ("KEY_X", 1)])

    def test_modifier_event_not_reconciled_against_itself(self):
        self.assertEqual(self.k.apply("ShiftRight", True, SHIFT), [("KEY_RIGHTSHIFT", 1)])
        # left shift down while right is held: no spurious extra events
        self.assertEqual(self.k.apply("ShiftLeft", True, SHIFT), [("KEY_LEFTSHIFT", 1)])

    def test_combo(self):
        out = self.k.apply("KeyT", True, CTRL | SHIFT)
        self.assertEqual(out, [("KEY_LEFTSHIFT", 1), ("KEY_LEFTCTRL", 1), ("KEY_T", 1)])

    def test_duplicate_down_and_orphan_up_ignored(self):
        self.k.apply("KeyQ", True, 0)
        self.assertEqual(self.k.apply("KeyQ", True, 0), [])
        self.assertEqual(self.k.apply("KeyW", False, 0), [])

    def test_unknown_code(self):
        self.assertEqual(self.k.apply("Unidentified", True, CTRL), [])
        self.assertEqual(self.k.apply("Power", True, 0), [])

    def test_release_all(self):
        self.k.apply("KeyC", True, CTRL)
        self.assertEqual(sorted(self.k.release_all()), [("KEY_C", 0), ("KEY_LEFTCTRL", 0)])
        self.assertEqual(self.k.held, set())


class UnmappedLog(unittest.TestCase):
    def test_only_truly_unmapped_codes_are_reported(self):
        from inputbridge.inject import DryRunInjector
        inj = DryRunInjector()
        with self.assertLogs("inputbridge.inject", "INFO") as cm:
            inj.key("ControlLeft", False, 0)   # orphan up of a mapped key: silent
            inj.key("KeyC", True, 0)
            inj.key("KeyC", True, 0)           # duplicate down: silent
            inj.key("Fn", True, 0)             # really unmapped: reported once
            inj.key("Fn", False, 0)
        unmapped = [r for r in cm.output if "unmapped" in r]
        self.assertEqual(len(unmapped), 1)
        self.assertIn("'Fn'", unmapped[0])


if __name__ == "__main__":
    unittest.main()
