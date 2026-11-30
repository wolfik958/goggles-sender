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
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time

import _ref  # noqa: F401  (puts the reference modules on sys.path)
import ep_protocol as ep
from annexb import AccessUnitSplitter, is_idr

import encoder

WIDTH, HEIGHT = encoder.WIDTH, encoder.HEIGHT
F_SETPIPE_SZ = 1031
AUD_START = b'\x00\x00\x01\x09'      # also matches the tail of a 4-byte start code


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

    def __init__(self, capture, stdin, fps, frames, timing):
        super().__init__(daemon=True, name='frame-clock')
        self.capture, self.stdin, self.fps, self.frames = capture, stdin, fps, frames
        self.timing = timing            # shared dict of per-frame lists
        self.stop_evt = threading.Event()
        self.skipped = 0
        self.written = 0
        self.error = None

    def run(self):
        period = 1.0 / self.fps
        nxt = time.monotonic()
        try:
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
                t0 = time.monotonic()
                mv = memoryview(frame)
                while mv:
                    n = self.stdin.write(mv)
                    mv = mv[n:]
                t1 = time.monotonic()
                self.timing['tick'].append(nxt)
                self.timing['write_start'].append(t0)
                self.timing['write_end'].append(t1)
                self.timing['age'].append(t0 - frame_t)
                self.written += 1
                if self.written == 1:
                    # ffmpeg reads nothing until VAAPI is initialised (~0.3 s);
                    # start the 60 Hz grid once it has taken the first frame
                    nxt = t1
                nxt += period
                late = time.monotonic() - nxt
                if late > period:                      # fell behind: drop whole ticks
                    k = int(late / period)
                    self.skipped += k
                    nxt += k * period
        except (BrokenPipeError, OSError) as e:
            if not self.stop_evt.is_set():
                self.error = 'encoder input closed: %s' % e
        finally:
            try:
                self.stdin.close()
            except OSError:
                pass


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


def pct(xs, p):
    if not xs:
        return float('nan')
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def latency_summary(t):
    """Per-frame latencies in ms. Frame k of the input is AU k of the output
    (AUD on every picture, no B-frames, so no reordering)."""
    n = min(len(t['write_start']), len(t['first_byte']))
    enc = [(t['first_byte'][k] - t['write_end'][k]) * 1e3 for k in range(n)]
    tot = [(t['first_byte'][k] - t['write_start'][k]) * 1e3 for k in range(n)]
    m = min(len(t['write_start']), len(t['sent']))
    snd = [(t['sent'][k] - t['write_start'][k]) * 1e3 for k in range(m)]
    pipe = [(t['write_end'][k] - t['write_start'][k]) * 1e3 for k in range(len(t['write_end']))]
    age = [a * 1e3 for a in t['age']]

    def s(xs):
        return dict(n=len(xs), mean=round(statistics.fmean(xs), 2) if xs else None,
                    p50=round(pct(xs, 50), 2), p95=round(pct(xs, 95), 2), p99=round(pct(xs, 99), 2),
                    max=round(max(xs), 2) if xs else None)
    return {
        'pipe_write_ms': s(pipe),             # 8 MB BGRx frame into ffmpeg's stdin
        'encode_ms': s(enc),                  # last input byte written -> first AU byte out
        'frame_in_to_au_out_ms': s(tot),      # first input byte -> first AU byte out
        'frame_in_to_sent_ms': s(snd),        # first input byte -> VIDEO msg on the socket
        'capture_age_ms': s(age),             # how old the captured frame was at its tick
    }


def run(args):
    """Stream until --frames are sent or Ctrl-C. Returns a stats dict (selftest API)."""
    fps = getattr(args, 'fps', 0) or 60
    mbit = getattr(args, 'mbit', 40)
    keyframe_s = getattr(args, 'keyframe_seconds', 1)
    frames = getattr(args, 'frames', 0)
    quiet = getattr(args, 'quiet', False)
    source = getattr(args, 'source', 'pipewire')
    source = 'pipewire' if source == 'desktop' else source
    ffmpeg = getattr(args, 'ffmpeg', None) or shutil.which('ffmpeg')
    device = getattr(args, 'device', None) or encoder.DEFAULT_DEVICE
    if not ffmpeg:
        raise SystemExit('ffmpeg not found')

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
    stats = dict(sent=0, keys=0, bytes=0, shown=0, dropped=0, decode_us=0, info=None, pose=None, lost=False)
    timing = dict(tick=[], write_start=[], write_end=[], age=[], first_byte=[], sent=[])
    stop = threading.Event()
    proc = clock = None
    t0 = time.monotonic()
    try:
        sock.sendall(ep.stream_msg(WIDTH, HEIGHT, fps))
        threading.Thread(target=socket_reader, args=(sock, stats, stop, quiet), daemon=True).start()
        cmd = encoder.command(ffmpeg, fps=fps, mbit=mbit, keyframe_s=keyframe_s, device=device)
        if getattr(args, 'verbose', False):
            log(' '.join(cmd))
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=0)
        _grow_pipe(proc.stdin)
        _grow_pipe(proc.stdout)
        clock = FrameClock(cap, proc.stdin, fps, frames, timing)
        clock.start()
        log('Streaming %dx%d @ %d fps CFR, %d Mbit/s CBR, IDR every %d s (h264_vaapi on %s)'
            % (WIDTH, HEIGHT, fps, mbit, keyframe_s, device))

        splitter = AccessUnitSplitter()
        tail = b''
        last = t0
        last_bytes = 0
        while True:
            chunk = proc.stdout.read(1 << 16)
            now = time.monotonic()
            if not chunk:
                aus = splitter.flush()
            else:
                # first byte of each new access unit (AUD start code) -> encode latency
                buf = tail + chunk
                i = buf.find(AUD_START)
                while i >= 0:
                    if i + len(AUD_START) > len(tail):
                        timing['first_byte'].append(now)
                    i = buf.find(AUD_START, i + 1)
                tail = buf[-(len(AUD_START) - 1):]
                aus = splitter.feed(chunk)
            for au in aus:
                key = is_idr(au)
                k = stats['sent']
                pts = timing['tick'][k] if k < len(timing['tick']) else now
                sock.sendall(ep.video_msg(au, int(pts * 1e6), key))
                timing['sent'].append(time.monotonic())
                stats['sent'] += 1
                stats['keys'] += key
                stats['bytes'] += len(au)
            if not chunk or stop.is_set():
                break
            if now - last >= 3 and not quiet:
                lat = latency_summary(timing)
                log('sent %5d | %5.1f fps | %5.1f Mbit/s | keys %d | encode p50 %.1f ms p95 %.1f ms | '
                    'skipped ticks %d | shown %d'
                    % (stats['sent'], stats['sent'] / (now - t0), (stats['bytes'] - last_bytes) * 8 / (now - last) / 1e6,
                       stats['keys'], lat['encode_ms']['p50'], lat['encode_ms']['p95'], clock.skipped, stats['shown']))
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
    lat = latency_summary(timing)
    ts = timing['sent']
    span = ts[-1] - ts[0] if len(ts) > 1 else 0
    result = dict(sent=stats['sent'], keys=stats['keys'], shown=stats['shown'], seconds=round(seconds, 2),
                  fps=round((len(ts) - 1) / span, 2) if span else 0,     # steady state, excludes VAAPI start-up
                  mbit_avg=round(stats['bytes'] * 8 / seconds / 1e6, 2) if seconds else 0,
                  skipped_ticks=clock.skipped if clock else 0,
                  source_frames=cap.frames_in, latency=lat)
    if not quiet:
        log('done: %s' % json.dumps({k: v for k, v in result.items() if k != 'latency'}))
        for k, v in lat.items():
            log('  %-22s p50 %6.2f  p95 %6.2f  p99 %6.2f  max %6.2f  (n=%d)'
                % (k, v['p50'], v['p95'], v['p99'], v['max'] or 0, v['n']))
    path = getattr(args, 'stats_json', None)
    if path:
        with open(path, 'w') as f:
            json.dump(result, f, indent=1)
    return result


def parse_args(argv=None):
    p = argparse.ArgumentParser(description='Stream the GNOME desktop to the Eyepiece receiver.')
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
    p.add_argument('--stats-json', help='write throughput + latency summary here')
    p.add_argument('--quiet', action='store_true')
    p.add_argument('--verbose', action='store_true', help='print the ffmpeg command')
    return p.parse_args(argv)


def _sigterm(_signum, _frame):
    raise KeyboardInterrupt


def main(argv=None):
    signal.signal(signal.SIGTERM, _sigterm)
    run(parse_args(argv))


if __name__ == '__main__':
    main()
