"""Split an H.264 Annex-B elementary stream into access units.

The encoder is asked to emit an access unit delimiter (AUD, NAL type 9) before
every picture (`-aud 1`). Each yielded access unit starts with its AUD and
keeps every following NAL (SPS/PPS on keyframes, then the slice) - a complete,
standard Annex-B access unit the goggles' hardware decoder accepts.

Approach adapted from Ammaar-Alam/goggles-bridge goggles_bridge/annexb.py
(GPL-3.0); here the AUD is kept, not stripped.
"""
import re

_AUD = re.compile(rb'\x00\x00\x00\x01\x09|\x00\x00\x01\x09')
_START = re.compile(rb'\x00\x00\x00\x01|\x00\x00\x01')


def nal_types(au):
    """Return the list of NAL unit types in an access unit."""
    types = []
    for m in _START.finditer(au):
        i = m.end()
        if i < len(au):
            types.append(au[i] & 0x1F)
    return types


def is_idr(au):
    """True if the access unit holds an IDR picture (NAL type 5)."""
    return 5 in nal_types(au)


class AccessUnitSplitter:
    """Feed raw encoder bytes, get back whole access units."""

    def __init__(self, max_au_bytes=4 * 1024 * 1024):
        self.max = max_au_bytes
        self.buf = bytearray()

    def feed(self, data):
        self.buf.extend(data)
        starts = [m.start() for m in _AUD.finditer(self.buf)]
        units = []
        if not starts:
            if len(self.buf) > self.max:
                raise ValueError('no AUD found; is -aud 1 set?')
            return units
        # bytes before the first AUD cannot start an AU; drop them
        if starts[0] > 0:
            del self.buf[:starts[0]]
            starts = [s - starts[0] for s in starts]
        for a, b in zip(starts, starts[1:]):
            au = bytes(self.buf[a:b])
            if len(au) > self.max:
                raise ValueError('access unit exceeds %d bytes' % self.max)
            units.append(au)
        # keep the last (possibly incomplete) AU in the buffer
        if len(starts) > 1:
            del self.buf[:starts[-1]]
        return units

    def flush(self):
        if self.buf and _AUD.match(self.buf):
            au = bytes(self.buf)
            self.buf.clear()
            return [au]
        self.buf.clear()
        return []
