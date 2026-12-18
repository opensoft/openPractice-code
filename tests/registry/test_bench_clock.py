"""Deterministic timing checks for the disposable registry bench."""

import json
import unittest
from unittest.mock import patch

import bench_acceptance as bench


class BenchClockTests(unittest.TestCase):
    def measure(self, readings, *, seconds=61, before=None, failure=False):
        # Different start values make an absolute timestamp or mixed clocks visible.
        mono, wall = zip(*readings)
        kwargs = {} if before is None else {"before": before}
        with (
            patch.object(bench, "sleep") as wait,
            patch.object(bench, "monotonic", side_effect=[100 + x for x in mono]),
            patch("builtins.print") as log,
        ):
            samples = iter(1_000_000 + x for x in wall)

            def probe():
                bench.wait_for_idle_window(100, 1_000_000, seconds, lambda: next(samples), **kwargs)

            if failure:
                with self.assertRaisesRegex(AssertionError, "idle"):
                    probe()
            else:
                probe()
        self.assertEqual(log.call_count, 1)
        label, raw = log.call_args.args
        self.assertEqual(label, "BENCH_CLOCK")
        self.assertTrue(log.call_args.kwargs["flush"])
        self.assertEqual(json.loads(raw), {
            "target_ms": int(seconds * 1000),
            "elapsed_ms": int(mono[-1] * 1000),
            "wall_ms": int(wall[-1] * 1000),
            "outcome": "missed" if failure else "reached",
        })
        return [c.args[0] for c in wait.call_args_list]

    def test_both_clocks_must_reach_the_target_after_early_wakeups(self):
        waits = self.measure([(0, 0), (59, 61), (61, 60.5), (61.5, 61)])
        self.assertEqual(waits, [61, 2, 0.5])

    def test_a_wall_clock_stall_cannot_extend_the_watchdog(self):
        self.assertEqual(self.measure([(90, 35), (91, 36)], failure=True), [1])

    def test_waking_after_the_watchdog_is_not_a_pass(self):
        self.assertEqual(self.measure([(0, 0), (92, 92)], failure=True), [61])

    def test_forward_wall_jump_cannot_report_a_timely_sample(self):
        self.assertEqual(self.measure([(61, 121)], failure=True), [])

    def test_control_sample_must_still_precede_the_original_deadline(self):
        for final in ((60, 60), (39, 60), (60, 39)):
            with self.subTest(final=final):
                self.assertEqual(self.measure([final], seconds=39, before=60, failure=True), [])

    def test_control_wait_is_capped_at_its_deadline(self):
        self.assertEqual(self.measure([(59, 31), (60, 32)], seconds=39, before=60, failure=True), [1])

    def test_control_wait_is_capped_when_the_wall_clock_leads(self):
        self.assertEqual(self.measure([(31, 59), (32, 60)], seconds=39, before=60, failure=True), [1])

    def test_on_time_control_and_final_samples_remain_valid(self):
        self.assertEqual(self.measure([(39, 39)], seconds=39, before=60), [])
        self.assertEqual(self.measure([(61, 61)]), [])
