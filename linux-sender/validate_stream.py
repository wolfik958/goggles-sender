#!/usr/bin/env python3
"""Check a received Annex-B H.264 file against the goggles' stream constraints.

Uses ffmpeg's trace_headers bitstream filter (every NAL header, per access
unit) plus ffprobe, and cross-checks the AU count with annexb's own splitter:

  * every access unit starts with an AUD (NAL 9)
  * exactly one slice per picture
  * no B slices; SPS max_num_ref_frames == 1; slices use 1 L0 reference
  * no reordering (max_num_reorder_frames 0, POC type 2 or reorder-free)
  * every IDR carries SPS + PPS in the same AU; IDR period == --gop
  * 1920x1080 (crop), High profile, level 5.1, VUI fixed 60 fps
  * BT.709 limited-range colour signalled
  * ffprobe: 1920x1080, refs=1, has_b_frames=0, decodes every AU

    python3 validate_stream.py rx.h264 [--gop 60] [--fps 60] [--json]
"""
import argparse
import json
import re
import subprocess
import sys
from collections import Counter

import _ref  # noqa: F401
from annexb import AccessUnitSplitter, nal_types

LINE = re.compile(r'^\[trace_headers @ [^\]]+\] (?:(\d+)\s+(\S+)\s+[01]+ = (-?\d+)|(.+))$')
B_SLICES = {1, 6}
I_SLICES = {2, 7}
P_SLICES = {0, 5}


def trace(path):
    """Return the stream as access units, each {'nals': [{'type': n, fields...}]}.

    NALs are grouped at every AUD, not by ffmpeg's raw-h264 parser packets: that
    parser merges a picture into the previous packet after a CBR filler NAL
    (type 12), which would misreport AU boundaries the sender never produced.
    A unit that does not start with an AUD (data before the first AUD) is kept
    as its own entry so it is reported.
    """
    r = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-i', path, '-c', 'copy',
                        # drop CBR filler (NAL 12) first: trace_headers logs every
                        # filler byte, which on an idle desktop is most of the stream
                        '-bsf:v', 'filter_units=remove_types=12,trace_headers', '-f', 'null', '-'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit('ffmpeg trace_headers failed:\n' + r.stderr[-2000:])
    units, cur, nal, in_extradata = [], None, None, False
    for line in r.stderr.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        if m.group(4) is not None:
            title = m.group(4)
            if title == 'Extradata':
                in_extradata = True
            elif title.startswith('Packet:'):
                in_extradata = False
            nal = None
            continue
        if in_extradata:
            continue
        name, val = m.group(2), int(m.group(3))
        if name == 'nal_unit_type':
            nal = dict(type=val)
            if val == 9 or cur is None:
                cur = dict(nals=[])
                units.append(cur)
            cur['nals'].append(nal)
        elif nal is not None:
            nal.setdefault(name, val)       # first occurrence wins (slice header fields)
    return units


def ffprobe(path):
    r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                        '-show_entries', 'stream=codec_name,profile,level,width,height,refs,has_b_frames,'
                        'r_frame_rate,pix_fmt,color_range,color_space,nb_read_frames:frame=pict_type',
                        '-of', 'json', path], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit('ffprobe failed: ' + r.stderr[-1000:])
    d = json.loads(r.stdout)
    st = d['streams'][0]
    st['pict_types'] = dict(Counter(f.get('pict_type') for f in d.get('frames', [])))
    return st


def annexb_scan(path):
    """AU count and filler-NAL stats from annexb's own splitter (bytes as sent)."""
    sp = AccessUnitSplitter(max_au_bytes=16 << 20)
    n = fill_aus = misplaced = 0
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(1 << 20)
            aus = sp.feed(chunk) if chunk else sp.flush()
            for au in aus:
                n += 1
                types = nal_types(au)
                fill_aus += 12 in types
                misplaced += 12 in types and types[-1] != 12
            if not chunk:
                break
    return n, fill_aus, misplaced


def validate(path, gop, fps):
    pk = trace(path)
    issues = Counter()
    first_bad = {}
    idr_idx, sps_seen = [], []
    slice_types = Counter()

    def bad(what, i):
        issues[what] += 1
        first_bad.setdefault(what, i)

    for i, p in enumerate(pk):
        types = [n['type'] for n in p['nals']]
        slices = [n for n in p['nals'] if n['type'] in (1, 5)]
        if not types or types[0] != 9:
            bad('AU does not start with AUD', i)
        if types.count(9) != 1:
            bad('AU has != 1 AUD', i)
        if len(slices) != 1:
            bad('AU has != 1 slice', i)
        for s in slices:
            st = s.get('slice_type')
            slice_types[st] += 1
            if st in B_SLICES:
                bad('B slice', i)
            if s.get('first_mb_in_slice', 0) != 0:
                bad('slice does not start at MB 0', i)
            if s.get('num_ref_idx_active_override_flag') == 1 and s.get('num_ref_idx_l0_active_minus1', 0) != 0:
                bad('slice uses > 1 L0 reference', i)
        if 5 in types:
            idr_idx.append(i)
            if 7 not in types or 8 not in types:
                bad('IDR without SPS+PPS in the same AU', i)
            elif types.index(7) > types.index(5) or types.index(8) > types.index(5):
                bad('SPS/PPS after the IDR slice', i)
        for n in p['nals']:
            if n['type'] == 7:
                sps_seen.append(n)
            if n['type'] == 8 and n.get('num_ref_idx_l0_default_active_minus1', 0) != 0:
                bad('PPS default L0 refs != 1', i)

    gaps = Counter(b - a for a, b in zip(idr_idx, idr_idx[1:]))
    if idr_idx and idr_idx[0] != 0:
        bad('stream does not start with an IDR', idr_idx[0])
    if any(g != gop for g in gaps):
        issues['IDR period != %d' % gop] += sum(c for g, c in gaps.items() if g != gop)

    def sps_check(name, want):
        vals = {s.get(name) for s in sps_seen}
        if vals != {want}:
            issues['SPS %s = %s (want %s)' % (name, sorted(map(str, vals)), want)] += 1
    if not sps_seen:
        issues['no SPS in stream'] += 1
    else:
        sps_check('profile_idc', 100)
        sps_check('level_idc', 51)
        sps_check('max_num_ref_frames', 1)
        sps_check('pic_width_in_mbs_minus1', 119)
        sps_check('pic_height_in_map_units_minus1', 67)
        sps_check('frame_crop_bottom_offset', 4)
        sps_check('frame_mbs_only_flag', 1)
        sps_check('max_num_reorder_frames', 0)
        sps_check('timing_info_present_flag', 1)
        sps_check('fixed_frame_rate_flag', 1)
        sps_check('video_full_range_flag', 0)
        sps_check('matrix_coefficients', 1)
        tick = {(s.get('time_scale'), s.get('num_units_in_tick')) for s in sps_seen}
        if {ts / (2 * nu) for ts, nu in tick if ts and nu} != {float(fps)}:
            issues['SPS timing is not %d fps: %s' % (fps, sorted(tick))] += 1

    pr = ffprobe(path)
    if (pr.get('width'), pr.get('height')) != (1920, 1080):
        issues['ffprobe size %sx%s' % (pr.get('width'), pr.get('height'))] += 1
    if str(pr.get('has_b_frames')) != '0':
        issues['ffprobe has_b_frames=%s' % pr.get('has_b_frames')] += 1
    if str(pr.get('refs')) != '1':
        issues['ffprobe refs=%s' % pr.get('refs')] += 1
    # not checked from ffprobe: r_frame_rate (for raw H.264 it reports the VUI
    # tick rate, 2 x fps - the SPS timing check above is the real one) and
    # pict_type (this ffmpeg build decodes with libopenh264, which reports '?';
    # slice types from trace_headers are authoritative)
    n_split, fill_aus, fill_misplaced = annexb_scan(path)
    if fill_misplaced:
        issues['CBR filler NAL not at the end of its AU'] += fill_misplaced
    if n_split != len(pk):
        issues['annexb splitter found %d AUs, ffmpeg %d' % (n_split, len(pk))] += 1
    if int(pr.get('nb_read_frames', -1)) != len(pk):
        issues['decoded %s frames of %d AUs' % (pr.get('nb_read_frames'), len(pk))] += 1
    if Counter(slice_types) and sum(slice_types.values()) != len(pk):
        issues['%d slices for %d AUs' % (sum(slice_types.values()), len(pk))] += 1

    return dict(
        file=path, access_units=len(pk), annexb_access_units=n_split, idr=len(idr_idx),
        aus_with_cbr_filler=fill_aus,
        idr_gaps=dict(gaps), slice_types=dict(slice_types),
        nal_types=dict(Counter(n['type'] for p in pk for n in p['nals'])),
        ffprobe={k: pr.get(k) for k in ('codec_name', 'profile', 'level', 'width', 'height', 'refs', 'has_b_frames',
                                        'r_frame_rate', 'pix_fmt', 'color_range', 'color_space',
                                        'nb_read_frames', 'pict_types')},
        issues={k: dict(count=v, first_au=first_bad.get(k)) for k, v in issues.items()},
        ok=not issues)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('file')
    p.add_argument('--gop', type=int, default=60, help='expected frames between IDRs')
    p.add_argument('--fps', type=int, default=60)
    p.add_argument('--json', action='store_true')
    a = p.parse_args()
    r = validate(a.file, a.gop, a.fps)
    if a.json:
        print(json.dumps(r, indent=1))
    else:
        print('%s: %d access units, %d IDR, IDR gaps %s' % (r['file'], r['access_units'], r['idr'], r['idr_gaps']))
        print('  NAL types %s, slice types %s' % (r['nal_types'], r['slice_types']))
        print('  ffprobe %s' % r['ffprobe'])
        checks = [
            'every AU starts with exactly one AUD', 'one slice per picture', 'no B slices / B-frames',
            'refs = 1 (SPS, PPS, slices, ffprobe)', 'IDR every %d frames with SPS+PPS' % a.gop,
            '1920x1080 High@5.1, %d fps VUI, BT.709 limited' % a.fps, 'decodes completely']
        print('  checks: ' + '; '.join(checks))
        if r['ok']:
            print('PASS: all stream constraints hold')
        else:
            for k, v in r['issues'].items():
                print('FAIL %s (count %d, first AU %s)' % (k, v['count'], v['first_au']))
    sys.exit(0 if r['ok'] else 1)


if __name__ == '__main__':
    main()
