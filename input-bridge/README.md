# input-bridge

Use a phone (tested target: mobile Chrome on a Pixel 10) as a touchpad and as a
relay for a Bluetooth keyboard paired to the phone, driving a Fedora laptop over
the LAN. It does not use the goggles. AGPL-3.0-or-later.

```
phone Chrome ── HTTPS GET /?t=TOKEN ──▶ static page
             ── WSS /ws?t=TOKEN  ── raw touches, KeyboardEvent.code + modifiers, pings ──▶
daemon ──▶ python-evdev uinput
  touchpad mode (default): touches → MT protocol B frames → "input-bridge touchpad"
                           (libinput does tap, scroll, pinch, swipes)
  mouse mode:              gesture recognizer + pointer accel → "input-bridge mouse"
                           (REL_X/Y, hi-res wheels, L/R/M buttons)
  both:                    keymap → "input-bridge keyboard" (every mapped KEY_*)
```

There are two modes:

- **Touchpad mode** is the default. The phone becomes a virtual multitouch
  touchpad, and the desktop's touchpad stack does the gestures. On GNOME (and
  other libinput desktops) you get the real thing: tap-to-click, two-finger
  scroll, pinch, 3/4-finger swipes, and the touchpad settings in Settings → Mouse &
  Touchpad.
- **Mouse mode** (`--mode mouse`) recognizes gestures in the daemon and drives a
  plain relative mouse with a scroll wheel. Keep it for hosts where a virtual
  touchpad gets no gesture handling: non-GNOME or non-libinput setups, X11 with
  the evdev driver, remote/nested sessions, and anything that only understands a
  mouse.

The page only streams raw touch points. Slot tracking, gesture recognition,
acceleration and key mapping all run in the daemon, as plain Python that has
unit tests.

## Install

```sh
sudo dnf install python3-websockets python3-evdev python3-qrcode
```

`openssl` (the CLI) generates the self-signed certificate. Python ≥ 3.10.
Tested with websockets 15.0.1 and python-evdev 1.9.3.

## uinput access without root

`/dev/uinput` is `root:root 0600` by default. Grant it to a dedicated group:

```sh
sudo groupadd --system uinput
sudo usermod -aG uinput "$USER"
sudo install -m 0644 udev/60-input-bridge-uinput.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --name-match=uinput      # re-applies the rule to the existing node
ls -l /dev/uinput                             # expect: crw-rw----. root uinput
```

Then log out and back in, or run `newgrp uinput` in the shell that runs the
daemon, so the new group takes effect. On Fedora `uinput` is a loadable module.
If `/dev/uinput` is missing, run `sudo modprobe uinput`, or load it at boot with
`echo uinput | sudo tee /etc/modules-load.d/uinput.conf`.

Security note: any process running as a member of `uinput` can create a virtual
keyboard and type into your session. That includes every process you run once
you join the group. To give access only to whoever is logged in at the seat,
without a group, replace the rule body with
`KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"`.
Keep the `60-` prefix: uaccess rules must sort before `73-seat-late.rules`.

Undo: `sudo rm /etc/udev/rules.d/60-input-bridge-uinput.rules && sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput && sudo gpasswd -d "$USER" uinput && sudo groupdel uinput`.

## Run

```sh
cd input-bridge
python3 -m inputbridge                    # touchpad mode, default-route interface's IPv4, port 8443
python3 -m inputbridge --mode mouse       # mouse mode (gestures recognized by the daemon)
python3 -m inputbridge --iface wlp1s0     # or pick the interface
python3 -m inputbridge --bind 100.67.57.127 --port 9443   # or an exact IP (e.g. Tailscale)
python3 -m inputbridge --dry-run -v       # log events, inject nothing (no evdev/uinput needed)
```

On start the daemon prints the URL (`https://IP:PORT/?t=TOKEN`), the token, the
certificate's SHA-256 fingerprint and a QR code of the URL. Scan the QR code with
the phone. Chrome warns about the self-signed certificate: tap *Advanced →
Proceed*. You can compare the fingerprint first via the lock icon → certificate.
Each IP keeps its certificate in `~/.config/input-bridge/` (the key is 0600), so
Chrome remembers the exception across restarts. The token is new on every run.

The default port 8443 is already open in Fedora Workstation's firewalld zone,
which allows 1025–65535/tcp.

Options: `--mode touchpad|mouse` (default touchpad), `--stats-json PATH`,
`--no-qr`, `-v`. Mouse mode only: `--sens` (pointer counts per CSS px, default
1.5), `--accel` (0 turns acceleration off), `--scroll` (high-res wheel units per
CSS px, default 4, where 120 = one wheel detent), `--no-natural`, `--no-pacing`.

The page holds a screen wake lock while it is visible, and the ⤢ button switches
to full screen. The phone's own edge-swipe back gesture still works at the screen
edges, so start a touch away from the edges.

## Touchpad mode (default)

The daemon recognizes no gestures here. It creates a virtual multitouch touchpad
and passes the raw fingers through. libinput then does tap-to-click, two-finger
scroll, pinch and 3/4-finger swipes, and GNOME's touchpad settings (Settings →
Mouse & Touchpad, which shows a Touchpad section while the phone is connected)
apply to it. Verified on GNOME/Wayland with a Pixel 10: tap, two-finger scroll,
pinch, 3- and 4-finger swipes, and the GNOME touchpad settings.

- **Device** `input-bridge touchpad`: MT protocol B with 5 slots (`ABS_MT_SLOT`, `ABS_MT_TRACKING_ID`, `ABS_MT_POSITION_X/Y`), `ABS_X/Y` single-touch emulation following the oldest contact, `BTN_TOUCH`, `BTN_TOOL_FINGER…QUINTTAP`, `BTN_LEFT`, and `INPUT_PROP_POINTER | INPUT_PROP_BUTTONPAD`.
- **Size.** The device is created when the page reports its touch area. One CSS px = 1 dp = 1/160 in, so a Pixel-class portrait page (412×915 dp) becomes a 65×145 mm pad, at 40 units/mm. The device is recreated only when the orientation changes (portrait ↔ landscape), and all slots are released first. Other size changes in the same orientation, such as full screen or browser toolbars, keep the device. Touches are normalized to the current touch area, so they rescale onto the existing ABS range.
- **Slots.** BTN_TOUCH and BTN_TOOL_* always follow the number of active slots in the same frame. A 6th finger waits without a slot. When a slot frees up, the lift frame is followed immediately by a second frame that gives the waiting finger the freed slot.
- **Page.** The page sends snapshots of every finger on the pad, normalized to 0..1. Finger down and lift go out immediately, so a quick tap is never lost; moves are sent at most once per animation frame. The daemon turns each snapshot into one or two `SYN_REPORT` frames (`inputbridge/touchpad.py`).
- **Release on disconnect.** On disconnect, blur, rotation or exit, every slot is lifted and BTN_TOUCH, the tool buttons and BTN_LEFT are released.
- **Not supported:** physical clicks. The phone has no pad button, so use tap-to-click, which GNOME enables by default (`gsettings get org.gnome.desktop.peripherals.touchpad tap-to-click`). Burst pacing is mouse-mode only. libinput timestamps events when the daemon writes them, so Wi-Fi bursts shorten the time between touch events.

### Verifying with libinput

With the phone connected in a real (non-dry-run) touchpad run:

```sh
sudo libinput list-devices | grep -A4 'input-bridge touchpad'     # note the Kernel: /dev/input/eventN line
sudo libinput debug-events --device /dev/input/eventN --enable-tap
```

`--enable-tap` is needed because debug-events uses libinput's defaults, not
GNOME's. Pinching shows `GESTURE_PINCH_BEGIN/UPDATE/END`, and 3- or 4-finger swipes
show `GESTURE_SWIPE_BEGIN/UPDATE/END`. 5-finger touches produce no gesture events,
because libinput's gestures go up to 4 fingers.

## Mouse mode (`--mode mouse`)

For hosts where a virtual touchpad gets no gesture handling (see the top of this
file). The daemon recognizes the gestures itself:

| gesture | result |
|---|---|
| one finger drag | pointer motion. 3 px dead zone, then velocity-based gain (capped at 4×) |
| tap | left click: down and up immediately on lift (two quick taps = double click, timed by the desktop) |
| long press (hold still ~300 ms), then move | small haptic tick when drag mode engages; left button held until you lift. Moving before 300 ms means plain pointer motion |
| two-finger tap | right click |
| three-finger tap | middle click |
| two-finger drag | scroll using REL_WHEEL_HI_RES/REL_HWHEEL_HI_RES (+ legacy detents), natural direction, locked to an axis when the motion is clearly vertical or horizontal |

Every click triggers `navigator.vibrate(12)`; drag mode engaging triggers `vibrate(8)`.

GNOME applies its own mouse acceleration (libinput "adaptive") on top of the
daemon's. If the pointer feels too fast, lower `--accel`, or make every mouse flat
with `gsettings set org.gnome.desktop.peripherals.mouse accel-profile flat`.


## Keyboard

The page listens for `keydown`/`keyup` and sends `KeyboardEvent.code`, which is
the physical key and does not depend on the layout, along with a modifier bitmask
(shift/ctrl/alt|altgraph/meta). The daemon maps the code to an evdev keycode
(`inputbridge/keymap.py`), so the laptop's own layout decides the character typed.
Autorepeat comes from the compositor, and the browser's repeat events are dropped.
If Android swallows a modifier's down or up event, the daemon notices from the
bitmask on the next key and presses or releases that modifier to match. Power,
Sleep and WakeUp are not forwarded on purpose. Android itself keeps some
combinations (e.g. Meta, Alt+Tab).

All held keys and buttons are released when the page is hidden, loses focus or
disconnects, and when the daemon exits.

## Latency

- **Ping at 20 Hz while the page is visible.** This measures RTT and also keeps the phone's Wi-Fi radio out of power save. Each ping carries the page's RTT for the previous one. The daemon logs `ws rtt` every 10 s (n ≈ 200, nearest-rank p50/p95/p99/max), plus a summary per session and for the whole run. The top-right corner shows the latest RTT and the p50/p95 of the last ~10 s.
- **Move coalescing.** The page sends at most one `touchmove` message per animation frame, with the latest position of each finger. Touch start and end messages flush any pending move first.
- **Burst pacing.** If Wi-Fi delays packets, moves arrive in a burst. Moves that arrive less than 4 ms apart are queued and played out over 16 ms, with the total distance kept exact. Any button or scroll event, or a finger landing or lifting, flushes the queue first. `--no-pacing` turns this off for A/B comparison.
- **Stats file.** `--stats-json PATH` writes the run's config, the overall and per-10 s RTT stats, every RTT sample, message counts and pacing counts. The file is rewritten atomically every 10 s and on exit.
- **Laptop Wi-Fi power save.** It adds 100+ ms spikes. Check it with `iw dev wlp1s0 get power_save` and turn it off for testing with `sudo iw dev wlp1s0 set power_save off`.

## Security

- Binds to one interface's IP, never `0.0.0.0` unless you pass `--bind 0.0.0.0` explicitly (a warning is logged).
- TLS via Python's `ssl` (TLS ≥ 1.2) with a self-signed P-256 cert for the bound IP.
- A 128-bit random token (`secrets.token_urlsafe(16)`) is required on both the page and the WebSocket, and it is compared with `hmac.compare_digest`. Requests without the token get a 403.
- `Host` must equal the bound `IP:PORT`, and the WebSocket `Origin` must equal the page's origin.
- One client at a time: a new connection replaces the old one. The WebSocket has no compression, and messages are capped at 4 KiB and validated before use.
- The page has a strict CSP (`default-src 'none'`, no external resources) and `Referrer-Policy: no-referrer`.

## Tests

```sh
cd input-bridge
python3 -m unittest discover -s tests -t . -v
```

- `tests/test_keymap.py`: every mapped name exists in `<linux/input-event-codes.h>` and in python-evdev; coverage of a full keyboard; modifier reconciliation.
- `tests/test_gestures.py`: immediate tap click, long-press drag (engage, tick, release, cancel by moving or by a second finger), double tap, right/middle tap, scroll direction and axis lock, pointer acceleration, hi-res wheel detents.
- `tests/test_pacing.py`: a steady stream passes through unchanged; a burst is spread over about 16 ms with the total distance exact; flushing and ordering; nearest-rank percentiles; the stats JSON.
- `tests/test_touchpad.py`: geometry from CSS size, lowest-free-slot assignment, no slot reuse within a frame, tracking IDs (including wrap-around), BTN_TOOL per finger count, overflow past 5 fingers, only changed axes emitted, single-touch emulation, exactly one SYN per frame, release-all, all names valid in evdev.
- `tests/test_server.py`: loopback TLS + WebSocket. Checks token, Origin and Host rejection, a tap → click, a key → modifier synthesis, release on disconnect, malformed input, and loopback RTT. It is skipped when python3-websockets is missing.
