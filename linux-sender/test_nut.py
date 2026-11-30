#!/usr/bin/env python3
"""nut.NutDemuxer against ffmpeg: one h264_vaapi encode, muxed twice through
ffmpeg's tee muxer (raw Annex-B and NUT with the sender's NUT options). Every
NUT payload must be byte-identical to the corresponding Annex-B access unit,
whatever the read chunking.

    python3 test_nut.py
"""
import os
import random
import subprocess
import tempfile
import unittest

import _ref  # noqa: F401
from annexb import AccessUnitSplitter, is_idr

import encoder
from nut import FILE_ID, NutDemuxer, NutError


def encode_both(tmp, frames=120, fps=100, keyframe_s=1, **rc):
    h264, nutf = os.path.join(tmp, 'a.h264'), os.path.join(tmp, 'a.nut')
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-loglevel', 'error',
           '-init_hw_device', 'vaapi=va:%s' % encoder.DEFAULT_DEVICE, '-filter_hw_device', 'va',
           '-f', 'lavfi', '-i', 'testsrc2=s=1920x1080:r=%d' % fps, '-frames:v', str(frames),
           '-vf', 'format=bgr0,' + encoder.VAAPI_VF, '-fps_mode', 'cfr',   # BGRx in, as the sender
           *encoder.vaapi_args(fps, 40, keyframe_s, **rc), '-map', '0:v',
           '-f', 'tee', '[f=h264]%s|[f=nut:%s]%s' % (h264, ':'.join(
               '%s=%s' % (k.lstrip('-'), v) for k, v in zip(encoder.NUT_MUX_OPTS[::2],
                                                           encoder.NUT_MUX_OPTS[1::2])), nutf)]
    subprocess.run(cmd, check=True)
    with open(h264, 'rb') as f:
        sp = AccessUnitSplitter()
        aus = sp.feed(f.read()) + sp.flush()
    with open(nutf, 'rb') as f:
        return aus, f.read()


def demux(data, chunker):
    d, out, started, i = NutDemuxer(), [], 0, 0
    while i < len(data):
        n = chunker()
        pk, st = d.feed(data[i:i + n])
        out += pk
        started += st
        i += n
    return out, started, d


class NutAgainstAnnexB(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.aus, cls.nut = encode_both(cls.tmp.name, rc='cqp', qp=22)
        cls.aus_cbr, cls.nut_cbr = encode_both(cls.tmp.name, frames=60)  # default CBR, with filler

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, aus, data, chunker):
        pkts, started, d = demux(data, chunker)
        self.assertEqual(len(pkts), len(aus))
        self.assertEqual(started, len(aus))
        for k, ((payload, key), au) in enumerate(zip(pkts, aus)):
            self.assertEqual(payload, au, 'AU %d differs' % k)
            self.assertEqual(key, is_idr(au), 'key flag of AU %d' % k)
        self.assertIsNone(d.pending)

    def test_whole_file(self):
        self.check(self.aus, self.nut, lambda: len(self.nut))

    def test_pipe_sized_chunks(self):
        self.check(self.aus, self.nut, lambda: 65536)

    def test_random_chunks(self):
        rng = random.Random(7)
        self.check(self.aus, self.nut, lambda: rng.randint(1, 20000))

    def test_byte_by_byte_prefix(self):
        # every split point inside headers and the first AUs
        n = 30
        cut = 0
        d, pk = NutDemuxer(), []
        for b in self.nut:
            got, _ = d.feed(bytes([b]))
            pk += got
            cut += 1
            if len(pk) >= n:
                break
        self.assertEqual([p for p, _ in pk[:n]], self.aus[:n])

    def test_cbr_with_filler(self):
        self.check(self.aus_cbr, self.nut_cbr, lambda: 65536)

    def test_aud_first_and_idr_keyed(self):
        pkts, _, _ = demux(self.nut, lambda: 65536)
        self.assertTrue(all(p[:5] in (b'\x00\x00\x00\x01\x09',) or p[:4] == b'\x00\x00\x01\x09'
                            for p, _ in pkts))
        self.assertTrue(pkts[0][1])

    def test_rejects_non_nut(self):
        with self.assertRaises(NutError):
            NutDemuxer().feed(b'\x00\x00\x00\x01\x09' + b'x' * 40)

    def test_file_id_split(self):
        d = NutDemuxer()
        self.assertEqual(d.feed(FILE_ID[:5]), ([], 0))
        self.assertEqual(d.feed(FILE_ID[5:]), ([], 0))


if __name__ == '__main__':
    unittest.main()
