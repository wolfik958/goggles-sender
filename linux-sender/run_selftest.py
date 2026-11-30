#!/usr/bin/env python3
"""Run the reference third_party/eyepiece-pc/selftest.py, unchanged, against this sender.

selftest.py does `import eyepiece_pc` and then calls eyepiece_pc.run(Namespace)
and eyepiece_pc.find_ffmpeg(). The Windows eyepiece_pc.py cannot be imported
here (it needs an `orchestrator/_paths` module that is not part of the
reference drop, and it drives NVENC/AMF/QSV + ddagrab). So before selftest is
loaded, a stand-in module named `eyepiece_pc` is put in sys.modules:

  run(args)      -> linux-sender sender.run(args) (test source, h264_vaapi)
  find_ffmpeg()  -> a temp dir with `ffmpeg` and `ffprobe.exe` symlinks, because
                    selftest looks for ffprobe as with_name('ffprobe.exe')

selftest.py's own FakeReceiver, protocol checks and ffprobe checks then run
exactly as written. Its default --fps is 100 (the reference's GPU default);
this wrapper passes --fps 60 unless you give --fps yourself.

    python3 run_selftest.py                  # = selftest.py --fps 60 (300 frames)
    python3 run_selftest.py --frames 600

Note: selftest.py writes its capture to third_party/work/selftest.h264.
"""
import argparse
import os
import runpy
import shutil
import sys
import tempfile
import types
from pathlib import Path

import _ref
import sender

SELFTEST = _ref.REF_DIR / 'selftest.py'


def make_shim():
    bindir = Path(tempfile.mkdtemp(prefix='goggles-selftest-'))
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        raise SystemExit('ffmpeg and ffprobe are needed')
    os.symlink(ffmpeg, bindir / 'ffmpeg')
    os.symlink(ffprobe, bindir / 'ffprobe.exe')

    def run(args):
        ns = argparse.Namespace(**vars(args))
        ns.ffmpeg = ffmpeg
        return sender.run(ns)

    mod = types.ModuleType('eyepiece_pc')
    mod.__doc__ = 'linux-sender stand-in for the reference eyepiece_pc (see run_selftest.py)'
    mod.run = run
    mod.find_ffmpeg = lambda explicit=None: str(bindir / 'ffmpeg')
    mod.WIDTH, mod.HEIGHT = sender.WIDTH, sender.HEIGHT
    return mod, bindir


def main():
    argv = sys.argv[1:]
    if not any(a == '--fps' or a.startswith('--fps=') for a in argv):
        argv = ['--fps', '60'] + argv
    mod, bindir = make_shim()
    sys.modules['eyepiece_pc'] = mod
    sys.argv = [str(SELFTEST)] + argv
    try:
        runpy.run_path(str(SELFTEST), run_name='__main__')
    finally:
        shutil.rmtree(bindir, ignore_errors=True)


if __name__ == '__main__':
    main()
