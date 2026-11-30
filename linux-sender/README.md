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

# send the encoder's CBR filler NALs too (stripped by default)
python3 sender.py --keep-filler

# settings picked on the real goggles: --fps 100 --rc cqp --qp 22 --keyframe-seconds 3
# (explicit options still override, e.g. --preset goggles --qp 24)
python3 sender.py --preset goggles

# latency options (off by default; see "Latency options")
python3 sender.py --preset goggles --framing nut                    # send each AU as soon as it is complete
python3 sender.py --preset goggles --framing nut --send-on-capture  # also encode new frames on arrival

# rate control (see "IDR pulse and rate-control knobs"; defaults unchanged)
python3 sender.py --vbv-frames 20                 # CBR with a 20-frame VBV
python3 sender.py --rc vbr                        # VBR, target/peak --mbit
python3 sender.py --rc cqp --qp 24                # fixed QP, no bitrate cap
```

Stop with Ctrl-C. Every 3 s the sender prints frames sent, rate, Mbit/s,
keyframes, the size of each IDR sent in those 3 s and the mean P-frame size (KB,
as sent), encode latency p50/p95, skipped clock ticks and receiver-acknowledged
frames. The p50/p95 there cover the last 10 s. The end-of-run summary adds the
max AU size and IDR/P means and maxima (`max_au_kb` etc. in `--stats-json`).

Per-frame timing memory is bounded: the live stats keep only the last 10 s
of samples (`deque(maxlen=fps*10)`). The full per-frame history for the whole
run is kept only with `--stats-json`, which writes the summary of all frames.
Without it, the end-of-run summary covers the last 10 s
(`latency_scope` in the result says which).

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
| CBR (default) | `-rc_mode CBR -b:v 40M -maxrate 40M -bufsize 2 frames` (reference formula); `--rc`, `--qp`, `--vbv-frames` change it, see below |
| High@5.1 | as the reference |
| Annex-B | `-f h264 pipe:1`, `-flush_packets 1` |
| low latency | `-async_depth 1`, `-sei 0` |
| colour | BGRx→NV12 on the GPU as BT.709 limited range, signalled in the VUI |

The Renoir VCN encoder itself reports `supported references: 1 / 0`, so it
cannot produce B-frames or more than one reference even if asked.

CBR is held with filler-data NALs (type 12) at the end of the access unit,
after the slice. On an idle desktop most of the 40 Mbit/s is filler. The
sender strips them from each AU before `ep.video_msg()` (default; `--keep-filler`
sends them). Every other NAL is kept byte for byte and in order, so the AUD
stays first. Stripping costs ~0.06 ms per AU. Decoders skip filler anyway, so
the picture is unchanged. The only thing lost is strict CBR HRD conformance
of the sent stream, which the receiver does not check.

| Idle real screen, 1200 frames, 40 Mbit/s CBR | Mbit/s on the socket |
|---|---|
| filler kept (committed code, before this change) | 39.3 |
| filler stripped (default now) | **7.4** (31.9 Mbit/s of filler dropped) |

Both runs had similar screen activity (262 and 248 captured frames of 1200).
A busy picture needs few filler bytes: on the moving test pattern only
0.23 Mbit/s was filler.

## IDR pulse and rate-control knobs

On the goggles at 100 fps the picture visibly "pulses" once per GOP. With
`--keyframe-seconds 5` the pulse comes every 5 s, so it follows the IDR.

The likely cause is the VBV. It is 2 frames at the target rate, so at
40 Mbit/s and 100 fps it is 100 KB, and no picture can be bigger than that. An
IDR codes the whole picture without references, so it needs several times
more bits than a P-frame. Capped at ~100 KB, it gets a coarse QP and looks soft,
and the following P-frames then spend bits sharpening it back up. The result is
a blur-then-sharpen cycle every IDR.

The knobs are listed below. None changes the default stream (CBR, VBV 2 frames,
IDR every 1 s, 40 Mbit/s). Pick values from measurements on the goggles.

| Option | Effect on the pulse | Cost |
|---|---|---|
| `--vbv-frames N` (default 2) | IDR may use up to N frames' worth of bits: 100 KB × N/2 at 40 Mbit/s, 100 fps | a big IDR takes longer to send, so there's a latency spike at each IDR |
| `--keyframe-seconds N` (default 1) | pulse every N s instead of every second | slower recovery after a lost or corrupt frame, and a decoder that joins late waits up to N s |
| `--mbit N` (default 40) | raises the VBV cap (it scales with the bitrate) and every frame's budget | more bandwidth over USB/adb |
| `--rc vbr` | target and peak `--mbit`, same VBV; no filler padding | IDR size is still capped by the VBV, so combine it with `--vbv-frames` |
| `--rc cqp --qp N` | the same QP for IDR and P-frames, so the IDR is as sharp as the rest | no bitrate cap: frame sizes and Mbit/s follow the content, and `--mbit` and `--vbv-frames` do not apply |

The rc modes come from the driver. radeonsi on this Renoir iGPU supports CQP,
CBR and VBR for H.264. ICQ, QVBR and AVBR are rejected. For non-default `--rc`
values the sender runs a one-frame probe encode first (~0.3 s). If the driver
lacks the mode, the sender exits with the driver's list of supported modes,
instead of failing mid-stream. `--qp` is required with `--rc cqp` (1..51; lower
means sharper and bigger) and rejected otherwise.

All the stream constraints above hold in every mode: AUD on every picture,
refs=1, no B-frames, single slice, fixed IDR GOP. Only the rate-control options
change. Each was checked with `validate_stream.py`. The test-source captures are
400 frames at 100 fps with IDR every 1 s, sent to `test_receiver.py`. Sizes are
as sent, with filler stripped. The moving test pattern makes every P-frame big,
so on a real desktop the gap between IDR and P sizes is much larger:

| Capture | validate_stream | IDR mean / max KB | P mean KB | max AU KB | Mbit/s |
|---|---|---|---|---|---|
| default (CBR, VBV 2 = 100 KB) | PASS | 67 / 80 | 48 | 103 | 33 |
| `--vbv-frames 20` (VBV 1000 KB) | PASS | 104 / 166 | 49 | 166 | 36 |
| `--rc vbr` | PASS | 72 / 75 | 48 | 86 | 34 |
| `--rc cqp --qp 24` | PASS | 108 / 110 | 70 | 110 | 49 |

## Validation

| Check | Result |
|---|---|
| `python3 run_selftest.py` (the reference `selftest.py`, unchanged) | **7/7 PASS**: STREAM first, 1920x1080 h264 @ 60, all frames arrived, keyframes present, key flag == IDR, decodes as 1920x1080, no B-frames |
| `validate_stream.py` on test-source stream, filler stripped (1200 AUs) | **PASS**, 0 AUs with filler |
| `validate_stream.py` on real PipeWire screen stream, filler stripped (1200 AUs) | **PASS**, 0 AUs with filler |
| `validate_stream.py` on test-source stream, `--keep-filler` (600 AUs) | **PASS**, 66 AUs with filler, all at the AU end |
| `validate_stream.py` on `selftest.h264` (300 AUs) | **PASS** |
| `validate_stream.py --gop 100 --fps 100` on 100 fps test-source streams (400 AUs each): default, `--vbv-frames 20`, `--rc vbr`, `--rc cqp --qp 24` | **PASS** ×4 |
| `test_receiver.py` summaries (all runs above + 10 min run) | STREAM first, 0 key-flag mismatches, 0 AUs without AUD, IDR gap always 60 |
| 10 min test-source run (36000 frames) | 36000/36000 sent and received, 600 IDR, sender RSS flat (see Memory) |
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

| Stage | test source, 1200 frames<br>p50 / p95 / p99 | real screen (PipeWire), 1200 frames<br>p50 / p95 / p99 |
|---|---|---|
| pipe write: 8 MB BGRx frame into ffmpeg stdin | 7.2 / 8.9 / 10.5 | 5.3 / 7.1 / 9.0 |
| **encode**: last input byte → first byte of the AU on stdout (upload + NV12 convert + encode + mux) | **11.9 / 15.6 / 17.9** | **10.8 / 13.6 / 15.3** |
| frame in → AU out: first input byte → first AU byte | 19.5 / 23.7 / 24.6 | 16.6 / 20.0 / 21.6 |
| frame in → VIDEO message sent on the socket (filler stripped) | 36.6 / 41.7 / 44.0 | 34.1 / 37.2 / 39.1 |

Notes:

- Encode latency is **bimodal across runs**: p50 is about 10–11 ms in some runs and about 14–15 ms in others, with identical settings (seven test-source runs of 300–600 frames). It is most likely the iGPU's power-state clocking; that wasn't checked further because doing so needs root.
- In throughput mode, upload + convert + encode costs only ~3.2 ms/frame. The rest of the latency is clocking and ffmpeg's pipeline hand-offs.
- Variants measured with no gain: VBR, `-quality 0`, `-thread_queue_size 1`, and no `-fflags nobuffer`. `-async_depth 2` (+5 ms) and `-quality 7` (+5 ms) were worse.
- The ~17 ms between "AU out" and "sent" is one frame period. `annexb.AccessUnitSplitter`, used unchanged as required, can only emit AU *k* when the AUD of AU *k+1* arrives. The reference sender has the same delay. Removing it would need a framed encoder output (e.g. a container with packet sizes) or a splitter change.
- The max values (0.4–0.5 s) come from frame 0 only: ffmpeg reads nothing while VAAPI initialises. The 60 Hz clock restarts after that first frame, so it doesn't cause skipped ticks.
- `capture_age` in `--stats-json` is how old the captured frame was when the clock sent it. On a static screen this is the time since the last screen change, not a latency.
- These timings come from the local test receiver; they include no USB/adb or goggles decode time.

## Latency options

Both are off by default, so they can be A/B tested on the goggles. The wire
protocol is the same.

- `--framing nut`: ffmpeg writes NUT instead of raw Annex-B. With raw Annex-B
  an AU only counts as complete when the next AU's AUD arrives, about one frame
  later. NUT frames carry their size, so each AU is sent as soon as its last byte
  is read. `nut.py` is a small incremental NUT reader. ffmpeg stores the encoder's
  packets unchanged, so the payload is byte-identical to the Annex-B AU
  (`test_nut.py` checks this through one encode muxed both ways with `tee`).
- `--send-on-capture`: each new captured frame is encoded as soon as it
  arrives, instead of on the next clock tick. The clock only re-sends the last
  frame to fill gaps. A token bucket (rate `--fps`, at most 2 held) keeps the
  average at or below `--fps`. Fills need a full bucket, so a new frame right
  after a fill is never delayed. A static screen still streams at `--fps`.

Measured with `--preset goggles` on the test source, 1500 frames per run, 2 runs
each, sent to `test_receiver.py`; numbers are ms, p50 / p95 (mean of the two runs).
`fresh_capture_to_sent` counts only frames sent for the first time: it runs from
the captured frame's arrival to the VIDEO message on the socket.

| Option | frame_in_to_sent | fresh_capture_to_sent (100 Hz source) | fresh_capture_to_sent (60 Hz source) |
|---|---|---|---|
| current (Annex-B, clock grid) | 26.8 / 29.7 | 29.7 / 35.2 | 29.7 / 37.8 |
| `--framing nut` | 16.5 / 19.7 | 18.6 / 25.2 | 21.0 / 27.6 |
| `--send-on-capture` | 27.0 / 30.3 | 28.7 / 33.8 | 30.8 / 37.9 |
| `--framing nut --send-on-capture` | 16.6 / 19.2 | 17.1 / 22.9 | 18.8 / 24.3 |

All four kinds of stream pass `validate_stream.py`. The 60 Hz source
reproduces a 60 Hz monitor feeding a 100 fps stream. The remaining ~17 ms is
roughly 6–7 ms writing the 8 MB BGRx frame into ffmpeg's stdin plus ~10 ms
upload, convert and encode.

`h264vui.py` (with `test_h264vui.py`) sets VUI colour signalling in an SPS,
byte-identical to ffmpeg's `h264_metadata` filter. It is for an encoder that does
not write it (vah264enc), and is not used by the ffmpeg path.

## Memory

A 10 min test-source run (`--frames 36000`, no `--stats-json`) next to the
committed code from before the change, sampling the sender's RSS every second:

| | RSS, first minute (10–70 s)<br>median [min–max] | RSS, last minute (540–600 s)<br>median [min–max] |
|---|---|---|
| bounded timing (this version) | 97.4 MB [76.8–105.4] | **97.9 MB** [82.2–106.5] |
| per-frame lists (before) | 99.1 MB [78.5–107.9] | 114.2 MB [90.8–124.6] |

RSS jumps in ~8 MB steps (one BGRx frame in flight between GStreamer, the
copy and the clock), so medians are compared. Measured directly with
tracemalloc after 36000 frames, the timing data is:

- **0.10 MB** with the bounded deques
- 5.9 MB with `--stats-json`, which keeps the full history by design
- 7.1 MB with the old per-frame lists, growing by ~42 MB per hour

The 3 s stats line sorts only the 600-sample window: 0.02 ms per call. The
final full summary over 36000 frames takes 4.6 ms. The two runs shared the GPU,
which caused 3 and 38 skipped clock ticks, so their latencies are not quoted
here.

## Files

| File | Purpose |
|---|---|
| `sender.py` | main: portal, capture, 60 Hz clock, ffmpeg, AU split, filler strip, EP framing, bounded stats |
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
