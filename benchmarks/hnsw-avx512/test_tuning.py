"""Selection and gating controls for the same-host ISA experiment."""

import unittest
from collections import Counter
from itertools import product

from common import index_plan
from tuning import ACCESS, DIMS, MICRO_ARMS, PHASES, cell_plan, select


def times():
    return {key: 100.0 for key in product(PHASES, range(9), DIMS, ACCESS, MICRO_ARMS)}


class TestTuning(unittest.TestCase):
    def test_matched_input_and_balanced_execution_positions(self):
        spec = dict(random_bytes=128 * 1024**2, smoke=False)
        seeds = set()
        for phase, dim, access in product(PHASES, DIMS, ACCESS):
            orders = []
            for r in range(9):
                order, seed, size, rows, passes = cell_plan(spec, phase, r, dim, access)
                self.assertNotIn(seed, seeds)
                seeds.add(seed)
                self.assertGreater(passes, 0)
                self.assertGreaterEqual(rows * dim * 4, size)
                orders.append(order)
            for pos in range(9):
                self.assertEqual({order[pos] for order in orders}, set(MICRO_ARMS))

    def test_preceding_kernel_is_balanced_including_avx2_after_avx512(self):
        spec = dict(random_bytes=128 * 1024**2, smoke=False)
        predecessors = Counter()
        for phase, r in product(PHASES, range(9)):
            order = cell_plan(spec, phase, r, 960, "random")[0]
            predecessors.update(zip(order, order[1:]))
        self.assertEqual(len(predecessors), 9 * 8)
        self.assertEqual(set(predecessors.values()), {2})

    def test_confirmation_and_both_four_accumulator_controls(self):
        data = times()
        for key in data:
            phase, _, dim, _, arm = key
            if arm == "a8u8" and dim == 960:
                data[key] = 85.0
            if arm == "a2u8" and dim == 128 and phase == "screen":
                data[key] = 80.0
        decision = select(data, 9)
        self.assertEqual(decision["scopes"]["128"]["fastest_screen"], "a2u8")
        self.assertEqual(decision["scopes"]["128"]["selected"], "avx512-4acc")
        self.assertEqual(decision["scopes"]["960"]["selected"], "a8u8")
        self.assertEqual(decision["finalists"], ["a8u8"])
        for key in data:
            if key[-1] == "avx512-4acc":
                data[key] = 80.0
        self.assertEqual(select(data, 9)["finalists"], [])

    def test_repeat_noise_retains_four(self):
        data = times()
        for key in data:
            if key[-1] == "a8u8":
                data[key] = 96.0
            if key[-1] == "a4u8-repeat":
                data[key] = 90.0
        self.assertEqual(select(data, 9)["finalists"], [])

    def test_forced_avx2_indices_always_run_and_pairs_exist(self):
        for finalists in ([], ["a2u8"], ["a1u8", "a8u8"]):
            searches, pairs = index_plan(finalists)
            self.assertEqual(
                set(searches["avx2-baseline"]),
                {"baseline", "avx2-baseline", "avx2-a4u4"},
            )
            self.assertEqual(searches["avx2-baseline"], searches["avx2-a4u4"])
            self.assertEqual("avx512-4acc" in searches, bool(finalists))
            self.assertEqual(len(pairs), len(set(pairs)))
            for left, right in pairs:
                for build, search in (left, right):
                    self.assertIn(search, searches[build])
            for winner in finalists:
                self.assertIn(
                    (("avx512-4acc", "baseline"), (winner, "baseline")), pairs
                )
                self.assertIn(
                    (("baseline", "avx512-4acc"), ("baseline", winner)), pairs
                )
                self.assertIn(((winner, "baseline"), (winner, winner)), pairs)
