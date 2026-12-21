#!/usr/bin/env python3
"""Prepare Lance data and independent top-100 references from original TexMex files."""

import argparse
import math
import os
import struct
import tempfile
from pathlib import Path

from common import DATA, HERE, digest, matrix, native, read, save, workspace_lock


def selected_records(path, width, count, ids):
    size = 4 * (width + 1)
    if path.stat().st_size != count * size:
        raise ValueError(f"{path}: expected {count} records of width {width}")
    with path.open("rb") as f:
        for i in ids:
            f.seek(i * size)
            record = f.read(size)
            if int.from_bytes(record[:4], "little") != width:
                raise ValueError(f"{path}: wrong header at row {i}")
            yield record[4:]


def prepare(work, name, directory, smoke, threads):
    dim, query_count = DATA[name]
    spec = matrix(smoke)
    rows, nq = spec["rows"], spec["queries"]
    base, queries, official = [
        directory / (name[:-2] + suffix)
        for suffix in ("_base.fvecs", "_query.fvecs", "_groundtruth.ivecs")
    ]
    if base.stat().st_size != 1_000_000 * (dim + 1) * 4:
        raise ValueError(f"{base}: expected original one-million-row base")
    parent = work / "data" / ("smoke" if smoke else "full")
    parent.mkdir(parents=True, exist_ok=True)
    dest = parent / name
    # Reuse only a completed input derived from the same immutable originals.
    originals = {p.name: digest(p) for p in (base, queries, official)}
    if dest.exists():
        receipt = read(dest / "data.json")
        if (
            receipt["sources"] != originals
            or receipt["rows"] != rows
            or receipt["dimension"] != dim
            or any(digest(dest / f) != h for f, h in receipt["files"].items())
        ):
            raise ValueError(
                f"Existing corpus differs: use a fresh --work-dir ({dest})"
            )
        print(f"Verified {dest}", flush=True)
        return
    with tempfile.TemporaryDirectory(dir=parent, prefix=f".{name}-") as tmp:
        stage = Path(tmp) / name
        stage.mkdir()
        warm = list(range(query_count - 32, query_count))
        measured = [i * (query_count - len(warm) - 1) // (nq - 1) for i in range(nq)]
        for file, ids in (("queries.f32", measured), ("warm.f32", warm)):
            with (stage / file).open("wb") as f:
                for record in selected_records(queries, dim, query_count, ids):
                    if not all(
                        math.isfinite(x) for x in struct.unpack(f"<{dim}f", record)
                    ):
                        raise ValueError("Nonfinite query")
                    f.write(record)
        vendor = [
            list(struct.unpack("<100i", row))
            for row in selected_records(official, 100, query_count, measured)
        ]
        if any(
            len(set(ids)) != 100 or min(ids) < 0 or max(ids) >= 1_000_000
            for ids in vendor
        ):
            raise ValueError("Invalid source ground truth")
        compute = smoke or name == "gist1m"
        print(f"{name}: writing {rows:,} rows and preparing top-100", flush=True)
        native(work, ["ingest", base, stage / "raw.lance", dim, rows], threads)
        truth = (
            native(work, ["reference", base, stage, dim, rows], threads)
            if compute
            else vendor
        )
        if len(truth) != nq or any(
            len(set(t)) != 100 or min(t) < 0 or max(t) >= rows for t in truth
        ):
            raise ValueError("Invalid top-100 reference")
        save(stage / "truth.json", truth)
        files = {
            f: digest(stage / f) for f in ("queries.f32", "warm.f32", "truth.json")
        }
        files.update(
            {
                str(f.relative_to(stage)): digest(f)
                for f in (stage / "raw.lance").rglob("*")
                if f.is_file()
            }
        )
        save(
            stage / "data.json",
            {
                "dataset": name,
                "rows": rows,
                "dimension": dim,
                "sources": originals,
                "files": files,
                "query_ids": measured,
                "warm_ids": warm,
                "truth": "exhaustive-f64" if compute else "published",
            },
        )
        stage.rename(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, default=HERE / "work")
    parser.add_argument("--sift", type=Path, default=os.environ.get("SIFT1M_DIR"))
    parser.add_argument("--gist", type=Path, default=os.environ.get("GIST1M_DIR"))
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args()
    if not args.sift or not args.gist or args.threads < 1:
        parser.error("provide both source directories and a positive thread count")
    work = args.work_dir.resolve()
    with workspace_lock(work):
        if not (work / "bin/vamana-build.json").is_file():
            parser.error("build the benchmark driver first")
        for smoke in [True] if args.smoke_only else [True, False]:
            for name, src in (("sift1m", args.sift), ("gist1m", args.gist)):
                prepare(work, name, src.resolve(), smoke, args.threads)


if __name__ == "__main__":
    main()
