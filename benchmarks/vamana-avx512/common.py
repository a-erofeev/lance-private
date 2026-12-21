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
KERNELS = {
    "baseline": "l2_f32_avx512",
    "avx512-4acc": "l2_f32_avx512_4acc",
    "avx2-baseline": "l2_f32_avx_fma",
    "avx2-a4u4": "l2_f32_avx2_fma_4acc",
}
ARMS = tuple(KERNELS)
BUILDS = (*ARMS, "baseline-repeat")
CONTROLLED = ("baseline", "avx512-4acc", "avx512-4acc-repeat", "baseline-repeat")


def build_kernel(label):
    return label.removesuffix("-repeat")


def index_plan():
    """Compare search on each fixed UUID and build with the same search kernel."""
    stock, four, avx2, a4 = ARMS
    searches = {build: ARMS for build in ARMS}
    searches["baseline-repeat"] = (stock,)
    pairs = [
        ((build, left), (build, right))
        for build in ARMS
        for left, right in ((stock, four), (avx2, a4), (stock, avx2), (four, a4))
    ]
    pairs.extend(
        ((left, stock), (right, stock))
        for left, right in (
            (stock, four),
            (avx2, a4),
            (stock, avx2),
            (four, a4),
            (stock, "baseline-repeat"),
        )
    )
    return searches, pairs


def ordered(items, offset, reverse):
    shift = offset % len(items)
    sequence = items[shift:] + items[:shift]
    return sequence[::-1] if reverse else sequence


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
        cmd = [work / "bin/vamana-driver", *map(str, args)]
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
    return {
        "quality_seeds": [1729] if smoke else [1729, 3253, 7907],
        "parts": [4] if smoke else [1024, 2048],
        "rounds": 1 if smoke else 3,
        "probes": [2] if smoke else [16, 64],
        "concurrency": [1, 4],
        "k": [10, 100],
        "rows": 1024 if smoke else 1_000_000,
        "queries": 8 if smoke else 512,
    }


@contextlib.contextmanager
def workspace_lock(work):
    fd = os.open(work, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)
