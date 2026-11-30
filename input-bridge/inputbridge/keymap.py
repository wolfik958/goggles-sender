# SPDX-License-Identifier: AGPL-3.0-or-later
"""Browser KeyboardEvent.code -> Linux evdev KEY_* names, plus modifier bookkeeping.

The table follows the UI Events KeyboardEvent code spec and Chromium's
keycode_converter (USB HID usage -> evdev). Values are evdev *names*; they are
resolved to numbers through python-evdev at runtime, and the unit tests check
every name against <linux/input-event-codes.h>.

Deliberately absent: Power, Sleep, WakeUp (a stray key on the phone's keyboard
should not suspend or power off the laptop), and Fn (never reported).
"""

from __future__ import annotations

CODE_TO_KEY: dict[str, str] = {}

for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    CODE_TO_KEY[f"Key{_c}"] = f"KEY_{_c}"
for _d in range(10):
    CODE_TO_KEY[f"Digit{_d}"] = f"KEY_{_d}"
    CODE_TO_KEY[f"Numpad{_d}"] = f"KEY_KP{_d}"
for _f in range(1, 25):
    CODE_TO_KEY[f"F{_f}"] = f"KEY_F{_f}"

CODE_TO_KEY.update({
    # writing system keys
    "Backquote": "KEY_GRAVE",
    "Minus": "KEY_MINUS",
    "Equal": "KEY_EQUAL",
    "BracketLeft": "KEY_LEFTBRACE",
    "BracketRight": "KEY_RIGHTBRACE",
    "Backslash": "KEY_BACKSLASH",
    "IntlHash": "KEY_BACKSLASH",      # ISO '#' key sits where ANSI '\' is
    "Semicolon": "KEY_SEMICOLON",
    "Quote": "KEY_APOSTROPHE",
    "Comma": "KEY_COMMA",
    "Period": "KEY_DOT",
    "Slash": "KEY_SLASH",
    "IntlBackslash": "KEY_102ND",
    "IntlRo": "KEY_RO",
    "IntlYen": "KEY_YEN",
    # functional keys
    "Escape": "KEY_ESC",
    "Tab": "KEY_TAB",
    "CapsLock": "KEY_CAPSLOCK",
    "Enter": "KEY_ENTER",
    "Backspace": "KEY_BACKSPACE",
    "Space": "KEY_SPACE",
    "ContextMenu": "KEY_COMPOSE",
    "ShiftLeft": "KEY_LEFTSHIFT",
    "ShiftRight": "KEY_RIGHTSHIFT",
    "ControlLeft": "KEY_LEFTCTRL",
    "ControlRight": "KEY_RIGHTCTRL",
    "AltLeft": "KEY_LEFTALT",
    "AltRight": "KEY_RIGHTALT",
    "MetaLeft": "KEY_LEFTMETA",
    "MetaRight": "KEY_RIGHTMETA",
    "OSLeft": "KEY_LEFTMETA",         # pre-2017 Chrome name
    "OSRight": "KEY_RIGHTMETA",
    "Convert": "KEY_HENKAN",
    "NonConvert": "KEY_MUHENKAN",
    "KanaMode": "KEY_KATAKANAHIRAGANA",
    "Lang1": "KEY_HANGEUL",
    "Lang2": "KEY_HANJA",
    "Lang3": "KEY_KATAKANA",
    "Lang4": "KEY_HIRAGANA",
    "Lang5": "KEY_ZENKAKUHANKAKU",
    # control pad
    "Insert": "KEY_INSERT",
    "Delete": "KEY_DELETE",
    "Home": "KEY_HOME",
    "End": "KEY_END",
    "PageUp": "KEY_PAGEUP",
    "PageDown": "KEY_PAGEDOWN",
    "PrintScreen": "KEY_SYSRQ",
    "ScrollLock": "KEY_SCROLLLOCK",
    "Pause": "KEY_PAUSE",
    # arrows
    "ArrowUp": "KEY_UP",
    "ArrowDown": "KEY_DOWN",
    "ArrowLeft": "KEY_LEFT",
    "ArrowRight": "KEY_RIGHT",
    # numpad
    "NumLock": "KEY_NUMLOCK",
    "NumpadDivide": "KEY_KPSLASH",
    "NumpadMultiply": "KEY_KPASTERISK",
    "NumpadSubtract": "KEY_KPMINUS",
    "NumpadAdd": "KEY_KPPLUS",
    "NumpadEnter": "KEY_KPENTER",
    "NumpadDecimal": "KEY_KPDOT",
    "NumpadEqual": "KEY_KPEQUAL",
    "NumpadComma": "KEY_KPCOMMA",
    "NumpadParenLeft": "KEY_KPLEFTPAREN",
    "NumpadParenRight": "KEY_KPRIGHTPAREN",
    # editing / legacy
    "Help": "KEY_HELP",
    "Again": "KEY_AGAIN",
    "Undo": "KEY_UNDO",
    "Cut": "KEY_CUT",
    "Copy": "KEY_COPY",
    "Paste": "KEY_PASTE",
    "Find": "KEY_FIND",
    "Props": "KEY_PROPS",
    "Select": "KEY_SELECT",
    "Open": "KEY_OPEN",
    # media / browser / launch
    "AudioVolumeMute": "KEY_MUTE",
    "AudioVolumeDown": "KEY_VOLUMEDOWN",
    "AudioVolumeUp": "KEY_VOLUMEUP",
    "VolumeMute": "KEY_MUTE",         # older Chrome names
    "VolumeDown": "KEY_VOLUMEDOWN",
    "VolumeUp": "KEY_VOLUMEUP",
    "MediaPlayPause": "KEY_PLAYPAUSE",
    "MediaPlay": "KEY_PLAYCD",
    "MediaPause": "KEY_PAUSECD",
    "MediaStop": "KEY_STOPCD",
    "MediaTrackNext": "KEY_NEXTSONG",
    "MediaTrackPrevious": "KEY_PREVIOUSSONG",
    "MediaFastForward": "KEY_FASTFORWARD",
    "MediaRewind": "KEY_REWIND",
    "MediaRecord": "KEY_RECORD",
    "MediaSelect": "KEY_MEDIA",
    "Eject": "KEY_EJECTCD",
    "LaunchMail": "KEY_MAIL",
    "LaunchApp1": "KEY_COMPUTER",
    "LaunchApp2": "KEY_CALC",
    "BrowserSearch": "KEY_SEARCH",
    "BrowserHome": "KEY_HOMEPAGE",
    "BrowserBack": "KEY_BACK",
    "BrowserForward": "KEY_FORWARD",
    "BrowserStop": "KEY_STOP",
    "BrowserRefresh": "KEY_REFRESH",
    "BrowserFavorites": "KEY_BOOKMARKS",
    "BrightnessUp": "KEY_BRIGHTNESSUP",
    "BrightnessDown": "KEY_BRIGHTNESSDOWN",
})

# Modifier bitmask sent by the page with every key event.
MOD_SHIFT, MOD_CTRL, MOD_ALT, MOD_META = 1, 2, 4, 8
MODIFIER_GROUPS: dict[int, tuple[str, str]] = {
    MOD_SHIFT: ("KEY_LEFTSHIFT", "KEY_RIGHTSHIFT"),
    MOD_CTRL: ("KEY_LEFTCTRL", "KEY_RIGHTCTRL"),
    MOD_ALT: ("KEY_LEFTALT", "KEY_RIGHTALT"),
    MOD_META: ("KEY_LEFTMETA", "KEY_RIGHTMETA"),
}


def all_keys() -> list[str]:
    """Every evdev key name the virtual keyboard must advertise."""
    return sorted(set(CODE_TO_KEY.values()))


class KeyboardState:
    """Tracks held keys and keeps modifiers consistent with the browser's view.

    Android sometimes swallows a modifier's keydown/keyup (Meta, Alt+Tab, focus
    changes), which would leave the laptop with a stuck or missing modifier. Each
    key event carries the browser's modifier bitmask; before applying the key we
    press a missing modifier (left variant) or release a stale one.
    """

    def __init__(self) -> None:
        self.held: set[str] = set()

    def apply(self, code: str, down: bool, mods: int) -> list[tuple[str, int]]:
        """Return (KEY_NAME, 1|0) events to emit, in order. Unknown codes -> []."""
        key = CODE_TO_KEY.get(code)
        if key is None:
            return []
        out: list[tuple[str, int]] = []
        for bit, (left, right) in MODIFIER_GROUPS.items():
            if key in (left, right):
                continue  # the event itself is this modifier: trust it
            want = bool(mods & bit)
            have = [k for k in (left, right) if k in self.held]
            if want and not have:
                self.held.add(left)
                out.append((left, 1))
            elif not want and have:
                for k in have:
                    self.held.discard(k)
                    out.append((k, 0))
        if down:
            if key in self.held:
                return out  # duplicate down (autorepeat is the compositor's job)
            self.held.add(key)
            out.append((key, 1))
        else:
            if key not in self.held:
                return out
            self.held.discard(key)
            out.append((key, 0))
        return out

    def release_all(self) -> list[tuple[str, int]]:
        out = [(k, 0) for k in sorted(self.held)]
        self.held.clear()
        return out
