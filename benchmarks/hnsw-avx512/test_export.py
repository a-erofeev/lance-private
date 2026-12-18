"""Accuracy deltas must survive aggregation even when mean recall is identical."""

import unittest

from export import archive, compare, summarize_search


class TestEvidence(unittest.TestCase):
    def scores(self, samples):
        return summarize_search(
            dict(
                k=2,
                elapsed_ns=100,
                plan="ANNSubIndex",
                measured_calls=0,
                samples=samples,
            ),
            [{1, 2}, {3, 4}],
            {"rows": 10},
        )

    def test_quality_keeps_swaps_and_reordered_sets(self):
        a, left = self.scores([(0, 10, [1, 8], [1, 2]), (1, 30, [3, 4], [4, 6])])
        b, right = self.scores([(0, 10, [2, 8], [1, 3]), (1, 30, [4, 3], [6, 4])])
        self.assertEqual(a["recall"], b["recall"])
        self.assertEqual(a["p95_ms"], 30 / 1e6)
        examples = []
        change = compare(left, right, examples, 1, {}, [17, 18])
        self.assertEqual(
            change,
            dict(
                sets_changed=1,
                ordered_ids_changed=2,
                same_set_reordered=1,
                shared_distance_bits_changed_queries=1,
                true_hits_gained=1,
                true_hits_lost=1,
            ),
        )
        self.assertEqual(examples[0]["source_query"], 17)
        self.assertEqual(len(examples), 1)

    def test_duplicates_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid ANN output"):
            self.scores([(0, 2, [1, 1], [1, 2]), (1, 4, [3], [1])])

    def test_archive_has_reproducible_bytes(self):
        self.assertEqual(
            archive({"a": b"1", "b": b"2"}), archive({"b": b"2", "a": b"1"})
        )


if __name__ == "__main__":
    unittest.main()
