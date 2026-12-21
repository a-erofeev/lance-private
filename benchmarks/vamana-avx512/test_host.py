"""CPU layout checks for the benchmark server."""

import unittest

from host import choose_cores, cpu_set


def topology(nodes, cores, smt):
    n = nodes * cores
    groups = [
        (c, {c + i * n for i in range(smt)}, c // cores, ("default", "", ""))
        for c in range(n)
    ]
    return groups, set(range(n * smt))


class TestTopology(unittest.TestCase):
    def test_two_sockets_reserve_whole_cores(self):
        cpus, reserved, node = choose_cores(*topology(2, 16, 2))
        self.assertEqual(
            (len(cpu_set(cpus)), len(cpu_set(reserved)), node), (16, 32, 1)
        )

    def test_numa_boundary_and_explicit_count(self):
        groups, allowed = topology(4, 8, 2)
        self.assertEqual(len(cpu_set(choose_cores(groups, allowed)[0])), 8)
        with self.assertRaisesRegex(ValueError, "maximum 8"):
            choose_cores(groups, allowed, 16)

    def test_32_logical_cpus_keep_host_cores(self):
        groups, allowed = topology(1, 16, 2)
        self.assertEqual(len(cpu_set(choose_cores(groups, allowed)[0])), 14)
        self.assertEqual(len(cpu_set(choose_cores(groups, allowed, 8)[0])), 8)
        self.assertEqual(len(cpu_set(choose_cores(*topology(1, 32, 1), 24)[0])), 24)

    def test_all_siblings_must_support_isa(self):
        groups, allowed = topology(2, 8, 2)
        allowed.difference_update(range(24, 32))
        self.assertEqual(choose_cores(groups, allowed)[2], 0)


if __name__ == "__main__":
    unittest.main()
