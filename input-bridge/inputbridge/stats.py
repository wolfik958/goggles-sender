# SPDX-License-Identifier: AGPL-3.0-or-later
"""RTT percentiles and the --stats-json run record."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path


def percentile(sorted_vals: list[float], p: float) -> float:
    """Nearest-rank percentile (p in 0..100) of an already sorted list."""
    if not sorted_vals:
        raise ValueError("empty")
    k = max(1, math.ceil(p / 100 * len(sorted_vals)))
    return sorted_vals[k - 1]


def summarize(samples: list[float]) -> dict | None:
    if not samples:
        return None
    s = sorted(samples)
    return {"n": len(s), "min": round(s[0], 2), "p50": round(percentile(s, 50), 2),
            "p95": round(percentile(s, 95), 2), "p99": round(percentile(s, 99), 2),
            "max": round(s[-1], 2), "mean": round(sum(s) / len(s), 2)}


def fmt(summary: dict | None) -> str:
    if not summary:
        return "no samples"
    return ("n={n} min={min:.1f} p50={p50:.1f} p95={p95:.1f} p99={p99:.1f} "
            "max={max:.1f} ms".format(**summary))


class RunStats:
    """Everything a run records; written atomically to --stats-json."""

    MAX_SAMPLES = 200_000

    def __init__(self, path: Path | None, meta: dict) -> None:
        self.path = path
        self.meta = meta
        self.started = time.time()
        self.rtts: list[float] = []
        self.windows: list[dict] = []
        self.counters: dict[str, int] = {}

    def count(self, key: str, n: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + n

    def add_rtt(self, ms: float) -> None:
        if len(self.rtts) < self.MAX_SAMPLES:
            self.rtts.append(ms)

    def add_window(self, samples: list[float]) -> dict | None:
        s = summarize(samples)
        if s:
            self.windows.append({"t": round(time.time() - self.started, 1), **s})
        return s

    def to_dict(self) -> dict:
        return {
            "meta": self.meta,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self.started)),
            "duration_s": round(time.time() - self.started, 1),
            "rtt_ms": summarize(self.rtts),
            "rtt_windows_10s": self.windows,
            "counters": self.counters,
            "rtt_samples_ms": [round(v, 2) for v in self.rtts],
        }

    def write(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=1))
        os.replace(tmp, self.path)
