"""ffmpeg h264_vaapi command for the goggles' decoder.

Constraints, matched to the reference sender's _encoder_args():
  * 1920x1080, CFR (input is a fixed-rate raw pipe, -fps_mode cfr on output)
  * High profile, level 5.1 (as the reference)
  * refs=1, no B-frames (-bf 0; vaapi then writes max_num_ref_frames=1)
  * single slice per picture (-slices 1)
  * AUD before every picture (-aud 1) - annexb.AccessUnitSplitter needs it
  * IDR every keyframe_s seconds: -g fps*keyframe_s, idr_interval 0 (every
    GOP start is an IDR, with SPS+PPS), forced on a fixed frame period
  * CBR at mbit, VBV = 2 frames (same formula as the reference)
  * low latency: async_depth 1 (no encode pipelining), flush every packet
  * raw Annex-B H.264 on stdout
Colour conversion BGRx -> NV12 (BT.709, limited range) runs on the GPU
(hwupload + scale_vaapi) and is signalled as such in the SPS VUI.
"""
WIDTH, HEIGHT = 1920, 1080
DEFAULT_DEVICE = '/dev/dri/renderD128'


def vaapi_args(fps, mbit, keyframe_s):
    bitrate = mbit * 1_000_000
    vbv = max(bitrate * 2 // fps, 200_000)
    period = fps * keyframe_s
    return [
        '-c:v', 'h264_vaapi',
        '-profile:v', 'high', '-level', '5.1',
        '-rc_mode', 'CBR', '-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(vbv),
        '-bf', '0', '-refs', '1', '-slices', '1',
        '-g', str(period), '-idr_interval', '0',
        '-force_key_frames', 'expr:not(mod(n,%d))' % period,
        '-aud', '1', '-sei', '0',
        '-async_depth', '1',
        # signal what scale_vaapi produced: BT.709, limited range (otherwise the
        # RGB input's properties leak through as full-range, matrix 0 = GBR)
        '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv',
    ]


def command(ffmpeg='ffmpeg', fps=60, mbit=40, keyframe_s=1, device=DEFAULT_DEVICE,
            input_pix_fmt='bgr0', frames=0, out='pipe:1', loglevel='error'):
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', loglevel,
           '-init_hw_device', 'vaapi=va:%s' % device, '-filter_hw_device', 'va',
           '-fflags', 'nobuffer', '-probesize', '32', '-analyzeduration', '0',
           '-f', 'rawvideo', '-pix_fmt', input_pix_fmt, '-video_size', '%dx%d' % (WIDTH, HEIGHT),
           '-framerate', str(fps), '-i', 'pipe:0',
           '-vf', ('hwupload,scale_vaapi=w=%d:h=%d:format=nv12:out_color_matrix=bt709:out_range=tv:'
                   'out_color_primaries=bt709:out_color_transfer=bt709' % (WIDTH, HEIGHT)),
           '-r', str(fps), '-fps_mode', 'cfr', '-an']
    cmd += vaapi_args(fps, mbit, keyframe_s)
    cmd += ['-flush_packets', '1']
    if frames:
        cmd += ['-frames:v', str(frames)]
    return cmd + ['-f', 'h264', out]
