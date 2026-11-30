# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interface -> IPv4 lookup, and a self-signed TLS certificate for that IP."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import os
import socket
import ssl
import struct
import subprocess
from pathlib import Path

SIOCGIFADDR = 0x8915


def iface_ipv4(name: str) -> str:
    """IPv4 address of a network interface (raises OSError if it has none)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        req = struct.pack("256s", name.encode()[:15])
        res = fcntl.ioctl(s.fileno(), SIOCGIFADDR, req)
    return socket.inet_ntoa(res[20:24])


def default_route_iface() -> str | None:
    """Interface carrying the IPv4 default route, from /proc/net/route."""
    try:
        lines = Path("/proc/net/route").read_text().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        f = line.split()
        if len(f) > 3 and f[1] == "00000000" and int(f[3], 16) & 0x2:  # RTF_GATEWAY
            return f[0]
    return None


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "input-bridge"


def ensure_cert(ip: str, directory: Path | None = None) -> tuple[Path, Path, str]:
    """Return (cert, key, sha256 fingerprint) for a self-signed cert with SAN=IP.

    One cert per IP is kept, so Chrome's "proceed anyway" exception survives
    restarts. Generated with the openssl CLI (Python's ssl module cannot create
    certificates); the private key is written 0600.
    """
    ipaddress.ip_address(ip)  # validate before it reaches a command line
    d = directory or config_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    cert, key = d / f"cert-{ip}.pem", d / f"key-{ip}.pem"
    if not (cert.exists() and key.exists()):
        old = os.umask(0o077)
        try:
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec",
                 "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                 "-keyout", str(key), "-out", str(cert), "-days", "825",
                 "-subj", "/CN=input-bridge",
                 "-addext", f"subjectAltName=IP:{ip}",
                 "-addext", "basicConstraints=critical,CA:FALSE",
                 "-addext", "extendedKeyUsage=serverAuth"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        finally:
            os.umask(old)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = hashlib.sha256(der).hexdigest().upper()
    return cert, key, ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))


def server_ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
