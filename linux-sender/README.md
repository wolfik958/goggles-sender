# linux-sender

Linux (Fedora, GNOME Wayland, AMD iGPU) port of the eyepiece-pc H.264 screen
sender in `../third_party/eyepiece-pc` (AGPL-3.0-or-later; this port is
AGPL-3.0-or-later too). It captures the screen through the PipeWire screencast portal, encodes it
with ffmpeg `h264_vaapi`, and sends it to the Eyepiece receiver on
`127.0.0.1:42420`.

```
xdg-desktop-portal ScreenCast ─fd,node─▶ GStreamer pipewiresrc ─BGRx 1920x1080─▶ latest frame
   ─▶ 60 Hz frame clock (CFR) ─raw pipe─▶ ffmpeg: hwupload → scale_vaapi (NV12, BT.709) → h264_vaapi
   ─Annex-B─▶ annexb.AccessUnitSplitter ─▶ ep_protocol STREAM, then VIDEO per AU ─TCP_NODELAY─▶ :42420
```

`ep_protocol.py` and `annexb.py` are imported unchanged from
`third_party/eyepiece-pc` (see `_ref.py`); nothing there is copied or edited.

## Requirements

Everything was already installed on the dev machine, so nothing extra was
installed for this port:

- Python ≥ 3.10 with PyGObject (`python3-gobject`): Gio for the portal, Gst for capture
- GStreamer 1.x with `pipewiresrc` (`gstreamer1-plugin-pipewire`), `videoconvert`, `videoscale`; `timeoverlay` for the test source
- ffmpeg built with VAAPI (`h264_vaapi`, `scale_vaapi`) and ffprobe
- Mesa VAAPI driver (radeonsi) and read/write access to `/dev/dri/renderD128` (no root needed)

Tested on Fedora (kernel 7.3, GNOME Wayland), Mesa 26.2.7 radeonsi on a Renoir/Barcelo
iGPU, ffmpeg 9.0.2, GStreamer 1.28.9, Python 3.15.

## Run

```sh
cd linux-sender

# real screen -> receiver on 127.0.0.1:42420 (e.g. the goggles via `adb forward tcp:42420 tcp:42420`)
python3 sender.py

# first run: GNOME asks which monitor to share. The choice is remembered
# (restore token in ~/.local/state/goggles-sender/); to choose again:
python3 sender.py --pick-screen

# synthetic moving pattern, no portal
python3 sender.py --source test

# options
python3 sender.py --mbit 40 --keyframe-seconds 1 --frames 600 --stats-json lat.json --verbose
```

Stop with Ctrl-C. Every 3 s the sender prints frames sent, rate, Mbit/s,
keyframes, encode latency p50/p95, skipped clock ticks and receiver-acknowledged frames.

### Local test without goggles

```sh
# terminal 1: stand-in receiver; logs STREAM, every VIDEO (size, key flag, NAL types), summary
python3 test_receiver.py --out /tmp/rx.h264           # add --quiet to log only keyframes
# terminal 2
python3 sender.py --source test --frames 600          # or without --source for the real screen
# then check the stream
python3 validate_stream.py /tmp/rx.h264
```

## Stream constraints

These match the reference sender's `_encoder_args()`. They are set in
`encoder.py` and verified by `validate_stream.py`:

| Constraint | How |
|---|---|
| exactly 1920x1080 | videoscale (letterbox, passthrough on a 1080p monitor) + `scale_vaapi=w=1920:h=1080`; SPS 120x68 MBs, crop 8 |
| 60 fps CFR | 60 Hz frame clock re-sends the latest frame (GNOME sends only on damage) + `-r 60 -fps_mode cfr`; VUI `fixed_frame_rate_flag=1` |
| refs = 1, no B-frames | `-bf 0 -refs 1`; SPS `max_num_ref_frames=1`, `max_num_reorder_frames=0`, POC type 2 |
| single slice | `-slices 1` |
| AUD on every picture | `-aud 1` |
| ~1 s IDR GOP | `-g 60 -idr_interval 0 -force_key_frames expr:not(mod(n,60))`; every IDR AU = AUD, SPS, PPS, IDR |
| CBR | `-rc_mode CBR -b:v 40M -maxrate 40M -bufsize 2 frames` (reference formula) |
| High@5.1 | as the reference |
| Annex-B | `-f h264 pipe:1`, `-flush_packets 1` |
| low latency | `-async_depth 1`, `-sei 0` |
| colour | BGRx→NV12 on the GPU as BT.709 limited range, signalled in the VUI |

The Renoir VCN encoder itself reports `supported references: 1 / 0`, so it
cannot produce B-frames or more than one reference even if asked.

CBR is held with filler-data NALs (type 12) at the end of the access unit,
after the slice. On an idle desktop most of the 40 Mbit/s is filler. This is
legal H.264 and decoders skip it.

## Validation

| Check | Result |
|---|---|
| `python3 run_selftest.py` (the reference `selftest.py`, unchanged) | **7/7 PASS**: STREAM first, 1920x1080 h264 @ 60, all frames arrived, keyframes present, key flag == IDR, decodes as 1920x1080, no B-frames |
| `validate_stream.py` on test-source stream (1200 AUs) | **PASS** |
| `validate_stream.py` on real PipeWire screen stream (600 AUs) | **PASS** |
| `test_receiver.py` summaries | STREAM first, 0 key-flag mismatches, 0 AUs without AUD, IDR gap always 60 |
| validator negative controls | stream without `-aud`: 8 failures; 4 slices / 30-frame GOP / level 4.2: 6 failures |

`run_selftest.py` is needed because `selftest.py` imports `eyepiece_pc`, and
the Windows sender cannot be imported here: it needs an `orchestrator/_paths`
module that isn't in the reference drop. The wrapper puts a small stand-in
`eyepiece_pc` module (backed by `sender.run`) into `sys.modules`, then runs
`selftest.py` as written. It passes `--fps 60` because the reference's default
of 100 is its NVENC rate. `selftest.py` writes its capture to
`third_party/work/selftest.h264`.

What `validate_stream.py` checks, using `trace_headers` plus ffprobe:

- every AU starts with exactly one AUD
- one slice per picture, starting at MB 0
- no B slices
- `max_num_ref_frames=1`, a PPS default of 1 L0 ref, and no override
- no reordering
- every IDR carries SPS and PPS, and IDRs come exactly every `--gop` frames
- High profile, level 5.1, 1920x1080, a 60 fps VUI, and BT.709 limited range
- the AU count matches between annexb, trace_headers and decoded frames

It groups NALs by AUD rather than by ffmpeg's raw-h264 parser packets, because
that parser wrongly merges an AU into the previous one after a filler NAL. It
also strips filler before tracing, since trace_headers logs every filler byte.
Two ffprobe fields are deliberately not checked:

- `r_frame_rate` reads `120/1` for raw H.264. This is the VUI tick rate; the real rate, time_scale / 2·num_units_in_tick, is checked as 60.
- `pict_type` reads `?` because this Fedora ffmpeg decodes H.264 with libopenh264.

## Measured latency

Measured per frame by `sender.py`. Frame *k* written to the encoder is AU *k*
out: there is an AUD on every picture and no reordering. Numbers are in ms, at
1920x1080, 60 fps, 40 Mbit/s CBR, on a Ryzen Renoir/Barcelo iGPU.

| Stage | test source, 1200 frames<br>p50 / p95 / p99 | real screen (PipeWire), 600 frames<br>p50 / p95 / p99 |
|---|---|---|
| pipe write: 8 MB BGRx frame into ffmpeg stdin | 6.1 / 10.3 / 11.8 | 5.6 / 7.6 / 10.6 |
| **encode**: last input byte → first byte of the AU on stdout (upload + NV12 convert + encode + mux) | **13.9 / 17.2 / 18.6** | **12.4 / 14.8 / 16.4** |
| frame in → AU out: first input byte → first AU byte | 19.7 / 25.8 / 27.6 | 18.1 / 21.0 / 23.2 |
| frame in → VIDEO message sent on the socket | 37.5 / 42.0 / 44.3 | 35.3 / 38.2 / 40.5 |

Notes:

- Encode latency is **bimodal across runs**: p50 is about 10–11 ms in some runs and about 14–15 ms in others, with identical settings (seven test-source runs of 300–600 frames). It is most likely the iGPU's power-state clocking; that wasn't checked further because doing so needs root.
- In throughput mode, upload + convert + encode costs only ~3.2 ms/frame. The rest of the latency is clocking and ffmpeg's pipeline hand-offs.
- Variants measured with no gain: VBR, `-quality 0`, `-thread_queue_size 1`, and no `-fflags nobuffer`. `-async_depth 2` (+5 ms) and `-quality 7` (+5 ms) were worse.
- The ~17 ms between "AU out" and "sent" is one frame period. `annexb.AccessUnitSplitter`, used unchanged as required, can only emit AU *k* when the AUD of AU *k+1* arrives. The reference sender has the same delay. Removing it would need a framed encoder output (e.g. a container with packet sizes) or a splitter change.
- The max values (0.4–0.5 s) come from frame 0 only: ffmpeg reads nothing while VAAPI initialises. The 60 Hz clock restarts after that first frame, so it doesn't cause skipped ticks.
- `capture_age` in `--stats-json` is how old the captured frame was when the clock sent it. On a static screen this is the time since the last screen change, not a latency.
- These timings come from the local test receiver; they include no USB/adb or goggles decode time.

## Files

| File | Purpose |
|---|---|
| `sender.py` | main: portal, capture, 60 Hz clock, ffmpeg, AU split, EP framing, stats |
| `portal.py` | ScreenCast portal over Gio D-Bus (monitor, embedded cursor, persistent restore token) |
| `capture.py` | GStreamer pipewiresrc / videotestsrc → latest BGRx 1920x1080 frame |
| `encoder.py` | ffmpeg h264_vaapi command line |
| `test_receiver.py` | stand-in receiver on :42420; logs type, size, key flag and NALs; can save the stream |
| `validate_stream.py` | trace_headers + ffprobe stream checks |
| `run_selftest.py` | runs the unchanged reference `selftest.py` against this sender |
| `_ref.py` | imports `ep_protocol` / `annexb` from `third_party/eyepiece-pc` |

## Not ported

- Head-pose forwarding to opentrack and `--headtrack`. Incoming POSE / FRAME / INFO / LOG messages are read and counted but not forwarded.
- The reference's encoder fallback chain (NVENC / AMF / QSV / x264), its "blind" detection and its auto-restart. This port uses only `h264_vaapi` and exits when capture or the connection ends.
- The reference defaults to 100 fps on GPU encoders. This port is fixed to 60 fps CFR as specified (`--fps` exists, but 60 is the tested value).

## Credits

`third_party/eyepiece-pc` is the eyepiece-pc sender from
[github.com/AndriiShramko/shramko-goggles-link](https://github.com/AndriiShramko/shramko-goggles-link)
at commit `25d4814` (tag `v1.2.0`), licensed under AGPL-3.0-or-later. It is used
unchanged. Its upstream license file is kept next to it as
`third_party/LICENSE`, matching the upstream layout (`LICENSE` beside
`eyepiece-pc/`).
