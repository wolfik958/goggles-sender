# SPDX-License-Identifier: AGPL-3.0-or-later
"""Spread bursts of late pointer motion over about one frame.

Wi-Fi power save on either end delays packets, which then arrive in a burst.
Applying a burst instantly makes the pointer jump. Moves arriving closer together
than `burst_gap_s` (the page sends at most one per animation frame, about 8 ms
apart at 120 Hz) are queued instead and played out over `spread_s`. The total
distance stays exact because only integers are emitted and whatever is left is
flushed at the end. Call `flush()` before any button or scroll event so motion
never lands after a click it came before.
"""

from __future__ import annotations


class MovePacer:
    def __init__(self, burst_gap_s: float = 0.004, spread_s: float = 0.016,
                 tick_s: float = 0.004) -> None:
        self.burst_gap_s = burst_gap_s
        self.spread_s = spread_s
        self.tick_s = tick_s
        self.px = 0
        self.py = 0
        self.end: float | None = None        # drain must finish by this time
        self.last_tick = 0.0
        self.last_arrival: float | None = None
        self.bursts = 0                      # stats
        self.paced_events = 0
        self.max_pending = 0

    @property
    def pending(self) -> bool:
        return bool(self.px or self.py)

    @property
    def next_tick(self) -> float | None:
        return None if not self.pending else min(self.last_tick + self.tick_s, self.end)

    def push(self, dx: int, dy: int, now: float) -> list[tuple[int, int]]:
        burst = self.last_arrival is not None and now - self.last_arrival < self.burst_gap_s
        self.last_arrival = now
        if not burst and not self.pending:
            return [(dx, dy)]
        if not self.pending:
            self.last_tick = now
            self.end = now + self.spread_s
            self.bursts += 1
        elif burst:
            self.end = now + self.spread_s
        self.px += dx
        self.py += dy
        self.paced_events += 1
        self.max_pending = max(self.max_pending, abs(self.px) + abs(self.py))
        return []

    def tick(self, now: float) -> list[tuple[int, int]]:
        if not self.pending:
            return []
        if now >= self.end:
            return self.flush()
        frac = (now - self.last_tick) / (self.end - self.last_tick)
        self.last_tick = now
        sx, sy = int(self.px * frac), int(self.py * frac)
        self.px -= sx
        self.py -= sy
        return [(sx, sy)] if (sx or sy) else []

    def flush(self) -> list[tuple[int, int]]:
        out = [(self.px, self.py)] if self.pending else []
        self.px = self.py = 0
        self.end = None
        return out
