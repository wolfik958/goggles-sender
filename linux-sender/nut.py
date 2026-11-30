"""Minimal incremental NUT demuxer: just enough to read ffmpeg's `-f nut` output.

Why: with raw Annex-B on stdout an access unit is only known to be complete
when the next one's AUD arrives, so every AU waits ~one frame. NUT frames
carry their size, so each AU can be sent the moment its last byte is read.
ffmpeg's NUT muxer stores the encoder's packet bytes unchanged, so the
payload is exactly the Annex-B AU (AUD, SPS/PPS on IDR, slice) that the
`-f h264` path produces; the wire protocol does not change.

Follows the NUT spec (libnut docs/nut.txt) and ffmpeg's nutdec.c:
  * file id string, then packets
  * startcode packets ('N' + 7 bytes): forward_ptr [+ header checksum when
    > 4096], body incl. 4-byte checksum. The main header gives the 256-entry
    frame-code table and elision headers; stream/info/syncpoint/index
    packets are skipped.
  * frame packets: frame_code byte, optional coded fields, payload
Checksums are not verified (local pipe from our own ffmpeg). Side/meta data
(FLAG_SM_DATA) is not supported and raises.
"""

FILE_ID = b'nut/multimedia container\x00'
MAIN_STARTCODE = 0x4E4D7A561F5F04AD

FLAG_KEY = 1
FLAG_EOR = 2
FLAG_CODED_PTS = 8
FLAG_STREAM_ID = 16
FLAG_SIZE_MSB = 32
FLAG_CHECKSUM = 64
FLAG_RESERVED = 128
FLAG_SM_DATA = 256
FLAG_HEADER_IDX = 1024
FLAG_MATCH_TIME = 2048
FLAG_CODED = 4096
FLAG_INVALID = 8192


class NutError(ValueError):
    pass


class _More(Exception):
    """Not enough bytes buffered yet."""


class _Cursor:
    def __init__(self, buf, pos=0, end=None):
        self.buf, self.p = buf, pos
        self.end = len(buf) if end is None else end

    def need(self, n):
        if self.p + n > self.end:
            raise _More

    def byte(self):
        self.need(1)
        b = self.buf[self.p]
        self.p += 1
        return b

    def take(self, n):
        self.need(n)
        out = bytes(self.buf[self.p:self.p + n])
        self.p += n
        return out

    def v(self):
        val = 0
        while True:
            b = self.byte()
            val = (val << 7) | (b & 0x7F)
            if not b & 0x80:
                return val

    def s(self):
        t = self.v() + 1
        return -(t >> 1) if t & 1 else t >> 1


class NutDemuxer:
    """feed(bytes) -> (packets, frames_started).

    packets: complete frames as (payload bytes, key flag), in order.
    frames_started: frame headers parsed during this call (for a payload that
    spans several feeds, it counts when its header arrives) - lets the caller
    timestamp the first byte of each AU.
    """

    def __init__(self):
        self.buf = bytearray()
        self.got_id = False
        self.codes = None             # 256 x (flags, stream, mul, lsb, pts_delta, res, header_idx)
        self.header_len = [0]
        self.headers = [b'']
        self.max_distance = 32768
        self.pending = None           # parsed frame header waiting for its payload
        self.frames = 0

    def feed(self, data):
        self.buf += data
        out, started = [], 0
        c = _Cursor(self.buf)
        while True:
            mark = c.p
            try:
                if self.pending is not None:
                    size, prefix, key = self.pending
                    payload = c.take(size)
                    self.pending = None
                    out.append((prefix + payload, key))
                    self.frames += 1
                    continue
                if not self.got_id:
                    if c.take(len(FILE_ID)) != FILE_ID:
                        raise NutError('not a NUT stream (bad file id)')
                    self.got_id = True
                    continue
                c.need(1)
                if self.buf[c.p] == 0x4E:                       # 'N': startcode packet
                    code = int.from_bytes(c.take(8), 'big')
                    fwd = c.v()
                    if fwd > 4096:
                        c.take(4)                               # header checksum
                    body = c.take(fwd)
                    if code == MAIN_STARTCODE:
                        self._main_header(body)
                    continue
                self.pending = self._frame_header(c)
                started += 1
            except _More:
                c.p = mark
                break
        del self.buf[:c.p]
        return out, started

    # -- headers -----------------------------------------------------------
    def _main_header(self, body):
        c = _Cursor(body)
        try:
            version = c.v()
            if version > 3:
                c.v()                                           # minor version
            streams = c.v()
            if streams < 1:
                raise NutError('NUT main header: no streams')
            self.max_distance = min(c.v(), 65536)
            for _ in range(c.v()):                              # time bases
                c.v()
                c.v()
            codes = [None] * 256
            pts, mul, stream, head_idx = 0, 1, 0, 0
            i = 0
            while i < 256:
                flags, fields = c.v(), c.v()
                if fields > 0:
                    pts = c.s()
                if fields > 1:
                    mul = c.v()
                if fields > 2:
                    stream = c.v()
                size = c.v() if fields > 3 else 0
                res = c.v() if fields > 4 else 0
                count = c.v() if fields > 5 else mul - size
                if fields > 6:
                    c.s()                                       # match time delta
                if fields > 7:
                    head_idx = c.v()
                for _ in range(fields - 8):
                    c.v()
                if count <= 0 or count > 256 - (i <= 0x4E) - i:
                    raise NutError('NUT main header: bad frame code count')
                j = 0
                while j < count:
                    if i == 0x4E:
                        codes[i] = (FLAG_INVALID, 0, 1, 0, 0, 0, 0)
                        i += 1
                        continue
                    codes[i] = (flags, stream, mul, size + j, pts, res, head_idx)
                    i += 1
                    j += 1
            header_len, headers = [0], [b'']
            if len(body) > c.p + 4:                             # elision headers
                n = c.v() + 1
                for _ in range(1, n):
                    ln = c.v()
                    header_len.append(ln)
                    headers.append(c.take(ln))
        except _More:
            raise NutError('NUT main header truncated')
        self.codes, self.header_len, self.headers = codes, header_len, headers

    def _frame_header(self, c):
        if self.codes is None:
            raise NutError('NUT frame before the main header')
        flags, _stream, mul, size, _pts, res, head_idx = self.codes[c.byte()]
        if flags & FLAG_INVALID:
            raise NutError('NUT: invalid frame code')
        if flags & FLAG_CODED:
            flags ^= c.v()
        if flags & FLAG_STREAM_ID:
            c.v()
        if flags & FLAG_CODED_PTS:
            c.v()
        if flags & FLAG_SIZE_MSB:
            size += mul * c.v()
        if flags & FLAG_MATCH_TIME:
            c.s()
        if flags & FLAG_HEADER_IDX:
            head_idx = c.v()
        if flags & FLAG_RESERVED:
            res = c.v()
        for _ in range(res):
            c.v()
        if head_idx >= len(self.header_len):
            raise NutError('NUT: bad elision header index')
        if size > 4096:
            head_idx = 0
        size -= self.header_len[head_idx]
        if flags & FLAG_CHECKSUM:
            c.take(4)
        if flags & FLAG_SM_DATA:
            raise NutError('NUT: side/meta data in a frame is not supported')
        return size, self.headers[head_idx], bool(flags & FLAG_KEY)
