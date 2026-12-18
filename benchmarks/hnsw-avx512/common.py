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


def native(work, args, threads, stderr=None):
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
        output = subprocess.check_output(
            [work / "bin/driver", *map(str, args)], env=env, stderr=stderr
        )
    return json.loads(output)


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
