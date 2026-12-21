#!/usr/bin/env python3
"""Build/search crossover with an independent baseline rebuild for each round."""

import argparse
import errno
import os
import re
import shutil
import tempfile
import time
from itertools import product
from pathlib import Path

from common import (
    ARMS,
    BUILDS,
    CONTROLLED,
    DATA,
    HERE,
    build_kernel,
    digest,
    index_plan,
    matrix,
    ordered,
    read,
    save,
    worker,
    workspace_lock,
)
from host import CG, check_isa, cpu_list, cpu_set, snapshot


def clone_data(corpus, target):
    # Only immutable Lance data files are hard-linked. Manifests and mutable metadata are private.
    src = corpus / "raw.lance"

    def copy(path, new):
        if Path(path).relative_to(src).parts[0] == "data":
            try:
                return os.link(path, new)
            except OSError as exc:
                if exc.errno not in (
                    errno.EXDEV,
                    errno.EPERM,
                    errno.EACCES,
                    errno.EMLINK,
                ):
                    raise
        return shutil.copy2(path, new)

    shutil.copytree(src, target, copy_function=copy)


def trace_dispatch(work, run, cfg, threads):
    results = {}
    for dataset, (dim, _) in DATA.items():
        corpus = Path(cfg["data_dir"]) / "smoke" / dataset
        for arm in ARMS:
            with tempfile.TemporaryDirectory(dir=run, prefix=".trace-") as tmp:
                target = Path(tmp) / "index.lance"
                clone_data(corpus, target)

                def run_op(args, arm=arm):
                    return worker(
                        work,
                        args,
                        threads,
                        arm,
                        cfg["control"],
                        True,
                        run / "worker.log",
                    )

                fixtures = run_op(["check"])
                b = run_op(["build", target, dim, 1024, 4])
                q = run_op(
                    ["query", target, corpus, dim, b["result"]["uuid"], 10, 2, 1]
                )
                if not 0 < b["result"]["graph_calls"] <= b["calls"]:
                    raise ValueError(
                        "No L2 calls recorded during Vamana graph construction"
                    )
                if q["result"]["measured_calls"] <= 0:
                    raise ValueError(
                        "Measured index search did not execute the selected pair kernel"
                    )
                results[dataset + "/" + arm] = {
                    "kernel": b["kernel"],
                    "fixtures": fixtures["result"]["fixtures"],
                    "build_calls": b["calls"],
                    "graph_calls": b["result"]["graph_calls"],
                    "measured_search_calls": q["result"]["measured_calls"],
                }
    save(run / "dispatch.json", results)


def measure_build(
    work, run, dest, dataset, parts, replica, build, build_pos, cfg, threads, seed=None
):
    dest.parent.mkdir(parents=True, exist_ok=True)
    spec = cfg["matrix"]
    dim = DATA[dataset][0]
    corpus = Path(cfg["data_dir"]) / cfg["mode"] / dataset
    arm = build_kernel(build)
    # A completed arm contains the build and every query on that exact UUID.
    # After an interruption only the unpublished arm is restarted.
    stage = dest.parent / ("." + dest.name + ".pending")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()
    target = stage / "index.lance"
    clone_data(corpus, target)

    def run_op(args, kern):
        return worker(
            work, args, threads, kern, cfg["control"], False, stage / "worker.log"
        )

    build_args = ["build", target, dim, spec["rows"], parts]
    if seed is not None:
        build_args[0] = "build-controlled"
        build_args.append(seed)
    b = run_op(build_args, arm)
    save(
        stage / "build.json",
        dict(
            **b, position=build_pos, invocation=read(run / "status.json")["invocation"]
        ),
    )
    uuid = b["result"]["uuid"]
    searches = index_plan()[0][build] if seed is None else ("baseline",)
    concurrency = spec["concurrency"] if seed is None else [1]
    for idx, (p, k, c) in enumerate(product(spec["probes"], spec["k"], concurrency)):
        order = ordered(searches, replica + build_pos + idx, (replica + idx) % 2)
        for pos, search in enumerate(order):
            res = run_op(["query", target, corpus, dim, uuid, k, p, c], search)
            save(stage / f"p{p}-k{k}-c{c}-{search}.json.gz", dict(**res, position=pos))
    shutil.rmtree(target)
    stage.rename(dest)


def benchmark(args):
    work = args.work_dir.resolve()
    smoke = args.mode == "smoke"
    if args.native_control and not smoke:
        raise ValueError("Native A/A control is only available in smoke mode")
    cpus = cpu_list(os.sched_getaffinity(0))
    if not smoke:
        group = Path("/proc/self/cgroup").read_text().strip().split("::")[-1]
        if (
            not os.environ.get("BENCH_GROUP")
            or Path(group).name != os.environ["BENCH_GROUP"]
            or cpu_set(os.environ["BENCH_CPUS"]) != cpu_set(cpus)
            or (CG / group.lstrip("/") / "cpuset.cpus.partition").read_text().strip()
            != "root"
        ):
            raise ValueError("Full measurements require run-isolated.sh")
    if not args.native_control:
        check_isa(cpus)
    build_info = read(work / "bin/vamana-build.json")
    if (
        build_info["index"] != "IVF_VAMANA_FLAT"
        or digest(work / "bin/vamana-driver") != build_info["driver_sha256"]
    ):
        raise ValueError("Driver differs from build receipt")
    threads = min(2, len(cpu_set(cpus))) if smoke else len(cpu_set(cpus))
    specs = matrix(smoke)
    if not smoke and threads > 4:
        specs["concurrency"].append(threads)
    runs = work / "runs"
    if args.resume and not re.fullmatch(
        "vamana-" + args.mode + r"-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9_]+", args.resume
    ):
        raise ValueError("Use the printed Vamana run directory name for resume")
    old = read(runs / args.resume / "config.json") if args.resume else {}
    data_dir = (args.data_dir or Path(old.get("data_dir", work / "data"))).resolve()
    inputs = {}
    for mode in {"smoke", args.mode}:
        for ds in DATA:
            corpus = data_dir / mode / ds
            receipt = read(corpus / "data.json")
            layout = matrix(mode == "smoke")
            query_ids, warm_ids = receipt["query_ids"], receipt["warm_ids"]
            expected_truth = (
                "exhaustive-f64" if mode == "smoke" or ds == "gist1m" else "published"
            )
            if (
                (receipt["dataset"], receipt["rows"], receipt["dimension"])
                != (ds, layout["rows"], DATA[ds][0])
                or receipt["truth"] != expected_truth
                or len(query_ids) != len(set(query_ids))
                or len(query_ids) != layout["queries"]
                or len(warm_ids) != len(set(warm_ids))
                or len(warm_ids) != 32
                or not set(query_ids).isdisjoint(warm_ids)
                or min(query_ids + warm_ids) < 0
                or max(query_ids + warm_ids) >= DATA[ds][1]
                or any(digest(corpus / f) != h for f, h in receipt["files"].items())
            ):
                raise ValueError(f"Prepared data changed: {mode}/{ds}")
            inputs[f"{mode}/{ds}"] = digest(corpus / "data.json")
    machine = snapshot(cpus, work)
    cfg = {
        "schema": 1,
        "index": "IVF_VAMANA_FLAT",
        "data_dir": str(data_dir),
        "scripts": {
            p.name: digest(p)
            for p in (
                HERE / "bench.py",
                HERE / "common.py",
                HERE / "host.py",
                HERE / "export.py",
                HERE / "run-isolated.sh",
            )
        },
        "mode": args.mode,
        "control": args.native_control,
        "matrix": specs,
        "build": build_info,
        "inputs": inputs,
        "threads": threads,
        "cpus": cpus,
        "cpu": machine["cpu"],
        "flags": machine["flags"],
        "microcode": machine["microcode"],
        "reserved": os.environ.get("BENCH_RESERVED"),
        "numa_node": os.environ.get("BENCH_NODE"),
    }
    runs.mkdir(exist_ok=True)
    if args.resume:
        run = runs / args.resume
        if old != cfg:
            raise ValueError(
                "CPU, driver, source data or matrix differs from the original run"
            )
    else:
        prefix = time.strftime(
            "vamana-" + args.mode + "-%Y%m%dT%H%M%SZ-", time.gmtime()
        )
        run = Path(tempfile.mkdtemp(prefix=prefix, dir=runs))
        save(run / "host-start.json", machine)
        for ds in DATA:
            corpus = data_dir / args.mode / ds
            save(
                run / "reference" / (ds + ".json"),
                {
                    "metadata": read(corpus / "data.json"),
                    "truth": read(corpus / "truth.json"),
                },
            )
        save(run / "config.json", cfg)
    print(f"Results: {run}\nResume with --resume {run.name}", flush=True)
    from export import export

    if (
        args.resume
        and (run / "status.json").exists()
        and read(run / "status.json")["state"] == "complete"
    ):
        package = export(run)
        print(f"Transfer {package} ({package.stat().st_size:,} bytes)", flush=True)
        return
    invocation = str(time.time_ns())
    save(run / "invocations" / (invocation + "-start.json"), machine)
    save(run / "status.json", {"state": "running", "invocation": invocation})
    try:
        if not (run / "dispatch.json").exists():
            trace_dispatch(work, run, cfg, threads)
        for ds, parts, r in product(DATA, specs["parts"], range(specs["rounds"])):
            case = list(DATA).index(ds) * len(specs["parts"]) + specs["parts"].index(
                parts
            )
            order = ordered(BUILDS, case + r // 2, r % 2)
            for pos, build in enumerate(order):
                dest = run / f"{ds}-p{parts}" / f"r{r}" / build
                if dest.is_dir():
                    continue
                print(
                    f"{ds} P={parts} round {r + 1}/{specs['rounds']} {build}",
                    flush=True,
                )
                measure_build(work, run, dest, ds, parts, r, build, pos, cfg, threads)
        ds, parts = "gist1m", specs["parts"][0]
        for r, seed in enumerate(specs["quality_seeds"]):
            for pos, build in enumerate(ordered(CONTROLLED, r, r % 2)):
                dest = run / "controlled" / f"{ds}-p{parts}" / f"s{seed}" / build
                if dest.is_dir():
                    continue
                print(f"{ds} controlled P={parts} seed={seed} {build}", flush=True)
                measure_build(work, run, dest, ds, parts, r, build, pos, cfg, 1, seed)
        end = snapshot(cpus, work)
        save(run / "host-end.json", end)
        save(run / "invocations" / (invocation + "-end.json"), end)
        save(run / "status.json", {"state": "verifying", "invocation": invocation})
        package = export(run, finishing=True)
        save(run / "status.json", {"state": "complete", "invocation": invocation})
        print(f"Transfer {package} ({package.stat().st_size:,} bytes)", flush=True)
    except BaseException:
        save(run / "status.json", {"state": "interrupted", "invocation": invocation})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("smoke", "full"))
    parser.add_argument(
        "--native-control",
        action="store_true",
        help="local A/A smoke check on a CPU without AVX-512",
    )
    parser.add_argument("--work-dir", type=Path, default=HERE / "work")
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="existing prepared root containing smoke/ and full/",
    )
    parser.add_argument("--resume")
    args = parser.parse_args()
    with workspace_lock(args.work_dir):
        benchmark(args)


if __name__ == "__main__":
    main()
