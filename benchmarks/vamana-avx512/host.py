#!/usr/bin/env python3
"""Select physical cores on one NUMA node and record the measurement environment."""

import argparse
import os
import platform
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

SYS = Path("/sys/devices/system/cpu")
CG = Path("/sys/fs/cgroup")
REQUIRED_ISA = {"avx512f", "avx2", "fma"}
PMU = Path("/sys/bus/event_source/devices")


def cpu_set(value):
    result = set()
    for item in value.strip().split(","):
        first, _, last = item.partition("-")
        result.update(range(int(first), int(last or first) + 1))
    return result


def cpu_list(values):
    ranges = []
    for cpu in sorted(values):
        if ranges and ranges[-1][1] == cpu - 1:
            ranges[-1][1] = cpu
        else:
            ranges.append([cpu, cpu])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in ranges)


def choose_cores(groups, eligible, requested=None):
    """Choose one hardware thread per physical core in one NUMA node and CPU class."""
    if len(groups) < 2:
        raise ValueError(
            "Need at least two available physical cores, including one for the host"
        )
    # Leave two full cores available to other work on typical servers, one on tiny hosts.
    headroom = min(2, len(groups) - 1)
    capacity = len(groups) - headroom
    pools = defaultdict(list)
    for cpu, siblings, node, kind in groups:
        if siblings <= eligible:
            pools[node, kind].append((cpu, siblings))
    if not pools:
        raise ValueError(
            "No complete AVX-512F cores available in the current CPU affinity"
        )
    limit = min(capacity, max(map(len, pools.values())))
    if requested is not None and not 1 <= requested <= limit:
        raise ValueError(
            f"--cores {requested} cannot fit on one NUMA node with host headroom (maximum {limit})"
        )
    count = requested if requested is not None else min(16, limit)
    # Prefer a homogeneous performance-core node that leaves CPU 0 with the OS when possible.
    node, kind = max(
        (key for key, group in pools.items() if len(group) >= count),
        key=lambda key: (
            key[1][0] == "cpu_core",
            all(0 not in sib for _, sib in pools[key][-count:]),
            len(pools[key]),
            key[0],
        ),
    )
    selected = pools[node, kind][-count:]
    return (
        cpu_list(cpu for cpu, _ in selected),
        cpu_list(set.union(*(s for _, s in selected))),
        node,
    )


def layout(requested=None):
    allowed = os.sched_getaffinity(0) & cpu_set(
        (CG / "cpuset.cpus.effective").read_text()
    )
    classes = {}
    for name in ("cpu_core", "cpu_atom"):
        path = PMU / name / "cpus"
        if path.exists():
            classes.update(dict.fromkeys(cpu_set(path.read_text()), name))
    groups = []
    for cpu in sorted(allowed):
        path = SYS / f"cpu{cpu}"
        siblings = cpu_set((path / "topology/thread_siblings_list").read_text())
        if cpu != min(siblings) or not siblings <= allowed:
            continue
        nodes = sorted(path.glob("node[0-9]*"))
        node = (
            int(nodes[0].name[4:])
            if nodes
            else min(cpu_set((CG / "cpuset.mems.effective").read_text()))
        )
        core_type, capacity = path / "topology/core_type", path / "cpu_capacity"
        kind = (
            classes.get(cpu, "default"),
            core_type.read_text().strip() if core_type.exists() else "",
            capacity.read_text().strip() if capacity.exists() else "",
        )
        groups.append((cpu, siblings, node, kind))
    eligible = {
        c
        for c, fields in cpuinfo().items()
        if REQUIRED_ISA.issubset(fields.get("flags", "").split())
    }
    return choose_cores(groups, eligible, requested)


def read_files(paths):
    return {
        str(p): p.read_text().strip()
        for p in paths
        if p.is_file() and os.access(p, os.R_OK)
    }


def snapshot(cpus, work):
    cpu = min(cpu_set(cpus))
    path = SYS / f"cpu{cpu}"
    group = CG / Path("/proc/self/cgroup").read_text().strip().split("::")[-1].lstrip(
        "/"
    )
    paths = [
        group / s
        for s in (
            "cpuset.cpus.effective",
            "cpuset.mems.effective",
            "cpuset.cpus.partition",
            "memory.max",
            "memory.peak",
            "memory.events",
            "cpu.stat",
        )
    ]
    paths += [
        p / name
        for c in cpu_set(cpus)
        for p in [SYS / f"cpu{c}/cpufreq"]
        for name in ("scaling_driver", "scaling_governor", "scaling_cur_freq")
    ]
    paths += [
        path / f"cache/{p.name}/{s}"
        for p in sorted((path / "cache").glob("index*"))
        for s in ("level", "type", "size", "shared_cpu_list")
    ]
    paths += [
        SYS / "intel_pstate/no_turbo",
        SYS / "cpufreq/boost",
        Path("/proc/loadavg"),
    ]
    fields = cpuinfo()[cpu]
    return {
        "host": platform.node(),
        "kernel": platform.release(),
        "cpu": fields.get("model name"),
        "microcode": fields.get("microcode"),
        "flags": fields.get("flags"),
        "affinity": cpu_list(os.sched_getaffinity(0)),
        "lscpu": subprocess.check_output(
            ["lscpu"], text=True, env={**os.environ, "LC_ALL": "C"}
        ),
        "meminfo": Path("/proc/meminfo").read_text(),
        "disk_free_bytes": shutil.disk_usage(work).free,
        "system": read_files(paths),
    }


def cpuinfo():
    info = {}
    for record in Path("/proc/cpuinfo").read_text().strip().split("\n\n"):
        fields = dict(
            tuple(x.strip() for x in line.split(":", 1))
            for line in record.splitlines()
            if ":" in line
        )
        info[int(fields["processor"])] = fields
    return info


def check_isa(cpus, required=REQUIRED_ISA):
    info = cpuinfo()
    for cpu in cpu_set(cpus):
        missing = set(required).difference(info[cpu].get("flags", "").split())
        if missing:
            raise RuntimeError(f"CPU {cpu} lacks {', '.join(sorted(missing))}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cores", type=int)
    args = parser.parse_args()
    try:
        workers, reserved, node = layout(args.cores)
        check_isa(workers)
    except (ValueError, RuntimeError) as err:
        parser.exit(2, str(err) + "\n")
    print(workers, reserved, node, len(cpu_set(workers)))
