"""Set the colour signalling in an H.264 SPS (VUI video_signal_type).

vah264enc (GStreamer VA) writes VUI timing but no video_signal_type, so a
decoder has to guess range and matrix. ffmpeg's h264_vaapi path signals
BT.709 limited range (encoder -colorspace/-color_range options); this module
gives the GStreamer path the same SPS bits.

Every SPS field is copied bit for bit; only video_signal_type in the VUI is
inserted/replaced (video_format 5 = unspecified, as ffmpeg writes it). If the
SPS has no VUI, a VUI with just the signal type is appended. The result is
checked against ffmpeg's h264_metadata bitstream filter in test_h264vui.py.
"""

import re

BT709_LIMITED = dict(video_format=5, full_range=0, primaries=1, transfer=1, matrix=1)
HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def unescape(ebsp):
    """NAL payload -> RBSP (drop emulation-prevention 0x03 after 00 00)."""
    out, zeros = bytearray(), 0
    for b in ebsp:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def escape(rbsp):
    out, zeros = bytearray(), 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


class _R:
    def __init__(self, data):
        self.d, self.p = data, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            if self.p >= len(self.d) * 8:
                raise ValueError('SPS truncated')
            v = (v << 1) | ((self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError('bad exp-golomb')
        return (1 << z) - 1 + self.u(z)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


class _W:
    def __init__(self):
        self.bits = []

    def u(self, n, v):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def copy(self, r, start, end):
        for p in range(start, end):
            self.bits.append((r.d[p >> 3] >> (7 - (p & 7))) & 1)

    def rbsp(self):
        bits = self.bits + [1]                     # rbsp_stop_one_bit
        bits += [0] * (-len(bits) % 8)
        return bytes(int(''.join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))


def _scaling_list(r, size):
    last = nxt = 8
    for _ in range(size):
        if nxt:
            nxt = (last + r.se() + 256) % 256
        last = nxt or last


def _payload_end(r):
    """Bit position of the rbsp_stop_one_bit."""
    d = r.d
    i = len(d) - 1
    while i >= 0 and d[i] == 0:
        i -= 1
    if i < 0:
        raise ValueError('SPS without stop bit')
    b, bit = d[i], 0
    while not (b >> bit) & 1:
        bit += 1
    return i * 8 + (7 - bit)


def set_signal_type(sps_nal, video_format=5, full_range=0, primaries=1, transfer=1, matrix=1):
    """sps_nal: NAL unit bytes starting with the NAL header (no start code).
    Returns the rewritten NAL (same header byte)."""
    if sps_nal[0] & 0x1F != 7:
        raise ValueError('not an SPS')
    r = _R(unescape(sps_nal[1:]))
    profile = r.u(8)
    r.u(16)                                         # constraint flags, level
    r.ue()                                          # sps id
    if profile in HIGH_PROFILES:
        chroma = r.ue()                             # chroma_format_idc
        if chroma == 3:
            r.u(1)
        r.ue()
        r.ue()                                      # bit depths
        r.u(1)
        if r.u(1):                                  # seq_scaling_matrix_present
            for i in range(12 if chroma == 3 else 8):
                if r.u(1):
                    _scaling_list(r, 16 if i < 6 else 64)
    r.ue()                                          # log2_max_frame_num_minus4
    poc = r.ue()
    if poc == 0:
        r.ue()
    elif poc == 1:
        r.u(1)
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    r.ue()                                          # max_num_ref_frames
    r.u(1)
    r.ue()
    r.ue()                                          # width/height in MBs
    if not r.u(1):                                  # frame_mbs_only
        r.u(1)
    r.u(1)                                          # direct_8x8_inference
    if r.u(1):                                      # frame_cropping
        for _ in range(4):
            r.ue()
    end = _payload_end(r)
    w = _W()
    vui_flag_pos = r.p
    w.copy(r, 0, vui_flag_pos)
    w.u(1, 1)                                       # vui_parameters_present_flag
    has_vui = r.u(1)
    if has_vui:
        start = r.p
        if r.u(1):                                  # aspect_ratio_info_present
            if r.u(8) == 255:
                r.u(32)
        if r.u(1):                                  # overscan_info_present
            r.u(1)
        w.copy(r, start, r.p)
        if r.u(1):                                  # existing video_signal_type: drop it
            r.u(4)
            if r.u(1):
                r.u(24)
    else:
        w.u(2, 0)                                   # no aspect ratio, no overscan
    w.u(1, 1)
    w.u(3, video_format)
    w.u(1, full_range)
    w.u(1, 1)                                       # colour_description_present
    w.u(8, primaries)
    w.u(8, transfer)
    w.u(8, matrix)
    if has_vui:
        w.copy(r, r.p, end)                         # chroma loc, timing, HRD, bitstream_restriction
    else:
        w.u(5, 0)                                   # chroma_loc, timing, nal_hrd, vcl_hrd, bitstream_restriction
    return sps_nal[:1] + escape(w.rbsp())


START_CODE = re.compile(rb'\x00\x00\x00\x01|\x00\x00\x01')


def patch_au(au, **kw):
    """Rewrite every SPS (NAL 7) in an Annex-B access unit; all other bytes,
    start codes included, are kept as they are."""
    ms = list(START_CODE.finditer(au))
    if not any(m.end() < len(au) and au[m.end()] & 0x1F == 7 for m in ms):
        return au
    out = bytearray(au[:ms[0].start()])
    for k, m in enumerate(ms):
        end = ms[k + 1].start() if k + 1 < len(ms) else len(au)
        nal = au[m.end():end]
        if nal and nal[0] & 0x1F == 7:
            nal = set_signal_type(nal, **(kw or BT709_LIMITED))
        out += au[m.start():m.end()] + nal
    return bytes(out)
