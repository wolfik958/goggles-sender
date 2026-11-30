"""Eyepiece wire protocol (PC side).

One TCP connection on 127.0.0.1:42420, carried over USB by
`adb forward tcp:42420 tcp:42420`. Video goes PC -> goggles; head pose and
stats come back on the same socket. Every message is an 8-byte little-endian
header ('E' 'P' type flags u32 len) followed by the payload.

Grounded in grom-labs/natartos PR #5 mods/eyepiece/bridge/proto.h (AGPL-3.0).
"""
import struct

EP_PORT = 42420
EP_VERSION = 1
EP_MAX_PAYLOAD = 4 << 20

# PC -> goggles
EP_VIDEO = 0x01   # ep_video_t + Annex-B access unit; flags bit0 = keyframe
EP_PING = 0x02    # u64 t_pc_us
EP_CTRL = 0x03    # u8 op
EP_STREAM = 0x04  # ep_stream_t: width,height,codec,fps (before any video)
# goggles -> PC
EP_POSE = 0x81    # ep_pose_t
EP_PONG = 0x82    # u64 t_pc_us, u64 t_dev_us
EP_LOG = 0x83     # UTF-8 text
EP_FRAME = 0x84   # ep_frame_t
EP_INFO = 0x85    # ep_info_t

EP_FLAG_KEY = 0x01

EP_CODEC_H264 = 0
EP_CODEC_HEVC = 1

EP_OP_RECENTER = 1
EP_OP_QUIT = 2
EP_OP_HEADTRACK = 3

_HDR = struct.Struct('<BBBBI')          # magic0, magic1, type, flags, len
HDR_SIZE = _HDR.size                     # 8
_VIDEO = struct.Struct('<QBBBB')         # pts_us, codec, rsv[3]
_STREAM = struct.Struct('<HHBBH')        # width, height, codec, fps, rsv
_POSE = struct.Struct('<QfffBBH')        # t_dev_us, yaw, pitch, roll, active, source, rsv
_FRAME = struct.Struct('<QQQIIII')       # pts, t_recv, t_shown, decode_us, convert_us, queue_depth, dropped
_INFO = struct.Struct('<IHHBBH')         # version, fb_w, fb_h, decoder, headtrack, rsv


def header(msg_type, length, flags=0):
    return _HDR.pack(ord('E'), ord('P'), msg_type, flags, length)


def stream_msg(width, height, fps, codec=EP_CODEC_H264):
    body = _STREAM.pack(width, height, codec, fps, 0)
    return header(EP_STREAM, len(body)) + body


def video_msg(access_unit, pts_us, keyframe, codec=EP_CODEC_H264):
    meta = _VIDEO.pack(pts_us & 0xFFFFFFFFFFFFFFFF, codec, 0, 0, 0)
    body = meta + bytes(access_unit)
    flags = EP_FLAG_KEY if keyframe else 0
    return header(EP_VIDEO, len(body), flags) + body


def ping_msg(t_pc_us):
    body = struct.pack('<Q', t_pc_us & 0xFFFFFFFFFFFFFFFF)
    return header(EP_PING, len(body)) + body


def ctrl_msg(op, arg=None):
    body = struct.pack('<B', op) + (struct.pack('<B', arg) if arg is not None else b'')
    return header(EP_CTRL, len(body)) + body


class Reader:
    """Incremental parser for the goggles -> PC direction."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        """Append bytes, yield (msg_type, flags, payload) for each complete message."""
        self.buf.extend(data)
        out = []
        while len(self.buf) >= HDR_SIZE:
            m0, m1, mtype, flags, length = _HDR.unpack_from(self.buf, 0)
            if m0 != ord('E') or m1 != ord('P'):
                # resync: drop one byte and retry
                del self.buf[0]
                continue
            if length > EP_MAX_PAYLOAD:
                raise ValueError('EP payload too large: %d' % length)
            if len(self.buf) < HDR_SIZE + length:
                break
            payload = bytes(self.buf[HDR_SIZE:HDR_SIZE + length])
            del self.buf[:HDR_SIZE + length]
            out.append((mtype, flags, payload))
        return out


def parse_pose(payload):
    t_dev_us, yaw, pitch, roll, active, source, _ = _POSE.unpack(payload)
    return dict(t_dev_us=t_dev_us, yaw=yaw, pitch=pitch, roll=roll,
                active=active, source=source)


def parse_frame(payload):
    (pts, t_recv, t_shown, decode_us, convert_us,
     queue_depth, dropped) = _FRAME.unpack(payload)
    return dict(pts=pts, t_recv=t_recv, t_shown=t_shown, decode_us=decode_us,
                convert_us=convert_us, queue_depth=queue_depth, dropped=dropped)


def parse_info(payload):
    version, fb_w, fb_h, decoder, headtrack, _ = _INFO.unpack(payload)
    return dict(version=version, fb_w=fb_w, fb_h=fb_h, decoder=decoder,
                headtrack=headtrack)
