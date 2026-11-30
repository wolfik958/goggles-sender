# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import tempfile
import unittest
from pathlib import Path

from inputbridge.pacing import MovePacer
from inputbridge.stats import RunStats, percentile, summarize


def drain(p: MovePacer, until: float) -> list[tuple[float, tuple[int, int]]]:
    """Run the pacer's own tick schedule up to `until`; returns (time, move)."""
    out = []
    while p.next_tick is not None and p.next_tick <= until:
        t = p.next_tick
        out += [(t, d) for d in p.tick(t)]
    return out


class Pacer(unittest.TestCase):
    def test_steady_stream_passes_straight_through(self):
        p = MovePacer()
        t = 0.0
        for _ in range(50):  # one move per 8.3 ms frame
            t += 0.0083
            self.assertEqual(p.push(3, -2, t), [(3, -2)])
        self.assertFalse(p.pending)
        self.assertEqual(p.bursts, 0)

    def test_burst_is_spread_over_one_frame_and_distance_exact(self):
        p = MovePacer(spread_s=0.016, tick_s=0.004)
        immediate = p.push(10, 5, 1.000)          # first of the burst: normal gap
        self.assertEqual(immediate, [(10, 5)])
        t = 1.000
        for _ in range(9):                         # 9 late moves arrive within ~1 ms
            t += 0.0001
            self.assertEqual(p.push(10, 5, t), [])
        self.assertEqual(p.bursts, 1)
        played = drain(p, 2.0)
        self.assertEqual(sum(d[0] for _, d in played), 90)
        self.assertEqual(sum(d[1] for _, d in played), 45)
        times = [ts for ts, _ in played]
        self.assertGreater(len(played), 2)        # actually spread, not one jump
        self.assertLessEqual(max(times) - t, 0.016 + 1e-9)
        self.assertGreater(max(times) - t, 0.010)  # ... over about one frame
        self.assertFalse(p.pending)

    def test_flush_returns_everything_pending(self):
        p = MovePacer()
        p.push(1, 1, 0.0)
        p.push(7, -3, 0.0005)
        p.push(-2, 4, 0.0010)
        self.assertEqual(p.flush(), [(5, 1)])
        self.assertFalse(p.pending)
        self.assertIsNone(p.next_tick)

    def test_normal_move_during_drain_is_queued_in_order(self):
        p = MovePacer(spread_s=0.016, tick_s=0.004)
        p.push(0, 0, 0.0)
        p.push(40, 0, 0.0005)                      # burst
        first = drain(p, 0.006)
        self.assertEqual(p.push(8, 0, 0.0090), [])  # normal gap, but queue busy
        rest = drain(p, 1.0)
        self.assertEqual(sum(d[0] for _, d in first + rest), 48)

    def test_negative_motion_exact(self):
        p = MovePacer()
        p.push(-1, -1, 0.0)
        for i in range(1, 6):
            p.push(-7, 3, i * 0.0002)
        played = drain(p, 1.0)
        self.assertEqual(sum(d[0] for _, d in played), -35)
        self.assertEqual(sum(d[1] for _, d in played), 15)


class Stats(unittest.TestCase):
    def test_nearest_rank_percentiles(self):
        s = [float(i) for i in range(1, 201)]       # 1..200
        self.assertEqual(percentile(s, 50), 100.0)
        self.assertEqual(percentile(s, 95), 190.0)
        self.assertEqual(percentile(s, 99), 198.0)
        self.assertEqual(percentile(s, 100), 200.0)
        self.assertEqual(percentile([5.0], 99), 5.0)

    def test_summary_fields(self):
        sm = summarize([10, 20, 30, 40])
        self.assertEqual((sm["n"], sm["min"], sm["p50"], sm["max"]), (4, 10, 20, 40))
        self.assertIsNone(summarize([]))

    def test_json_written_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.json"
            st = RunStats(path, {"bind": "x"})
            for v in (5.0, 6.0, 80.0):
                st.add_rtt(v)
            st.add_window([5.0, 6.0, 80.0])
            st.count("msg_m", 3)
            st.write()
            data = json.loads(path.read_text())
            self.assertEqual(data["rtt_ms"]["max"], 80.0)
            self.assertEqual(len(data["rtt_windows_10s"]), 1)
            self.assertEqual(data["counters"]["msg_m"], 3)
            self.assertEqual(data["rtt_samples_ms"], [5.0, 6.0, 80.0])
            self.assertEqual([p.name for p in Path(d).iterdir()], ["run.json"])


if __name__ == "__main__":
    unittest.main()
