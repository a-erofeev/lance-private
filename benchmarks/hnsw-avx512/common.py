"""Small file formats shared by preparation, measurement and export."""

import contextlib
import fcntl
import gzip
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = {"sift1m": (128, 10_000), "gist1m": (960, 1_000)}
ARMS = ("baseline", "avx512-4acc")
BUILDS = (*ARMS, "baseline-repeat")

KERNELS = {
    "baseline": "l2_f32_avx512",
    "avx512-4acc": "l2_f32_avx512_4acc",
    "avx2-baseline": "l2_f32_avx_fma",
    "avx2-a4u4": "l2_f32_avx2_fma_4acc",
    **{f"a{count}u8": f"l2_f32_avx512_a{count}u8" for count in (1, 2, 4, 8)},
}
REPEATS = {
    "baseline-repeat": "baseline",
    "avx2-repeat": "avx2-baseline",
    "a4u8-repeat": "a4u8",
}


def index_plan(finalists=None):
    """List the searches on each independent build and the paired quality comparisons."""
    base, four = ARMS
    if finalists is None:
        stock = (base, base)
        return {base: ARMS, four: ARMS, "baseline-repeat": (base,)}, [
            (stock, (base, four)),
            ((four, base), (four, four)),
            (stock, (four, base)),
            (stock, (four, four)),
            (stock, ("baseline-repeat", base)),
        ]
    avx2, a4 = "avx2-baseline", "avx2-a4u4"
    common_search = (base, avx2, a4)
    searches = {avx2: common_search, a4: common_search, "avx2-repeat": (base,)}
    comparisons = [
        ((avx2, base), (a4, base)),
        ((avx2, base), ("avx2-repeat", base)),
        ((avx2, avx2), (a4, avx2)),
    ]
    for build in (avx2, a4):
        comparisons.extend(
            [((build, avx2), (build, a4)), ((build, base), (build, avx2))]
        )
    if finalists:
        # Compare search kernels on one fixed graph, and measure each candidate's
        # own graph with both stock search and the kernel that built it.
        searches[base] = (base, four, *finalists)
        for build in (four, *finalists):
            searches[build] = (base, build)
        searches["baseline-repeat"] = (base,)
        comparisons.extend(
            [
                ((base, base), (four, base)),
                ((base, base), ("baseline-repeat", base)),
                ((avx2, base), (base, base)),
                ((a4, base), (four, base)),
                ((base, base), (base, four)),
                ((four, base), (four, four)),
            ]
        )
        for build in finalists:
            comparisons.extend(
                [
                    ((four, base), (build, base)),
                    ((base, base), (build, base)),
                    ((base, base), (base, build)),
                    ((base, four), (base, build)),
                    ((build, base), (build, build)),
                    ((base, base), (build, build)),
                ]
            )
    return searches, comparisons


def read(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as source:
        return json.load(source)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with (
        gzip.open(tmp, "wt", compresslevel=3) if path.suffix == ".gz" else tmp.open("w")
    ) as dest:
        json.dump(value, dest, separators=(",", ":"), allow_nan=False)
        dest.write("\n")
    os.replace(tmp, path)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def native(work, args, threads, stderr=None, cpu=None):
    env = {
        **os.environ,
        **{
            key: str(threads)
            for key in (
                "LANCE_CPU_THREADS",
                "LANCE_IO_THREADS",
                "RAYON_NUM_THREADS",
                "TOKIO_WORKER_THREADS",
            )
        },
    }
    # Keep index-build spill files on the workspace filesystem, including on hosts with a tmpfs /tmp.
    parent = Path(stderr.name).parent if stderr is not None else work
    with tempfile.TemporaryDirectory(dir=parent, prefix=".scratch-") as scratch:
        env["TMPDIR"] = scratch
        cmd = [work / "bin/driver", *map(str, args)]
        if cpu is not None:
            cmd = ["taskset", "-c", str(cpu), *cmd]
        output = subprocess.check_output(cmd, env=env, stderr=stderr)
    return json.loads(output)


def worker(work, args, threads, kernel, control, trace, log, cpu=None):
    arm = "native-control" if control else kernel
    with log.open("ab") as stderr:
        out = native(
            work, [arm, "trace" if trace else "timed", *args], threads, stderr, cpu
        )
    if (
        out["arm"] != arm
        or out["trace"] != trace
        or (not control and out["kernel"] != KERNELS[kernel])
    ):
        raise ValueError(f"Unexpected worker dispatch for {kernel}/{args[0]}")
    if trace != (out["calls"] > 0):
        raise ValueError(f"Unexpected traced pair count for {args[0]}: {out['calls']}")
    return out


def matrix(smoke):
    return dict(
        parts=[4] if smoke else [1024, 2048],
        rounds=1 if smoke else 3,
        probes=[2] if smoke else [16, 64],
        concurrency=[1, 4],
        k=[10, 100],
        rows=1024 if smoke else 1_000_000,
        queries=8 if smoke else 512,
    )


@contextlib.contextmanager
def workspace_lock(work):
    fd = os.open(work, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)
