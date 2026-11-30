"""ffmpeg h264_vaapi command for the goggles' decoder.

Constraints, matched to the reference sender's _encoder_args():
  * 1920x1080, CFR (input is a fixed-rate raw pipe, -fps_mode cfr on output)
  * High profile, level 5.1 (as the reference)
  * refs=1, no B-frames (-bf 0; vaapi then writes max_num_ref_frames=1)
  * single slice per picture (-slices 1)
  * AUD before every picture (-aud 1) - annexb.AccessUnitSplitter needs it
  * IDR every keyframe_s seconds: -g fps*keyframe_s, idr_interval 0 (every
    GOP start is an IDR, with SPS+PPS), forced on a fixed frame period
  * rate control (default: CBR at mbit, VBV = 2 frames, same formula as the
    reference); see rc_args() for --rc vbr/cqp and --vbv-frames
  * low latency: async_depth 1 (no encode pipelining), flush every packet
  * raw Annex-B H.264 on stdout
Colour conversion BGRx -> NV12 (BT.709, limited range) runs on the GPU
(hwupload + scale_vaapi) and is signalled as such in the SPS VUI.
"""
import re
import subprocess

WIDTH, HEIGHT = 1920, 1080
DEFAULT_DEVICE = '/dev/dri/renderD128'
# upload + BGRx -> NV12 BT.709 limited range on the GPU
VAAPI_VF = ('hwupload,scale_vaapi=w=%d:h=%d:format=nv12:out_color_matrix=bt709:out_range=tv:'
            'out_color_primaries=bt709:out_color_transfer=bt709' % (WIDTH, HEIGHT))
FRAMINGS = ('annexb', 'nut')
# NUT on a pipe: no growing index (endless stream). Syncpoints stay at the
# default ('-syncpoints none' is an experimental feature in ffmpeg); they are
# small startcode packets before keyframes that the demuxer skips.
NUT_MUX_OPTS = ['-write_index', '0']
RC_MODES = ('cbr', 'vbr', 'cqp')
DEFAULT_RC = 'cbr'
DEFAULT_VBV_FRAMES = 2


def vbv_bits(fps, mbit, vbv_frames=DEFAULT_VBV_FRAMES):
    """VBV buffer: vbv_frames frames' worth of bits at the target rate (min 200 kbit).
    It caps the largest picture, i.e. the IDR: 2 frames at 40 Mbit/s, 100 fps = 100 KB."""
    return max(mbit * 1_000_000 * vbv_frames // fps, 200_000)


def rc_args(fps, mbit, rc=DEFAULT_RC, vbv_frames=DEFAULT_VBV_FRAMES, qp=None):
    """ffmpeg rate-control options.

    cbr: constant bitrate at mbit (the encoder pads with filler NALs), VBV vbv_frames.
    vbr: target and peak bitrate mbit, same VBV; no padding.
    cqp: fixed QP for every picture (IDR and P alike: h264_vaapi uses qp for I
         frames too unless -i_qfactor is set); mbit and VBV do not apply.
    """
    if rc not in RC_MODES:
        raise ValueError('rc must be one of %s' % ', '.join(RC_MODES))
    if rc == 'cqp':
        if qp is None or not 1 <= qp <= 51:
            raise ValueError('--rc cqp needs --qp 1..51')
        return ['-rc_mode', 'CQP', '-qp', str(qp)]
    bitrate = mbit * 1_000_000
    vbv = vbv_bits(fps, mbit, vbv_frames)
    return ['-rc_mode', rc.upper(), '-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(vbv)]


def vaapi_args(fps, mbit, keyframe_s, rc=DEFAULT_RC, vbv_frames=DEFAULT_VBV_FRAMES, qp=None):
    period = fps * keyframe_s
    return [
        '-c:v', 'h264_vaapi',
        '-profile:v', 'high', '-level', '5.1',
        *rc_args(fps, mbit, rc, vbv_frames, qp),
        '-bf', '0', '-refs', '1', '-slices', '1',
        '-g', str(period), '-idr_interval', '0',
        '-force_key_frames', 'expr:not(mod(n,%d))' % period,
        '-aud', '1', '-sei', '0',
        '-async_depth', '1',
        # signal what scale_vaapi produced: BT.709, limited range (otherwise the
        # RGB input's properties leak through as full-range, matrix 0 = GBR)
        '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv',
    ]


UNSUPPORTED = re.compile(r'Driver does not support \S+ RC mode \(supported modes: ([^)]*)\)')


def probe_rc(ffmpeg='ffmpeg', device=DEFAULT_DEVICE, rc=DEFAULT_RC, qp=None):
    """Encode one small test frame with this rate-control mode.

    Returns None if the driver accepts it, else a one-line reason, e.g.
    "driver supports only: CQP, CBR, VBR". radeonsi on Renoir accepts CQP,
    CBR and VBR and rejects ICQ, QVBR and AVBR."""
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error',
           '-init_hw_device', 'vaapi=va:%s' % device, '-filter_hw_device', 'va',
           '-f', 'lavfi', '-i', 'testsrc2=s=256x144:r=30', '-frames:v', '1',
           '-vf', 'hwupload,scale_vaapi=format=nv12',
           '-c:v', 'h264_vaapi', '-profile:v', 'high',
           *rc_args(30, 1, rc, DEFAULT_VBV_FRAMES, qp if qp is not None else 26),
           '-f', 'null', '-']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 'probe failed: %s' % e
    if r.returncode == 0:
        return None
    m = UNSUPPORTED.search(r.stderr)
    if m:
        return 'driver supports only: %s' % m.group(1)
    tail = r.stderr.strip().splitlines()
    return 'probe encode failed: %s' % (tail[-1] if tail else 'exit %d' % r.returncode)


def command(ffmpeg='ffmpeg', fps=60, mbit=40, keyframe_s=1, device=DEFAULT_DEVICE,
            input_pix_fmt='bgr0', frames=0, out='pipe:1', loglevel='error',
            rc=DEFAULT_RC, vbv_frames=DEFAULT_VBV_FRAMES, qp=None, framing='annexb'):
    """framing: 'annexb' = raw H.264 on stdout (AU end known only at the next
    AUD); 'nut' = the same packets in NUT frames, which carry their size."""
    if framing not in FRAMINGS:
        raise ValueError('framing must be one of %s' % ', '.join(FRAMINGS))
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', loglevel,
           '-init_hw_device', 'vaapi=va:%s' % device, '-filter_hw_device', 'va',
           '-fflags', 'nobuffer', '-probesize', '32', '-analyzeduration', '0',
           '-f', 'rawvideo', '-pix_fmt', input_pix_fmt, '-video_size', '%dx%d' % (WIDTH, HEIGHT),
           '-framerate', str(fps), '-i', 'pipe:0',
           '-vf', VAAPI_VF,
           '-r', str(fps), '-fps_mode', 'cfr', '-an']
    cmd += vaapi_args(fps, mbit, keyframe_s, rc, vbv_frames, qp)
    cmd += ['-flush_packets', '1']
    if frames:
        cmd += ['-frames:v', str(frames)]
    if framing == 'nut':
        return cmd + ['-f', 'nut', *NUT_MUX_OPTS, out]
    return cmd + ['-f', 'h264', out]
