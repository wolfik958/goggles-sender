#!/usr/bin/env python3
"""Local stand-in for the Eyepiece receiver on 127.0.0.1:42420.

Logs every message (type, payload size, keyframe flag), checks that STREAM
comes first and that the keyframe flag matches the IDR content of each access
unit, and can dump the Annex-B stream for ffprobe / validate_stream.py.
Like the real bridge it sends an INFO on connect and an EP_FRAME ack per
VIDEO, so the sender's "shown" counter moves.

    python3 test_receiver.py                       # log a summary line per frame
    python3 test_receiver.py --out /tmp/rx.h264    # also save the stream
    python3 test_receiver.py --once --quiet        # exit after one connection
"""
import argparse
import json
import socket
import sys
import time

import _ref  # noqa: F401
import ep_protocol as ep
from annexb import is_idr, nal_types

NAMES = {ep.EP_VIDEO: 'VIDEO', ep.EP_PING: 'PING', ep.EP_CTRL: 'CTRL', ep.EP_STREAM: 'STREAM'}


def serve_one(conn, args):
    rd = ep.Reader()
    out = open(args.out, 'wb') if args.out else None
    info = ep._INFO.pack(ep.EP_VERSION, 1920, 1080, 2, 0, 0)
    conn.sendall(ep.header(ep.EP_INFO, len(info)) + info)
    r = dict(first_type=None, stream=None, video=0, keys=0, key_mismatch=0, missing_aud=0,
             bytes=0, max_au=0, idr_gaps=set(), other=0)
    last_key = None
    t0 = time.monotonic()
    try:
        while True:
            try:
                data = conn.recv(1 << 20)
            except OSError:
                break
            if not data:
                break
            for mtype, flags, payload in rd.feed(data):
                if r['first_type'] is None:
                    r['first_type'] = NAMES.get(mtype, hex(mtype))
                if mtype == ep.EP_STREAM:
                    w, h, codec, fps, _ = ep._STREAM.unpack(payload)
                    r['stream'] = dict(w=w, h=h, codec=codec, fps=fps)
                    print('STREAM  %dx%d codec=%d fps=%d' % (w, h, codec, fps), flush=True)
                elif mtype == ep.EP_VIDEO:
                    pts, codec = ep._VIDEO.unpack_from(payload)[:2]
                    au = payload[ep._VIDEO.size:]
                    key = bool(flags & ep.EP_FLAG_KEY)
                    types = nal_types(au)
                    n = r['video']
                    if key:
                        if last_key is not None:
                            r['idr_gaps'].add(n - last_key)
                        last_key = n
                    r['video'] += 1
                    r['keys'] += key
                    r['key_mismatch'] += key != is_idr(au)
                    r['missing_aud'] += not types or types[0] != 9
                    r['bytes'] += len(au)
                    r['max_au'] = max(r['max_au'], len(au))
                    if out:
                        out.write(au)
                    if not args.quiet or key:
                        print('VIDEO  #%-6d size %7d  key=%d  pts_us=%d  nals=%s'
                              % (n, len(au), key, pts, types), flush=True)
                    fr = ep._FRAME.pack(pts, 0, 0, 0, 0, 0, 0)
                    try:
                        conn.sendall(ep.header(ep.EP_FRAME, len(fr)) + fr)
                    except OSError:
                        pass
                else:
                    r['other'] += 1
                    print('%-6s size %d flags=%d' % (NAMES.get(mtype, hex(mtype)), len(payload), flags), flush=True)
    finally:
        if out:
            out.close()
    dt = time.monotonic() - t0
    r['idr_gaps'] = sorted(r['idr_gaps'])
    r['seconds'] = round(dt, 2)
    r['fps'] = round(r['video'] / dt, 2) if dt else 0
    r['mbit'] = round(r['bytes'] * 8 / dt / 1e6, 2) if dt else 0
    ok = (r['first_type'] == 'STREAM' and r['key_mismatch'] == 0 and r['missing_aud'] == 0
          and r['keys'] > 0)
    r['ok'] = ok
    print('SUMMARY ' + json.dumps(r), flush=True)
    return ok


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=ep.EP_PORT)
    p.add_argument('--out', help='write received Annex-B here')
    p.add_argument('--once', action='store_true', help='exit after the first connection')
    p.add_argument('--quiet', action='store_true', help='log only STREAM, keyframes and the summary')
    args = p.parse_args()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(1)
    print('listening on %s:%d' % (args.host, args.port), flush=True)
    while True:
        conn, peer = srv.accept()
        print('connection from %s:%d' % peer, flush=True)
        with conn:
            ok = serve_one(conn, args)
        if args.once:
            sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
