#!/usr/bin/env python3
"""h264vui against ffmpeg's h264_metadata bitstream filter.

A short vah264enc (GStreamer VA) stream, whose SPS has VUI timing but no
colour signalling, is rewritten twice: by h264vui.patch_au and by
`ffmpeg -bsf:v h264_metadata=...` with the same values. The SPS bytes must
match exactly, and every non-SPS byte must be untouched.

    python3 test_h264vui.py
"""
import os
import subprocess
import tempfile
import unittest

import _ref  # noqa: F401
from annexb import AccessUnitSplitter

import h264vui

BSF = ('h264_metadata=video_format=5:video_full_range_flag=0:colour_primaries=1:'
       'transfer_characteristics=1:matrix_coefficients=1')


def aus_of(path):
    sp = AccessUnitSplitter()
    with open(path, 'rb') as f:
        return sp.feed(f.read()) + sp.flush()


def nals(au, t):
    return [n for n in h264vui.START_CODE.split(au) if n and n[0] & 0x1F == t]


class AgainstH264Metadata(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.gst = os.path.join(cls.tmp.name, 'gst.h264')
        subprocess.run(
            ['gst-launch-1.0', '-q', 'videotestsrc', 'num-buffers=40', '!',
             'video/x-raw,width=1920,height=1080,framerate=100/1', '!', 'vapostproc', '!',
             'video/x-raw(memory:VAMemory),format=NV12', '!',
             'vah264enc', 'aud=true', 'b-frames=0', 'ref-frames=1', 'num-slices=1', 'key-int-max=10',
             'rate-control=cqp', 'qpi=22', 'qpp=22', '!',
             'video/x-h264,profile=high,stream-format=byte-stream,alignment=au', '!',
             'filesink', 'location=' + cls.gst], check=True, timeout=60)
        cls.ref = os.path.join(cls.tmp.name, 'ref.h264')
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', cls.gst, '-c', 'copy',
                        '-bsf:v', BSF, '-f', 'h264', cls.ref], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_sps_matches_ffmpeg_and_rest_untouched(self):
        ours = [h264vui.patch_au(au) for au in aus_of(self.gst)]
        ref = aus_of(self.ref)
        self.assertEqual(len(ours), len(ref))
        n_sps = 0
        for k, (a, b) in enumerate(zip(ours, ref)):
            self.assertEqual(nals(a, 7), nals(b, 7), 'SPS of AU %d' % k)
            n_sps += len(nals(a, 7))
            for t in (1, 5, 8, 9):
                self.assertEqual(nals(a, t), nals(b, t), 'NAL type %d of AU %d' % (t, k))
        self.assertEqual(n_sps, 4)                      # 40 frames, IDR every 10

    def test_idempotent_on_already_signalled_sps(self):
        once = [h264vui.patch_au(au) for au in aus_of(self.gst)]
        twice = [h264vui.patch_au(au) for au in once]
        self.assertEqual(once, twice)

    def test_non_sps_aus_returned_as_is(self):
        for au in aus_of(self.gst):
            if not nals(au, 7):
                self.assertIs(h264vui.patch_au(au), au)

    def test_escape_roundtrip(self):
        raw = bytes([0, 0, 0, 0, 0, 1, 0, 0, 2, 0, 0, 3, 7, 0, 0])
        self.assertEqual(h264vui.unescape(h264vui.escape(raw)), raw)
        self.assertNotIn(b'\x00\x00\x00', h264vui.escape(raw)[:-2])


if __name__ == '__main__':
    unittest.main()
