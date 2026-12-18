#!/usr/bin/env python3
"""Build/search crossover with an independent baseline rebuild for each round."""

import argparse
import os
import re
import shutil
import tempfile
import time
from itertools import product
from pathlib import Path

from common import (
    REPEATS,
    DATA,
    HERE,
    digest,
    matrix,
    index_plan,
    worker,
    read,
    save,
    workspace_lock,
)
from host import CG, check_isa, cpu_list, cpu_set, snapshot


def clone_data(corpus, target):
    # Only immutable Lance data files are hard-linked. Manifests and mutable metadata are private.
    src = corpus / "raw.lance"

    def copy(path, new):
        if Path(path).relative_to(src).parts[0] == "data":
            return os.link(path, new)
        return shutil.copy2(path, new)

    shutil.copytree(src, target, copy_function=copy)


def trace_dispatch(work, run, cfg, threads, searches):
    arms = sorted(
        {REPEATS.get(b, b) for b in searches}
        | {k for order in searches.values() for k in order}
    )
    results = {}
    for dataset, (dim, _) in DATA.items():
        corpus = work / "data/smoke" / dataset
        for arm in arms:
            with tempfile.TemporaryDirectory(dir=run, prefix=".trace-") as tmp:
                target = Path(tmp) / "index.lance"
                clone_data(corpus, target)

                def run_op(args):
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
                if q["result"]["measured_calls"] <= 0:
                    raise ValueError(
                        "Measured index search did not execute the selected pair kernel"
                    )
                results[dataset + "/" + arm] = dict(
                    kernel=b["kernel"],
                    fixtures=fixtures["result"]["fixtures"],
                    build_calls=b["calls"],
                    measured_search_calls=q["result"]["measured_calls"],
                )
    save(run / "dispatch.json", results)


def measure_build(
    work,
    run,
    dest,
    dataset,
    parts,
    replica,
    build,
    build_pos,
    cfg,
    threads,
    search_arms,
):
    dest.parent.mkdir(parents=True, exist_ok=True)
    spec = cfg["matrix"]
    dim = DATA[dataset][0]
    corpus = work / "data" / cfg["mode"] / dataset
    arm = REPEATS.get(build, build)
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

    b = run_op(["build", target, dim, spec["rows"], parts], arm)
    save(
        stage / "build.json",
        dict(
            **b, position=build_pos, invocation=read(run / "status.json")["invocation"]
        ),
    )
    uuid = b["result"]["uuid"]
    for idx, (p, k, c) in enumerate(
        product(spec["probes"], spec["k"], spec["concurrency"])
    ):
        offset = (replica + build_pos + idx) % len(search_arms)
        order = search_arms[offset:] + search_arms[:offset]
        for pos, search in enumerate(order):
            res = run_op(["query", target, corpus, dim, uuid, k, p, c], search)
            save(stage / f"p{p}-k{k}-c{c}-{search}.json.gz", dict(**res, position=pos))
    shutil.rmtree(target)
    stage.rename(dest)


def benchmark(args):
    work = args.work_dir.resolve()
    smoke = args.mode == "smoke"
    tune = args.tune or bool(args.resume and args.resume.startswith("tune-"))
    prefix_mode = ("tune-" if tune else "") + args.mode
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
        check_isa(cpus, ("avx512f", "avx2", "fma") if tune else ("avx512f",))
    build_info = read(work / "bin/build.json")
    if digest(work / "bin/driver") != build_info["driver_sha256"]:
        raise ValueError("Driver differs from build receipt")
    threads = min(2, len(cpu_set(cpus))) if smoke else len(cpu_set(cpus))
    specs = matrix(smoke)
    if not smoke and threads > 4:
        specs["concurrency"].append(threads)
    inputs = {}
    for mode in {"smoke", args.mode}:
        for ds in DATA:
            corpus = work / "data" / mode / ds
            receipt = read(corpus / "data.json")
            if any(digest(corpus / f) != h for f, h in receipt["files"].items()):
                raise ValueError(f"Prepared data changed: {mode}/{ds}")
            inputs[f"{mode}/{ds}"] = digest(corpus / "data.json")
    machine = snapshot(cpus, work)
    cfg = dict(
        schema=1,
        scripts={
            p.name: digest(p)
            for p in (
                HERE / "bench.py",
                HERE / "common.py",
                HERE / "host.py",
                HERE / "export.py",
                HERE / "run-isolated.sh",
            )
        },
        mode=args.mode,
        control=args.native_control,
        matrix=specs,
        build=build_info,
        inputs=inputs,
        threads=threads,
        cpus=cpus,
        cpu=machine["cpu"],
        flags=machine["flags"],
        microcode=machine["microcode"],
        reserved=os.environ.get("BENCH_RESERVED"),
        numa_node=os.environ.get("BENCH_NODE"),
    )
    if tune:
        from tuning import micro_spec

        cfg["micro"] = micro_spec(min(cpu_set(cpus)), smoke)
        cfg["scripts"]["tuning.py"] = digest(HERE / "tuning.py")
    runs = work / "runs"
    runs.mkdir(exist_ok=True)
    if args.resume:
        if not re.fullmatch(
            prefix_mode + r"-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9_]+", args.resume
        ):
            raise ValueError("Use the printed run directory name for resume")
        run = runs / args.resume
        if read(run / "config.json") != cfg:
            raise ValueError(
                "CPU, driver, source data or matrix differs from the original run"
            )
    else:
        prefix = time.strftime(prefix_mode + "-%Y%m%dT%H%M%SZ-", time.gmtime())
        run = Path(tempfile.mkdtemp(prefix=prefix, dir=runs))
        save(run / "config.json", cfg)
        save(run / "host-start.json", machine)
        for ds in DATA:
            corpus = work / "data" / args.mode / ds
            save(
                run / "reference" / (ds + ".json"),
                dict(
                    metadata=read(corpus / "data.json"),
                    truth=read(corpus / "truth.json"),
                ),
            )
    print(f"Results: {run}\nResume with --resume {run.name}", flush=True)
    from export import export

    if args.resume and read(run / "status.json")["state"] == "complete":
        package = export(run)
        print(f"Transfer {package} ({package.stat().st_size:,} bytes)", flush=True)
        return
    invocation = str(time.time_ns())
    save(run / "invocations" / (invocation + "-start.json"), machine)
    save(run / "status.json", {"state": "running", "invocation": invocation})
    try:
        finalists = None
        if tune:
            from tuning import micro_evidence, run_micro

            run_micro(work, run, cfg)
            decision, _ = micro_evidence(run, cfg)
            selected = run / "selection.json"
            if selected.exists() and read(selected) != decision:
                raise ValueError("Microbenchmark decision differs on resume")
            save(selected, decision)
            finalists = decision["finalists"]
            print(
                "AVX-512 counts by scope:",
                {scope: v["selected_count"] for scope, v in decision["scopes"].items()},
                flush=True,
            )
            print(
                "AVX-512 index finalists:",
                finalists or "keep four; skip AVX-512 rebuilds",
                flush=True,
            )
        searches, _ = index_plan(finalists)
        builds = tuple(searches)
        if not (run / "dispatch.json").exists():
            trace_dispatch(work, run, cfg, threads, searches)
        for ds, parts, r in product(DATA, specs["parts"], range(specs["rounds"])):
            offset = r * len(builds) // specs["rounds"]
            order = builds[offset:] + builds[:offset]
            # In the tuning matrix every pair of build variants runs in both orders.
            if tune and r == 1:
                order = builds[::-1]
            for pos, build in enumerate(order):
                dest = run / f"{ds}-p{parts}" / f"r{r}" / build
                if dest.is_dir():
                    continue
                print(
                    f"{ds} P={parts} round {r + 1}/{specs['rounds']} {build}",
                    flush=True,
                )
                measure_build(
                    work,
                    run,
                    dest,
                    ds,
                    parts,
                    r,
                    build,
                    pos,
                    cfg,
                    threads,
                    searches[build],
                )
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
    parser.add_argument("--resume")
    parser.add_argument(
        "--tune",
        action="store_true",
        help="screen accumulators, then benchmark forced AVX2 and selected AVX-512 builds",
    )
    args = parser.parse_args()
    with workspace_lock(args.work_dir):
        benchmark(args)


if __name__ == "__main__":
    main()
