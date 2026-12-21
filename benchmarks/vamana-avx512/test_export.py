"""Accuracy deltas must survive aggregation even when mean recall is identical."""

import tempfile
import unittest
from pathlib import Path

from common import ARMS, CONTROLLED, build_kernel, index_plan, matrix, read, save
from export import archive, compare, controlled_quality, source_digest, summarize_search


class TestEvidence(unittest.TestCase):
    def scores(self, samples):
        return summarize_search(
            {
                "k": 2,
                "elapsed_ns": 100,
                "plan": "ANNSubIndex",
                "measured_calls": 0,
                "samples": samples,
            },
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
            {
                "sets_changed": 1,
                "ordered_ids_changed": 2,
                "same_set_reordered": 1,
                "shared_distance_bits_changed_queries": 1,
                "true_hits_gained": 1,
                "true_hits_lost": 1,
            },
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

    def test_matrix_has_fixed_graph_and_common_search_comparisons(self):
        searches, pairs = index_plan()
        self.assertEqual(sum(map(len, searches.values())), 17)
        cells = {(build, search) for build, arms in searches.items() for search in arms}
        self.assertTrue(all(left in cells and right in cells for left, right in pairs))
        for build in ARMS:
            self.assertIn(((build, "baseline"), (build, "avx512-4acc")), pairs)
            self.assertIn(((build, "avx2-baseline"), (build, "avx2-a4u4")), pairs)
        self.assertIn(
            (("baseline", "baseline"), ("baseline-repeat", "baseline")), pairs
        )

    def test_controlled_seed_requires_identical_repeats_and_training_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            spec = dict(matrix(True), k=[10], queries=1)
            truth = [list(range(100))]
            inputs = {"rows": 1024, "files": {"truth.json": source_digest(truth)}}
            cfg = {
                "control": True,
                "mode": "smoke",
                "matrix": spec,
                "inputs": {"smoke/gist1m": source_digest(inputs)},
            }
            save(run / "reference/gist1m.json", {"metadata": inputs, "truth": truth})
            folder = run / "controlled/gist1m-p4/s1729"

            def record(value):
                return {
                    "arm": "native-control",
                    "trace": False,
                    "kernel": "native",
                    "calls": 0,
                    "result": value,
                }

            for label in CONTROLLED:
                baseline = build_kernel(label) == "baseline"
                b = {
                    "uuid": label,
                    "elapsed_ns": 1,
                    "rows": 1024,
                    "dimension": 960,
                    "partitions": 4,
                    "nonempty": 1,
                    "index_type": "IVF_VAMANA_FLAT",
                    "graph_calls": 0,
                    "seed": 1729,
                    "centers": "centroids",
                    "audit": [
                        ["sample", "rows"],
                        ["init", "initial centers"],
                        ["partition-0", str(baseline)],
                    ],
                }
                save(folder / label / "build.json", record(b))
                q = {
                    "uuid": label,
                    "probes": 2,
                    "k": 10,
                    "ef": 64,
                    "effective_list": 64,
                    "concurrency": 1,
                    "plan": "ANNSubIndex",
                    "elapsed_ns": 1,
                    "measured_calls": 0,
                    "samples": [[0, 1, [3, 900] if baseline else [2, 3], [7, 7]]],
                }
                save(folder / label / "p2-k10-c1-baseline.json.gz", record(q))
            checks, rows = controlled_quality(run, cfg, set())
            self.assertEqual(
                (checks[0]["passed"], checks[0]["changed_graph_partitions"]), (1, 1)
            )
            self.assertEqual(
                (rows[0]["true_hits_gained"], rows[0]["true_hits_lost"]), (1, 0)
            )

            def reject(path, update):
                original = read(path)
                changed = read(path)
                update(changed["result"])
                save(path, changed)
                try:
                    checks, rows = controlled_quality(run, cfg, set())
                    self.assertEqual((checks[0]["passed"], rows), (0, []))
                finally:
                    save(path, original)

            reject(
                folder / "baseline-repeat/build.json",
                lambda b: b.update(centers="different"),
            )
            for label in ("avx512-4acc", "avx512-4acc-repeat"):
                path = folder / label / "build.json"
                b = read(path)
                b["result"]["audit"][0][1] = "different sample"
                save(path, b)
            checks, rows = controlled_quality(run, cfg, set())
            self.assertEqual(
                (checks[0]["same_sample_and_initial_centers"], rows), (0, [])
            )
            self.assertTrue(checks[0]["candidate_repeat_model_equal"])
            for label in ("avx512-4acc", "avx512-4acc-repeat"):
                path = folder / label / "build.json"
                b = read(path)
                b["result"]["audit"][0][1] = "rows"
                save(path, b)
            reject(
                folder / "avx512-4acc-repeat/p2-k10-c1-baseline.json.gz",
                lambda q: q["samples"][0][3].__setitem__(0, 3),
            )
            qpath = folder / "baseline/p2-k10-c1-baseline.json.gz"
            q = read(qpath)
            q["result"]["uuid"] = "other-graph"
            save(qpath, q)
            with self.assertRaisesRegex(ValueError, "UUID mismatch"):
                controlled_quality(run, cfg, set())


if __name__ == "__main__":
    unittest.main()
