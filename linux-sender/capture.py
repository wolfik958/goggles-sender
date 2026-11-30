"""Frame source: GStreamer -> 1920x1080 BGRx frames, latest frame wins.

GNOME's screencast is damage-driven: PipeWire delivers a buffer only when the
screen changes. CFR is therefore produced downstream by a fixed 60 Hz clock
(sender.FrameClock) that re-sends the latest frame; this class only keeps the
newest frame and how old it is.

Sources:
  pipewire  pipewiresrc on the portal's fd/node (the real screen)
  test      videotestsrc moving pattern + running clock (no portal needed)

The picture is scaled (letterboxed) to exactly 1920x1080 by videoscale; for a
1920x1080 monitor that step is a passthrough. Colour conversion to NV12 is
done later on the GPU (scale_vaapi), so the CPU only copies BGRx.
"""
import threading
import time

import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst, GLib  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
FRAME_BYTES = WIDTH * HEIGHT * 4

_OUT = ('videoconvert n-threads=2 ! videoscale add-borders=true ! '
        'video/x-raw,format=BGRx,width=%d,height=%d,pixel-aspect-ratio=1/1 ! '
        'appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false' % (WIDTH, HEIGHT))


class Capture:
    def __init__(self, source='pipewire', fd=None, node_id=None, fps=60):
        Gst.init(None)
        if source == 'pipewire':
            src = ('pipewiresrc fd=%d path=%d do-timestamp=true always-copy=true keepalive-time=500 '
                   '! queue max-size-buffers=1 leaky=downstream ! ' % (fd, node_id))
        elif source == 'test':
            src = ('videotestsrc is-live=true pattern=smpte horizontal-speed=8 ! '
                   'video/x-raw,width=%d,height=%d,framerate=%d/1 ! '
                   'timeoverlay font-desc="Sans 48" halignment=center valignment=center ! ' % (WIDTH, HEIGHT, fps))
        else:
            raise ValueError(source)
        self.pipeline = Gst.parse_launch(src + _OUT)
        self.sink = self.pipeline.get_by_name('sink')
        self.sink.connect('new-sample', self._on_sample)
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.frame = None           # bytes, FRAME_BYTES long
        self.frame_t = 0.0          # time.monotonic() when it arrived
        self.frames_in = 0          # distinct frames delivered by the source
        self.error = None
        self.loop = GLib.MainLoop()
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect('message::error', self._on_error)
        bus.connect('message::eos', self._on_eos)
        self._thread = threading.Thread(target=self.loop.run, daemon=True, name='gst-loop')

    def _on_sample(self, sink):
        sample = sink.emit('pull-sample')
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        data = buf.extract_dup(0, buf.get_size())
        if len(data) != FRAME_BYTES:
            # stride padding would show up here; BGRx 1920 wide has none
            self.error = 'unexpected frame size %d (want %d)' % (len(data), FRAME_BYTES)
            return Gst.FlowReturn.ERROR
        with self.cond:
            self.frame = data
            self.frame_t = time.monotonic()
            self.frames_in += 1
            self.cond.notify_all()
        return Gst.FlowReturn.OK

    def _on_error(self, _bus, msg):
        err, dbg = msg.parse_error()
        self.error = '%s (%s)' % (err.message, dbg)
        with self.cond:
            self.cond.notify_all()

    def _on_eos(self, _bus, _msg):
        self.error = self.error or 'capture ended (screen sharing stopped?)'
        with self.cond:
            self.cond.notify_all()

    def start(self, first_frame_timeout=10.0):
        self._thread.start()
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError('could not start the capture pipeline')
        deadline = time.monotonic() + first_frame_timeout
        with self.cond:
            while self.frame is None and self.error is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise RuntimeError('no frame from the capture within %.0f s' % first_frame_timeout)
                self.cond.wait(left)
        if self.error:
            raise RuntimeError(self.error)

    def latest(self):
        with self.lock:
            return self.frame, self.frame_t

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)
        self.loop.quit()
