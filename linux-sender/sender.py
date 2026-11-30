#!/usr/bin/env python3
"""goggles-sender (Linux): GNOME Wayland screen -> h264_vaapi -> Eyepiece protocol.

    PipeWire screencast portal -> GStreamer (BGRx 1920x1080, latest frame)
      -> 60 Hz frame clock (CFR: re-sends the last frame when the screen is idle)
      -> ffmpeg h264_vaapi (GPU NV12 convert + encode, Annex-B on stdout)
      -> annexb.AccessUnitSplitter -> ep_protocol STREAM, then VIDEO per AU
      -> TCP 127.0.0.1:42420 with TCP_NODELAY

Usage:
    python3 sender.py                    # real screen (portal dialog on first run)
    python3 sender.py --source test      # synthetic moving pattern, no portal
    python3 sender.py --source test --frames 600 --stats-json lat.json

Port of third_party/eyepiece-pc/eyepiece_pc.py (AGPL-3.0-or-later).
"""
import argparse
import fcntl
import json
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque

import _ref  # noqa: F401  (puts the reference modules on sys.path)
import ep_protocol as ep
from annexb import AccessUnitSplitter, is_idr

import encoder
from nut import NutDemuxer

WIDTH, HEIGHT = encoder.WIDTH, encoder.HEIGHT
F_SETPIPE_SZ = 1031
AUD_START = b'\x00\x00\x01\x09'      # also matches the tail of a 4-byte start code
START_CODE = re.compile(rb'\x00\x00\x00\x01|\x00\x00\x01')
FILLER_START = b'\x00\x01\x0c'       # start code tail + filler NAL header (ref_idc 0, type 12)
NAL_FILLER = 12
LIVE_WINDOW_S = 10                   # seconds of samples behind the live 3 s stats line


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def _grow_pipe(f, size=1 << 20):
    try:
        fcntl.fcntl(f.fileno(), F_SETPIPE_SZ, size)
    except OSError:
        pass


class FrameClock(threading.Thread):
    """Write the latest captured frame into ffmpeg's stdin at exactly `fps`.

    The encoder input is thereby CFR no matter how often the screen changes.
    Ticks that cannot be served in time (encoder back-pressure) are skipped and
    counted; the output stream stays CFR because ffmpeg numbers frames itself.
    """

    def __init__(self, capture, stdin, fps, frames, timing, on_capture=False):
        super().__init__(daemon=True, name='frame-clock')
        self.capture, self.stdin, self.fps, self.frames = capture, stdin, fps, frames
        self.timing = timing            # Timing: per-frame records go to timing.written
        self.on_capture = on_capture
        self.stop_evt = threading.Event()
        self.skipped = 0
        self.written = 0
        self.fills = 0                  # --send-on-capture: re-sent frames
        self.error = None
        self._last_frame_t = None

    def _write(self, frame, frame_t, tick):
        t0 = time.monotonic()
        mv = memoryview(frame)
        while mv:
            n = self.stdin.write(mv)
            mv = mv[n:]
        t1 = time.monotonic()
        fresh = frame_t != self._last_frame_t
        self._last_frame_t = frame_t
        self.timing.written.append((self.written, tick, t0, t1, t0 - frame_t, fresh))
        self.written += 1
        return t0, t1, fresh

    def run(self):
        try:
            if self.on_capture:
                self._run_on_capture()
            else:
                self._run_grid()
        except (BrokenPipeError, OSError) as e:
            if not self.stop_evt.is_set():
                self.error = 'encoder input closed: %s' % e
        finally:
            try:
                self.stdin.close()
            except OSError:
                pass

    def _run_on_capture(self):
        """Encode each new captured frame the moment it arrives; re-send the
        last frame only to fill gaps.

        Pacing is a token bucket: fps tokens/s, at most 2 held, 1 per frame,
        so the average never exceeds fps. A new frame goes out as soon as a
        token is free (waits only if the screen updates faster than fps). A
        fill goes out after one period without a write, and only with a full
        bucket, so a new frame right after a fill still finds a token. Static
        screen: exactly fps; e.g. a 60 Hz screen at --fps 100: ~90 frames/s,
        new frames never delayed."""
        period = 1.0 / self.fps
        cap = self.capture
        tokens, refilled = 2.0, time.monotonic()
        last_write = None
        seen = -1                                   # frames_in of the last written frame
        while not self.stop_evt.is_set():
            if self.frames and self.written >= self.frames:
                break
            with cap.cond:
                while True:
                    if cap.error:
                        self.error = cap.error
                        return
                    if self.stop_evt.is_set():
                        return
                    now = time.monotonic()
                    tokens = min(2.0, tokens + (now - refilled) * self.fps)
                    refilled = now
                    new = cap.frames_in != seen
                    if new and tokens >= 1.0:
                        break
                    if not new and last_write is not None and now - last_write >= period and tokens >= 2.0:
                        break
                    if new:
                        wait = (1.0 - tokens) * period
                    else:
                        fill_at = max((last_write or now) + period, now + (2.0 - tokens) * period)
                        wait = fill_at - now
                    cap.cond.wait(min(max(wait, 0.0005), period))
                frame, frame_t, seen_now = cap.frame, cap.frame_t, cap.frames_in
            tokens -= 1.0
            t0, _t1, fresh = self._write(frame, frame_t, time.monotonic())
            if not fresh:
                self.fills += 1
            last_write = t0
            seen = seen_now

    def _run_grid(self):
        """Default: write the latest frame on a fixed fps grid."""
        period = 1.0 / self.fps
        nxt = time.monotonic()
        while not self.stop_evt.is_set():
            if self.frames and self.written >= self.frames:
                break
            now = time.monotonic()
            if now < nxt:
                time.sleep(nxt - now)
            if self.capture.error:
                self.error = self.capture.error
                break
            frame, frame_t = self.capture.latest()
            _t0, t1, _fresh = self._write(frame, frame_t, nxt)
            if self.written == 1:
                # ffmpeg reads nothing until VAAPI is initialised (~0.3 s);
                # start the grid once it has taken the first frame
                nxt = t1
            nxt += period
            late = time.monotonic() - nxt
            if late > period:                      # fell behind: drop whole ticks
                k = int(late / period)
                self.skipped += k
                nxt += k * period


def socket_reader(sock, stats, stop, quiet):
    rd = ep.Reader()
    sock.settimeout(0.5)
    while not stop.is_set():
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not data:
            break
        for mtype, _flags, payload in rd.feed(data):
            if mtype == ep.EP_FRAME:
                fr = ep.parse_frame(payload)
                stats['shown'] += 1
                stats['dropped'] = fr['dropped']
                stats['decode_us'] = fr['decode_us']
            elif mtype == ep.EP_INFO:
                stats['info'] = ep.parse_info(payload)
                if not quiet:
                    log('receiver info:', stats['info'])
            elif mtype == ep.EP_POSE:
                stats['pose'] = ep.parse_pose(payload)
            elif mtype == ep.EP_LOG and not quiet:
                log('[goggles]', payload.decode('utf-8', 'replace').rstrip())
    stats['lost'] = True
    stop.set()


def strip_filler(au):
    """Drop CBR filler NALs (type 12) from an Annex-B access unit.

    Every other NAL is kept byte for byte and in order, so the AUD stays first.
    Returns (au, filler_bytes_removed)."""
    if FILLER_START not in au:
        return au, 0
    ms = list(START_CODE.finditer(au))
    keep = [au[:ms[0].start()]] if ms and ms[0].start() else []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(au)
        if m.end() < len(au) and au[m.end()] & 0x1F == NAL_FILLER:
            continue
        keep.append(au[m.start():end])
    out = b''.join(keep)
    return out, len(au) - len(out)


METRICS = (
    'pipe_write_ms',            # 8 MB BGRx frame into ffmpeg's stdin
    'encode_ms',                # last input byte written -> first AU byte out
    'frame_in_to_au_out_ms',    # first input byte -> first AU byte out
    'frame_in_to_sent_ms',      # first input byte -> VIDEO msg on the socket
    'capture_age_ms',           # how old the captured frame was at its tick
    'capture_to_sent_ms',       # captured frame arrived -> VIDEO msg on the socket
    'fresh_capture_to_sent_ms',  # same, only frames sent for the first time (new screen content)
)


class Timing:
    """Per-frame latency samples with bounded memory.

    Frame k of the input is AU k of the output (AUD on every picture, no
    B-frames, so no reordering). The frame clock appends (k, tick, write_start,
    write_end, age) to `written`; the reader thread records the first byte of
    each AU in `first_byte` (records also carry `fresh`: first time this
    captured frame is sent). When AU k is sent, both are popped and turned into
    one sample per metric, so the raw queues only hold the few frames in flight.

    `live` keeps the last `window` samples per metric for the 3 s stats line.
    `full` keeps every sample, and exists only when keep_full (--stats-json).
    """

    def __init__(self, window, keep_full):
        self.written = deque(maxlen=window)       # clock thread -> reader thread
        self.first_byte = deque(maxlen=window)    # (au index, t)
        self.n_first_byte = 0
        self.live = {m: deque(maxlen=window) for m in METRICS}
        self.full = {m: [] for m in METRICS} if keep_full else None

    def mark_first_byte(self, t):
        self.first_byte.append((self.n_first_byte, t))
        self.n_first_byte += 1

    @staticmethod
    def _take(q, k):
        while q and q[0][0] < k:
            q.popleft()
        return q.popleft() if q and q[0][0] == k else None

    def frame(self, k):
        """Pop the clock record of frame k, or None if it is missing."""
        return self._take(self.written, k)

    def sent(self, k, rec, t_sent):
        """Record the samples of AU k (rec = its clock record) sent at t_sent."""
        fb = self._take(self.first_byte, k)
        if rec is None:
            return
        _, _tick, ws, we, age, fresh = rec
        vals = {'pipe_write_ms': (we - ws) * 1e3, 'frame_in_to_sent_ms': (t_sent - ws) * 1e3,
                'capture_age_ms': age * 1e3, 'capture_to_sent_ms': (t_sent - ws + age) * 1e3}
        if fresh:
            vals['fresh_capture_to_sent_ms'] = vals['capture_to_sent_ms']
        if fb is not None:
            vals['encode_ms'] = (fb[1] - we) * 1e3
            vals['frame_in_to_au_out_ms'] = (fb[1] - ws) * 1e3
        for m, v in vals.items():
            self.live[m].append(v)
            if self.full is not None:
                self.full[m].append(v)


def summarize(xs):
    """n / mean / p50 / p95 / p99 / max in ms; one sort per metric."""
    xs = sorted(xs)
    n = len(xs)
    if not n:
        nan = float('nan')
        return dict(n=0, mean=None, p50=nan, p95=nan, p99=nan, max=None)

    def pct(p):
        return round(xs[min(n - 1, int(round(p / 100 * (n - 1))))], 2)
    return dict(n=n, mean=round(sum(xs) / n, 2), p50=pct(50), p95=pct(95), p99=pct(99), max=round(xs[-1], 2))


def latency_summary(samples, metrics=METRICS):
    """samples: Timing.live (last LIVE_WINDOW_S seconds) or Timing.full."""
    return {m: summarize(samples[m]) for m in metrics}


def check_rc(ffmpeg, device, fps, mbit, rc, qp, vbv_frames):
    """Validate the rate-control options; returns a description for the log.

    Non-default modes are probed with a one-frame encode first, so a mode the
    driver lacks fails here with its list of supported modes, not mid-stream."""
    if rc not in encoder.RC_MODES:
        raise SystemExit('--rc must be one of: %s' % ', '.join(encoder.RC_MODES))
    if rc == 'cqp':
        if qp is None:
            raise SystemExit('--rc cqp needs --qp N (1..51; lower = higher quality, bigger frames)')
        if not 1 <= qp <= 51:
            raise SystemExit('--qp must be 1..51')
        if vbv_frames is not None:
            log('note: --vbv-frames has no effect with --rc cqp')
    elif qp is not None:
        raise SystemExit('--qp only applies to --rc cqp')
    if vbv_frames is not None and vbv_frames < 1:
        raise SystemExit('--vbv-frames must be >= 1')
    if rc != encoder.DEFAULT_RC:
        why = encoder.probe_rc(ffmpeg, device, rc, qp)
        if why:
            raise SystemExit('--rc %s is not usable with h264_vaapi on %s: %s' % (rc, device, why))
    if rc == 'cqp':
        return 'CQP qp %d (no bitrate cap)' % qp
    v = vbv_frames or encoder.DEFAULT_VBV_FRAMES
    return '%d Mbit/s %s, VBV %d frames = %.0f KB' % (mbit, rc.upper(), v, encoder.vbv_bits(fps, mbit, v) / 8000)


class AUSizes:
    """Sizes of the AUs as sent (after filler stripping, unless --keep-filler).

    The 3 s line shows every IDR in the interval and the mean P-frame size;
    the run totals give the max AU and the IDR / P means."""

    def __init__(self):
        self.interval_idr, self.interval_p_bytes, self.interval_p_n = [], 0, 0
        self.max_au = self.max_idr = self.max_p = 0
        self.idr_bytes = self.idr_n = self.p_bytes = self.p_n = 0

    def add(self, size, key):
        self.max_au = max(self.max_au, size)
        if key:
            self.interval_idr.append(size)
            self.max_idr = max(self.max_idr, size)
            self.idr_bytes += size
            self.idr_n += 1
        else:
            self.interval_p_bytes += size
            self.interval_p_n += 1
            self.max_p = max(self.max_p, size)
            self.p_bytes += size
            self.p_n += 1

    def interval_line(self):
        idr = ' '.join('%.0f' % (b / 1000) for b in self.interval_idr) or '-'
        p = '%.1f' % (self.interval_p_bytes / self.interval_p_n / 1000) if self.interval_p_n else '-'
        self.interval_idr, self.interval_p_bytes, self.interval_p_n = [], 0, 0
        return 'IDR KB %s | P avg %s KB' % (idr, p)

    def summary(self):
        kb = lambda b: round(b / 1000, 1)
        return dict(max_au_kb=kb(self.max_au), max_idr_kb=kb(self.max_idr), max_p_kb=kb(self.max_p),
                    mean_idr_kb=kb(self.idr_bytes / self.idr_n) if self.idr_n else None,
                    mean_p_kb=kb(self.p_bytes / self.p_n) if self.p_n else None)


def run(args):
    """Stream until --frames are sent or Ctrl-C. Returns a stats dict (selftest API)."""
    fps = getattr(args, 'fps', 0) or 60
    mbit = getattr(args, 'mbit', 40)
    keyframe_s = getattr(args, 'keyframe_seconds', 1)
    frames = getattr(args, 'frames', 0)
    quiet = getattr(args, 'quiet', False)
    keep_filler = getattr(args, 'keep_filler', False)
    stats_path = getattr(args, 'stats_json', None)
    rc = getattr(args, 'rc', None) or encoder.DEFAULT_RC
    qp = getattr(args, 'qp', None)
    vbv_frames = getattr(args, 'vbv_frames', None)
    framing = getattr(args, 'framing', None) or 'annexb'
    source = getattr(args, 'source', 'pipewire')
    source = 'pipewire' if source == 'desktop' else source
    ffmpeg = getattr(args, 'ffmpeg', None) or shutil.which('ffmpeg')
    device = getattr(args, 'device', None) or encoder.DEFAULT_DEVICE
    if not ffmpeg:
        raise SystemExit('ffmpeg not found')
    rc_desc = check_rc(ffmpeg, device, fps, mbit, rc, qp, vbv_frames)
    if vbv_frames is None:
        vbv_frames = encoder.DEFAULT_VBV_FRAMES

    from capture import Capture
    portal = None
    if source == 'pipewire':
        from portal import ScreenCast
        portal = ScreenCast()
        log('Asking GNOME for the screen (choose a monitor in the dialog if it appears)...')
        fd, node = portal.open(pick_screen=getattr(args, 'pick_screen', False))
        log('portal: PipeWire node %d, monitor size %s' % (node, portal.size))
        cap = Capture('pipewire', fd=fd, node_id=node, fps=fps)
    else:
        cap = Capture('test', fps=fps)
    cap.start()

    sock = socket.create_connection((args.host, args.port), timeout=10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    stats = dict(sent=0, keys=0, bytes=0, filler_bytes=0, shown=0, dropped=0, decode_us=0, info=None, pose=None,
                 lost=False)
    timing = Timing(window=fps * LIVE_WINDOW_S, keep_full=bool(stats_path))
    sizes = AUSizes()
    first_sent = last_sent = None
    stop = threading.Event()
    proc = clock = None
    t0 = time.monotonic()
    try:
        sock.sendall(ep.stream_msg(WIDTH, HEIGHT, fps))
        threading.Thread(target=socket_reader, args=(sock, stats, stop, quiet), daemon=True).start()
        cmd = encoder.command(ffmpeg, fps=fps, mbit=mbit, keyframe_s=keyframe_s, device=device,
                              rc=rc, vbv_frames=vbv_frames, qp=qp, framing=framing)
        if getattr(args, 'verbose', False):
            log(' '.join(cmd))
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=0)
        _grow_pipe(proc.stdin)
        _grow_pipe(proc.stdout)
        clock = FrameClock(cap, proc.stdin, fps, frames, timing,
                           on_capture=getattr(args, 'send_on_capture', False))
        clock.start()
        log('Streaming %dx%d @ %d fps CFR, %s, IDR every %d s (h264_vaapi on %s), filler %s, framing %s%s'
            % (WIDTH, HEIGHT, fps, rc_desc, keyframe_s, device, 'kept' if keep_filler else 'stripped', framing,
               ' [preset %s]' % args.preset if getattr(args, 'preset', None) else ''))

        splitter = AccessUnitSplitter()
        demux = NutDemuxer() if framing == 'nut' else None
        tail = b''
        last = t0
        last_bytes = 0
        while True:
            chunk = proc.stdout.read(1 << 16)
            now = time.monotonic()
            if demux is not None:
                # NUT frames carry their size: an AU is complete with its last byte
                pkts, started = demux.feed(chunk) if chunk else ([], 0)
                for _ in range(started):
                    timing.mark_first_byte(now)
                aus = [p for p, _key in pkts]
            elif not chunk:
                aus = splitter.flush()
            else:
                # first byte of each new access unit (AUD start code) -> encode latency
                buf = tail + chunk
                i = buf.find(AUD_START)
                while i >= 0:
                    if i + len(AUD_START) > len(tail):
                        timing.mark_first_byte(now)
                    i = buf.find(AUD_START, i + 1)
                tail = buf[-(len(AUD_START) - 1):]
                aus = splitter.feed(chunk)
            for au in aus:
                key = is_idr(au)
                k = stats['sent']
                rec = timing.frame(k)
                pts = rec[1] if rec else now
                if not keep_filler:
                    au, removed = strip_filler(au)
                    stats['filler_bytes'] += removed
                sock.sendall(ep.video_msg(au, int(pts * 1e6), key))
                last_sent = time.monotonic()
                if first_sent is None:
                    first_sent = last_sent
                timing.sent(k, rec, last_sent)
                stats['sent'] += 1
                stats['keys'] += key
                stats['bytes'] += len(au)
                sizes.add(len(au), key)
            if not chunk or stop.is_set():
                break
            if now - last >= 3 and not quiet:
                enc = latency_summary(timing.live, ('encode_ms',))['encode_ms']
                log('sent %5d | %5.1f fps | %5.1f Mbit/s | keys %d | %s | encode p50 %.1f ms p95 %.1f ms | '
                    'skipped ticks %d | shown %d'
                    % (stats['sent'], stats['sent'] / (now - t0), (stats['bytes'] - last_bytes) * 8 / (now - last) / 1e6,
                       stats['keys'], sizes.interval_line(), enc['p50'], enc['p95'], clock.skipped, stats['shown']))
                last, last_bytes = now, stats['bytes']
    except KeyboardInterrupt:
        pass
    except OSError as e:
        stats['lost'] = True
        log('connection to the receiver lost: %s' % e)
    finally:
        if clock:
            clock.stop_evt.set()
            clock.join(timeout=2)
        err = ''
        if proc:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            err = proc.stderr.read().decode('utf-8', 'replace').strip()
        stop.set()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()
        cap.stop()
        if portal:
            portal.close()
    seconds = time.monotonic() - t0
    if err:
        log('ffmpeg: ' + err[-800:])
    if clock and clock.error:
        log('capture/encoder: ' + clock.error)
    # whole run with --stats-json, otherwise the last LIVE_WINDOW_S seconds
    lat = latency_summary(timing.full if timing.full is not None else timing.live)
    span = last_sent - first_sent if first_sent is not None else 0
    result = dict(sent=stats['sent'], keys=stats['keys'], shown=stats['shown'], seconds=round(seconds, 2),
                  fps=round((stats['sent'] - 1) / span, 2) if span else 0,   # steady state, excludes VAAPI start-up
                  mbit_avg=round(stats['bytes'] * 8 / seconds / 1e6, 2) if seconds else 0,
                  filler_stripped=not keep_filler,
                  filler_mbit_avg=round(stats['filler_bytes'] * 8 / seconds / 1e6, 2) if seconds else 0,
                  rc=rc, qp=qp if rc == 'cqp' else None,
                  vbv_frames=vbv_frames if rc != 'cqp' else None,
                  **sizes.summary(),
                  skipped_ticks=clock.skipped if clock else 0,
                  framing=framing, send_on_capture=bool(clock and clock.on_capture),
                  fill_frames=clock.fills if clock else 0,
                  source_frames=cap.frames_in,
                  latency_scope='all frames' if timing.full is not None else 'last %d s' % LIVE_WINDOW_S,
                  latency=lat)
    if not quiet:
        log('done: %s' % json.dumps({k: v for k, v in result.items() if k != 'latency'}))
        log('  AU sizes as sent: max %s KB | IDR mean %s max %s KB | P mean %s max %s KB'
            % (result['max_au_kb'], result['mean_idr_kb'], result['max_idr_kb'],
               result['mean_p_kb'], result['max_p_kb']))
        for k, v in lat.items():
            log('  %-22s p50 %6.2f  p95 %6.2f  p99 %6.2f  max %6.2f  (n=%d)'
                % (k, v['p50'], v['p95'], v['p99'], v['max'] or 0, v['n']))
    if stats_path:
        with open(stats_path, 'w') as f:
            json.dump(result, f, indent=1)
    return result


PRESETS = {
    # chosen on the real goggles: 100 fps is smoother than 60; fixed QP avoids
    # the VBV-starved IDR pulse; IDR every 3 s
    'goggles': dict(fps=100, rc='cqp', qp=22, keyframe_seconds=3),
}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description='Stream the GNOME desktop to the Eyepiece receiver.')
    p.add_argument('--preset', choices=sorted(PRESETS),
                   help='set several defaults at once; explicit options still override. '
                   + '; '.join('%s = %s' % (k, ' '.join('--%s %s' % (o.replace('_', '-'), v) for o, v in d.items()))
                               for k, d in PRESETS.items()))
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=ep.EP_PORT)
    p.add_argument('--source', choices=('pipewire', 'desktop', 'test'), default='pipewire')
    p.add_argument('--fps', type=int, default=60)
    p.add_argument('--mbit', type=int, default=40)
    p.add_argument('--keyframe-seconds', type=int, default=1)
    p.add_argument('--frames', type=int, default=0, help='stop after N frames (testing)')
    p.add_argument('--device', default=encoder.DEFAULT_DEVICE, help='VAAPI render node')
    p.add_argument('--ffmpeg')
    p.add_argument('--pick-screen', action='store_true', help='ignore the saved portal choice')
    p.add_argument('--stats-json', help='write throughput + latency summary here (keeps per-frame '
                   'latency history for the whole run; without it only the last %d s are kept)' % LIVE_WINDOW_S)
    p.add_argument('--keep-filler', action='store_true',
                   help='send CBR filler NALs (type 12) instead of stripping them')
    p.add_argument('--rc', choices=encoder.RC_MODES, default=encoder.DEFAULT_RC,
                   help='rate control: cbr (default), vbr (target/peak --mbit), cqp (fixed --qp)')
    p.add_argument('--qp', type=int, help='QP for --rc cqp (1..51, applies to IDR and P frames)')
    p.add_argument('--vbv-frames', type=int,
                   help='VBV buffer in frames at --mbit (default %d); caps the IDR size for cbr/vbr'
                   % encoder.DEFAULT_VBV_FRAMES)
    p.add_argument('--framing', choices=encoder.FRAMINGS, default='annexb',
                   help='how AUs are read from ffmpeg: annexb (default; an AU is complete only when the '
                   'next AUD arrives, ~1 frame later) or nut (sized frames: sent as soon as complete). '
                   'The wire protocol is the same')
    p.add_argument('--send-on-capture', action='store_true',
                   help='encode each new captured frame immediately instead of on the next clock tick; '
                   'the clock only re-sends the last frame to fill gaps (average rate <= --fps)')
    p.add_argument('--quiet', action='store_true')
    p.add_argument('--verbose', action='store_true', help='print the ffmpeg command')
    pre, _ = p.parse_known_args(argv)
    if pre.preset:
        p.set_defaults(**PRESETS[pre.preset])  # defaults only: explicit flags win
    return p.parse_args(argv)


def _sigterm(_signum, _frame):
    raise KeyboardInterrupt


def main(argv=None):
    signal.signal(signal.SIGTERM, _sigterm)
    run(parse_args(argv))


if __name__ == '__main__':
    main()
