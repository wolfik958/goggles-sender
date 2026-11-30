"""--pipeline gst (experimental): capture, convert and encode inside GStreamer.

    pipewiresrc (portal fd/node, keepalive = 1 frame period for gap filling)
      -> vapostproc (scale/letterbox to 1920x1080, NV12 BT.709 on the GPU)
      -> vah264enc (same constraints as encoder.py: AUD, refs=1, no B,
         1 slice, fixed IDR GOP, cbr/vbr/cqp)
      -> appsink (one buffer = one AU) -> ep VIDEO, sent from the streaming thread

No BGRx copy through Python and no ffmpeg pipe. With a DMA-BUF screencast
the frame never touches the CPU (whether PipeWire negotiated DMA-BUF is logged).

Differences from the ffmpeg path:
  * CFR is approximate: pipewiresrc re-sends the last buffer after one frame
    period without damage (keepalive-time), so a static screen still streams
    at --fps, but a screen updating at a different rate is not resampled.
  * vah264enc writes no VUI colour signalling. --gst-colour bt709 patches the
    SPS (h264vui) to the same bits the ffmpeg path sends; off by default so the
    two can be compared on the goggles.
  * latency metrics: frame_in = the buffer leaving the source element
    (for pipewire that is earlier than the ffmpeg path's capture timestamp,
    which is taken after a CPU BGRx copy).
"""
import json
import socket
import threading
import time
from collections import deque

import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst  # noqa: E402

import encoder
import h264vui
import sender as S
from sender import ep, is_idr

GST_METRICS = ('encode_ms', 'frame_in_to_sent_ms', 'fresh_capture_to_sent_ms')


def supported_rc():
    """Rate-control nicks the VA driver offers (vah264enc builds the enum from it)."""
    Gst.init(None)
    enc = Gst.ElementFactory.make('vah264enc', None)
    if enc is None:
        raise SystemExit('--pipeline gst: vah264enc not available (gstreamer1-plugins-bad-free va plugin)')
    spec = enc.find_property('rate-control')
    return {v.value_nick for v in spec.enum_class.__enum_values__.values()}


def encoder_desc(fps, mbit, keyframe_s, rc, qp, vbv_frames):
    props = ['aud=true', 'b-frames=0', 'ref-frames=1', 'num-slices=1',
             'key-int-max=%d' % (fps * keyframe_s), 'i-frames=0']
    if rc == 'cqp':
        props += ['rate-control=cqp', 'qpi=%d' % qp, 'qpp=%d' % qp]
    else:
        kbps = mbit * 1000
        props += ['rate-control=%s' % rc, 'bitrate=%d' % kbps,
                  'cpb-size=%d' % (encoder.vbv_bits(fps, mbit, vbv_frames) // 1000)]
        if rc == 'vbr':
            props.append('target-percentage=100')   # target = peak = --mbit, as the ffmpeg path
    return 'vah264enc name=enc ' + ' '.join(props)


def pipeline_desc(source, fps, keyframe_s, rc, qp, mbit, vbv_frames, fd=None, node=None):
    if source == 'pipewire':
        src = ('pipewiresrc fd=%d path=%d do-timestamp=true keepalive-time=%d ! '
               % (fd, node, max(1, round(1000 / fps))))
    else:
        src = ('videotestsrc is-live=true pattern=smpte horizontal-speed=8 ! '
               'video/x-raw,width=%d,height=%d,framerate=%d/1 ! '
               'timeoverlay font-desc="Sans 48" halignment=center valignment=center ! '
               % (encoder.WIDTH, encoder.HEIGHT, fps))
    return (src + 'identity name=tin ! '
            'vapostproc add-borders=true ! '
            'video/x-raw(memory:VAMemory),format=NV12,width=%d,height=%d,pixel-aspect-ratio=1/1,'
            'colorimetry=bt709 ! capssetter caps="video/x-raw,framerate=%d/1" ! %s ! '
            'video/x-h264,profile=high,stream-format=byte-stream,alignment=au ! '
            'appsink name=sink emit-signals=true sync=false max-buffers=0 drop=false'
            % (encoder.WIDTH, encoder.HEIGHT, fps, encoder_desc(fps, mbit, keyframe_s, rc, qp, vbv_frames)))


def run(args):
    fps = getattr(args, 'fps', 0) or 60
    mbit = getattr(args, 'mbit', 40)
    keyframe_s = getattr(args, 'keyframe_seconds', 1)
    frames = getattr(args, 'frames', 0)
    quiet = getattr(args, 'quiet', False)
    keep_filler = getattr(args, 'keep_filler', False)
    stats_path = getattr(args, 'stats_json', None)
    rc = getattr(args, 'rc', None) or encoder.DEFAULT_RC
    qp = getattr(args, 'qp', None)
    vbv_frames = getattr(args, 'vbv_frames', None) or encoder.DEFAULT_VBV_FRAMES
    colour = getattr(args, 'gst_colour', 'none')
    source = getattr(args, 'source', 'pipewire')
    source = 'pipewire' if source == 'desktop' else source
    if getattr(args, 'framing', 'annexb') != 'annexb' or getattr(args, 'send_on_capture', False):
        S.log('note: --framing/--send-on-capture do not apply to --pipeline gst '
              '(appsink delivers whole AUs; frames are encoded as they arrive)')
    if getattr(args, 'device', encoder.DEFAULT_DEVICE) != encoder.DEFAULT_DEVICE:
        S.log('note: --pipeline gst uses the default VA device (vah264enc)')
    if rc == 'cqp' and qp is None:
        raise SystemExit('--rc cqp needs --qp N')
    if rc not in supported_rc():
        raise SystemExit('--rc %s is not usable with vah264enc: driver supports only: %s'
                         % (rc, ', '.join(sorted(supported_rc()))))

    Gst.init(None)
    portal = None
    fd = node = None
    if source == 'pipewire':
        from portal import ScreenCast
        portal = ScreenCast()
        S.log('Asking GNOME for the screen (choose a monitor in the dialog if it appears)...')
        fd, node = portal.open(pick_screen=getattr(args, 'pick_screen', False))
        S.log('portal: PipeWire node %d, monitor size %s' % (node, portal.size))
    desc = pipeline_desc(source, fps, keyframe_s, rc, qp, mbit, vbv_frames, fd, node)
    if getattr(args, 'verbose', False):
        S.log('gst-launch-1.0 ' + desc)
    pipe = Gst.parse_launch(desc)

    sock = socket.create_connection((args.host, args.port), timeout=10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    stats = dict(sent=0, keys=0, bytes=0, filler_bytes=0, shown=0, dropped=0, decode_us=0, info=None,
                 pose=None, lost=False)
    sizes = S.AUSizes()
    window = fps * S.LIVE_WINDOW_S
    live = {m: deque(maxlen=window) for m in GST_METRICS}
    full = {m: [] for m in GST_METRICS} if stats_path else None
    t_in, t_enc = {}, {}                       # PTS -> monotonic time
    stop = threading.Event()
    done = threading.Event()
    send_lock = threading.Lock()
    times = dict(first=None, last=None)
    caps_logged = []

    def remember(table):
        def probe(pad, info):
            buf = info.get_buffer()
            if buf is not None and buf.pts != Gst.CLOCK_TIME_NONE:
                table[buf.pts] = time.monotonic()
                if len(table) > 4 * window:
                    for k in list(table)[:window]:
                        del table[k]
            if not caps_logged and table is t_in:
                caps = pad.get_current_caps()
                if caps:
                    caps_logged.append(caps.to_string())
            return Gst.PadProbeReturn.OK
        return probe

    pipe.get_by_name('tin').get_static_pad('src').add_probe(Gst.PadProbeType.BUFFER, remember(t_in))
    pipe.get_by_name('enc').get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, remember(t_enc))

    def on_sample(sink):
        sample = sink.emit('pull-sample')
        if sample is None or done.is_set():
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        t_out = time.monotonic()
        au = buf.extract_dup(0, buf.get_size())
        if colour == 'bt709':
            au = h264vui.patch_au(au)
        if not keep_filler:
            au, removed = S.strip_filler(au)
            stats['filler_bytes'] += removed
        key = is_idr(au)
        tin = t_in.pop(buf.pts, None)
        tenc = t_enc.pop(buf.pts, None)
        try:
            with send_lock:
                sock.sendall(ep.video_msg(au, int((tin or t_out) * 1e6), key))
        except OSError as e:
            stats['lost'] = True
            S.log('connection to the receiver lost: %s' % e)
            done.set()
            return Gst.FlowReturn.EOS
        t_sent = time.monotonic()
        times['first'] = times['first'] or t_sent
        times['last'] = t_sent
        vals = {}
        if tenc is not None:
            vals['encode_ms'] = (t_out - tenc) * 1e3
        if tin is not None:
            vals['frame_in_to_sent_ms'] = vals['fresh_capture_to_sent_ms'] = (t_sent - tin) * 1e3
        for m, v in vals.items():
            live[m].append(v)
            if full is not None:
                full[m].append(v)
        stats['sent'] += 1
        stats['keys'] += key
        stats['bytes'] += len(au)
        sizes.add(len(au), key)
        if frames and stats['sent'] >= frames:
            done.set()
        return Gst.FlowReturn.OK

    pipe.get_by_name('sink').connect('new-sample', on_sample)
    bus = pipe.get_bus()
    t0 = time.monotonic()
    err = None
    try:
        sock.sendall(ep.stream_msg(encoder.WIDTH, encoder.HEIGHT, fps))
        threading.Thread(target=S.socket_reader, args=(sock, stats, stop, quiet), daemon=True).start()
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError('could not start the GStreamer pipeline')
        S.log('Streaming %dx%d @ %d fps via GStreamer (vah264enc), %s, IDR every %d s, colour VUI %s, filler %s'
              % (encoder.WIDTH, encoder.HEIGHT, fps,
                 'CQP qp %d' % qp if rc == 'cqp' else '%d Mbit/s %s, VBV %d frames' % (mbit, rc.upper(), vbv_frames),
                 keyframe_s, 'patched to BT.709' if colour == 'bt709' else 'as vah264enc writes it (none)',
                 'kept' if keep_filler else 'stripped'))
        last, last_bytes = t0, 0
        while not done.is_set() and not stop.is_set():
            msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    e, dbg = msg.parse_error()
                    err = '%s (%s)' % (e.message, dbg)
                else:
                    err = 'pipeline ended (screen sharing stopped?)'
                break
            now = time.monotonic()
            if caps_logged and caps_logged[0] is not None:
                S.log('source caps: %s%s' % (caps_logged[0], '  [DMA-BUF: no CPU copy]'
                                             if 'memory:DMABuf' in caps_logged[0] else ''))
                caps_logged[0] = None
            if now - last >= 3 and not quiet:
                enc = S.latency_summary(live, ('encode_ms',))['encode_ms']
                S.log('sent %5d | %5.1f fps | %5.1f Mbit/s | keys %d | %s | encode p50 %.1f ms p95 %.1f ms | shown %d'
                      % (stats['sent'], stats['sent'] / (now - t0),
                         (stats['bytes'] - last_bytes) * 8 / (now - last) / 1e6, stats['keys'],
                         sizes.interval_line(), enc['p50'], enc['p95'], stats['shown']))
                last, last_bytes = now, stats['bytes']
    except KeyboardInterrupt:
        pass
    finally:
        done.set()
        pipe.set_state(Gst.State.NULL)
        stop.set()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()
        if portal:
            portal.close()
    seconds = time.monotonic() - t0
    if err:
        S.log('gstreamer: ' + err)
    lat = S.latency_summary(full if full is not None else live, GST_METRICS)
    span = (times['last'] - times['first']) if times['first'] else 0
    result = dict(sent=stats['sent'], keys=stats['keys'], shown=stats['shown'], seconds=round(seconds, 2),
                  fps=round((stats['sent'] - 1) / span, 2) if span else 0,
                  mbit_avg=round(stats['bytes'] * 8 / seconds / 1e6, 2) if seconds else 0,
                  filler_stripped=not keep_filler,
                  filler_mbit_avg=round(stats['filler_bytes'] * 8 / seconds / 1e6, 2) if seconds else 0,
                  rc=rc, qp=qp if rc == 'cqp' else None, vbv_frames=vbv_frames if rc != 'cqp' else None,
                  **sizes.summary(), skipped_ticks=0, pipeline='gst', gst_colour=colour,
                  latency_scope='all frames' if full is not None else 'last %d s' % S.LIVE_WINDOW_S,
                  latency=lat)
    if not quiet:
        S.log('done: %s' % json.dumps({k: v for k, v in result.items() if k != 'latency'}))
        S.log('  AU sizes as sent: max %s KB | IDR mean %s max %s KB | P mean %s max %s KB'
              % (result['max_au_kb'], result['mean_idr_kb'], result['max_idr_kb'],
                 result['mean_p_kb'], result['max_p_kb']))
        for k, v in lat.items():
            S.log('  %-24s p50 %6.2f  p95 %6.2f  p99 %6.2f  max %6.2f  (n=%d)'
                  % (k, v['p50'], v['p95'], v['p99'], v['max'] or 0, v['n']))
    if stats_path:
        with open(stats_path, 'w') as f:
            json.dump(result, f, indent=1)
    return result
