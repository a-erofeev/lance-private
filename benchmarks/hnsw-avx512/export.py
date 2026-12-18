#!/usr/bin/env python3
"""Verify raw benchmark results and produce a size-limited, reproducible transfer package."""

import argparse
import csv
import gzip
import hashlib
import json
import io
import math
import os
import tarfile
import tempfile
from itertools import product
from pathlib import Path

from common import DATA, KERNELS, REPEATS, index_plan, read


def tsv(rows):
    out = io.StringIO(newline="")
    writer = csv.DictWriter(
        out, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def archive(files):
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as compressed:
        with tarfile.open(
            fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT
        ) as tar:
            for name, data in sorted(files.items()):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                member.mode = 0o644
                tar.addfile(member, io.BytesIO(data))
    return out.getvalue()


def timed_record(record, arm, cfg):
    actual = "native-control" if cfg["control"] else arm
    if (
        record["arm"] != actual
        or record["trace"]
        or record["calls"] != 0
        or (not cfg["control"] and record["kernel"] != KERNELS[arm])
    ):
        raise ValueError(f"Unverified timed worker for {arm}")
    return record["result"]


def summarize_search(q, truths, inputs):
    n, k, row_count = len(truths), q["k"], inputs["rows"]
    if (
        len(q["samples"]) != n
        or q["elapsed_ns"] <= 0
        or "ANNSubIndex" not in q["plan"]
        or q["measured_calls"]
    ):
        raise ValueError("Incomplete or unindexed query batch")
    answers, latency, hits, short = [], [], 0, 0
    for i, (index, ns, ids, bits) in enumerate(q["samples"]):
        if (
            index != i
            or ns <= 0
            or len(ids) != len(bits)
            or len(set(ids)) != len(ids)
            or len(ids) > k
            or any(not 0 <= v < row_count for v in ids)
            or any(not 0 <= v < 0x7F800000 for v in bits)
        ):
            raise ValueError(f"Invalid ANN output for query {i}")
        truth = truths[i]
        answers.append((ids, bits, set(ids) & truth))
        hits += len(answers[-1][2])
        short += len(ids) < k
        latency.append(ns)
    latency.sort()
    metrics = dict(
        queries=n,
        elapsed_ns=q["elapsed_ns"],
        qps=round(n * 1e9 / q["elapsed_ns"], 6),
        p50_ms=latency[math.ceil(0.50 * n) - 1] / 1e6,
        p95_ms=latency[math.ceil(0.95 * n) - 1] / 1e6,
        hits=hits,
        denominator=n * k,
        recall=hits / (n * k),
        short_queries=short,
    )
    return metrics, answers


def compare(left, right, examples, limit, keys, source_ids):
    counts = dict(
        sets_changed=0,
        ordered_ids_changed=0,
        same_set_reordered=0,
        shared_distance_bits_changed_queries=0,
        true_hits_gained=0,
        true_hits_lost=0,
    )
    if len(left) != len(right):
        raise ValueError("Paired batches have different query counts")
    for i, ((a, da, ta), (b, db, tb)) in enumerate(zip(left, right)):
        set_change = set(a) != set(b)
        bits_a = dict(zip(a, da))
        bits_change = any(id_ in bits_a and bits_a[id_] != d for id_, d in zip(b, db))
        gained, lost = tb - ta, ta - tb
        counts["sets_changed"] += set_change
        counts["ordered_ids_changed"] += a != b
        counts["same_set_reordered"] += not set_change and a != b
        counts["shared_distance_bits_changed_queries"] += bits_change
        counts["true_hits_gained"] += len(gained)
        counts["true_hits_lost"] += len(lost)
        if (set_change or bits_change or a != b) and len(examples) < limit:
            examples.append(
                dict(
                    **keys,
                    source_query=source_ids[i],
                    gained=",".join(map(str, sorted(gained))),
                    lost=",".join(map(str, sorted(lost))),
                    set_changed=int(set_change),
                    shared_bits_changed=int(bits_change),
                )
            )
    return counts


def export(
    run,
    max_bytes=1_000_000,
    case=None,
    round_no=None,
    max_examples=8,
    *,
    finishing=False,
):
    if max_bytes < 1 or max_examples < 0:
        raise ValueError("Invalid byte or example limit")
    if read(run / "status.json")["state"] != ("verifying" if finishing else "complete"):
        raise ValueError("Resume the incomplete run before exporting")
    cfg = read(run / "config.json")
    spec = cfg["matrix"]
    expected_cases = [(ds, p) for ds, p in product(DATA, spec["parts"])]
    cases = [(ds, p) for ds, p in expected_cases if case in (None, f"{ds}-p{p}")]
    rounds = [r for r in range(spec["rounds"]) if round_no in (None, r)]
    if not cases or not rounds:
        raise ValueError("Unknown case or round")
    build_rows, search_rows, comparisons, examples = [], [], [], []
    uuids = set()
    training = {}
    finalists = None
    extras = {}
    if "micro" in cfg:
        from tuning import micro_evidence

        decision, micro = micro_evidence(run, cfg)
        if decision != read(run / "selection.json"):
            raise ValueError("Index selection differs from the measured microbenchmark")
        finalists = decision["finalists"]
        extras = {
            "selection.json": json.dumps(decision, sort_keys=True).encode(),
            "micro.tsv": tsv(micro),
        }
        if not cfg["control"]:
            extras["kernel-assembly.txt"] = (run / "kernel-assembly.txt").read_bytes()
    searches, pairs = index_plan(finalists)
    arms = {REPEATS.get(b, b) for b in searches} | {
        arm for order in searches.values() for arm in order
    }
    checks = read(run / "dispatch.json")
    for ds in DATA:
        for arm in arms:
            d = checks[ds + "/" + arm]
            if min(
                d["fixtures"], d["build_calls"], d["measured_search_calls"]
            ) <= 0 or (not cfg["control"] and d["kernel"] != KERNELS[arm]):
                raise ValueError("Dispatch evidence missing")
    for ds, p in cases:
        reference = read(run / "reference" / (ds + ".json"))
        inputs = reference["metadata"]
        truth = reference["truth"]

        def source_digest(obj):
            return hashlib.sha256(
                (json.dumps(obj, separators=(",", ":")) + "\n").encode()
            ).hexdigest()

        if (
            len(truth) != spec["queries"]
            or any(
                len(t) != 100
                or len(set(t)) != 100
                or min(t) < 0
                or max(t) >= spec["rows"]
                for t in truth
            )
            or source_digest(truth) != inputs["files"]["truth.json"]
            or source_digest(inputs) != cfg["inputs"][cfg["mode"] + "/" + ds]
        ):
            raise ValueError(f"Reference differs from the prepared corpus: {ds}")
        training[ds] = {
            key: inputs[key]
            for key in (
                "rows",
                "dimension",
                "sources",
                "truth",
                "query_ids",
                "warm_ids",
            )
        }
        training[ds]["reference_sha256"] = inputs["files"]["truth.json"]
        for r in rounds:
            folder = run / f"{ds}-p{p}" / f"r{r}"
            id_by_build = {}
            for build in searches:
                rec = read(folder / build / "build.json")
                arm = REPEATS.get(build, build)
                b = timed_record(rec, arm, cfg)
                if (
                    b["uuid"] in uuids
                    or b["elapsed_ns"] <= 0
                    or (b["dimension"], b["rows"], b["partitions"])
                    != (DATA[ds][0], spec["rows"], p)
                ):
                    raise ValueError("Wrong or reused index")
                uuids.add(b["uuid"])
                id_by_build[build] = b["uuid"]
                build_rows.append(
                    dict(
                        dataset=ds,
                        parts=p,
                        round=r,
                        build=build,
                        position=rec["position"],
                        invocation=rec["invocation"],
                        index_uuid=b["uuid"],
                        kernel=rec["kernel"],
                        elapsed_ns=b["elapsed_ns"],
                    )
                )
            for probe, k, c in product(spec["probes"], spec["k"], spec["concurrency"]):
                keys = dict(
                    dataset=ds, parts=p, round=r, probes=probe, k=k, concurrency=c
                )
                cells = {}
                truths = [set(t[:k]) for t in truth]
                for build in searches:
                    for search in searches[build]:
                        rec = read(
                            folder / build / f"p{probe}-k{k}-c{c}-{search}.json.gz"
                        )
                        q = timed_record(rec, search, cfg)
                        if (
                            q["uuid"],
                            q["probes"],
                            q["k"],
                            q["ef"],
                            q["concurrency"],
                        ) != (id_by_build[build], probe, k, max(64, k), c):
                            raise ValueError(
                                "Query operating point or index UUID mismatch"
                            )
                        metrics, answers = summarize_search(q, truths, inputs)
                        search_rows.append(
                            dict(
                                **keys,
                                build=build,
                                search=search,
                                position=rec["position"],
                                index_uuid=q["uuid"],
                                kernel=rec["kernel"],
                                ef=q["ef"],
                                **metrics,
                            )
                        )
                        cells[build, search] = answers
                for left, right in pairs:
                    labels = dict(
                        **keys,
                        left_build=left[0],
                        left_search=left[1],
                        right_build=right[0],
                        right_search=right[1],
                    )
                    counts = compare(
                        cells[left],
                        cells[right],
                        examples,
                        max_examples,
                        labels,
                        inputs["query_ids"],
                    )
                    comparisons.append(
                        dict(
                            **labels,
                            queries=len(truth),
                            denominator=len(truth) * k,
                            **counts,
                        )
                    )
    host = read(run / "host-start.json")
    end = read(run / "host-end.json")
    host_data = {
        k: host[k] for k in ("cpu", "microcode", "flags", "kernel", "affinity")
    }
    topology_fields = {
        "Architecture",
        "CPU(s)",
        "Thread(s) per core",
        "Core(s) per socket",
        "Socket(s)",
        "NUMA node(s)",
        "L2 cache",
        "L3 cache",
        "CPU max MHz",
        "CPU min MHz",
    }
    host_data["topology"] = {}
    for line in host.get("lscpu", "").splitlines():
        key, _, value = line.partition(":")
        if (
            key in topology_fields
            or key.startswith("NUMA node")
            and key.endswith(" CPU(s)")
        ):
            host_data["topology"][key] = value.strip()
    host_data["memtotal"] = next(
        line for line in host["meminfo"].splitlines() if line.startswith("MemTotal:")
    )

    def counters(snapshot):
        return {
            Path(k).name: v
            for k, v in snapshot["system"].items()
            if Path(k).name
            in (
                "cpuset.cpus.effective",
                "cpuset.mems.effective",
                "memory.events",
                "memory.peak",
                "memory.max",
                "cpu.stat",
            )
        }

    host_data.update(
        threads=cfg["threads"],
        reserved=cfg["reserved"],
        numa_node=cfg["numa_node"],
        start=counters(host),
        end=counters(end),
    )
    host_data["invocations"] = {
        p.stem: counters(read(p)) for p in sorted((run / "invocations").glob("*.json"))
    }
    host_data["governors"] = sorted(
        {v for k, v in host["system"].items() if Path(k).name == "scaling_governor"}
    )
    manifest = dict(
        schema=1,
        run=run.name,
        mode=cfg["mode"],
        native_control=cfg["control"],
        complete=True,
        build=cfg["build"],
        scripts=cfg["scripts"],
        host=host_data,
        matrix=spec,
        dispatch=checks,
        inputs=training,
        selection=dict(case=case, round=round_no),
        timed_builds=len(build_rows),
        timed_searches=len(search_rows),
        comparisons=len(comparisons),
        protocol=dict(
            metric="squared L2",
            index="IVF_HNSW_FLAT",
            m=16,
            ef_construction=100,
            ivf_sample_rate="min(256, rows/partitions)",
            filesystem_cache="retained",
            p95="per-batch nearest rank",
        ),
    )
    if finalists is not None:
        manifest.update(
            campaign="accumulator-tuning",
            micro=cfg["micro"],
            micro_rows=len(micro),
            avx512_finalists=finalists,
            index_search_arms=searches,
        )
    files = {
        **extras,
        "build.tsv": tsv(build_rows),
        "search.tsv": tsv(search_rows),
        "quality.tsv": tsv(comparisons),
    }
    if examples:
        files["examples.tsv"] = tsv(examples)

    def pack():
        manifest["examples"] = len(examples) if "examples.tsv" in files else 0
        if finalists is not None:
            manifest["assembly_included"] = "kernel-assembly.txt" in files
        files["manifest.json"] = json.dumps(
            manifest, sort_keys=True, separators=(",", ":")
        ).encode()
        return archive(files)

    payload = pack()
    for optional in ("examples.tsv", "kernel-assembly.txt"):
        if len(payload) > max_bytes and optional in files:
            del files[optional]
            payload = pack()
    if len(payload) > max_bytes:
        raise ValueError(
            f"Required tables occupy {len(payload)} bytes (limit {max_bytes}). Select --case or --round."
        )
    name = (
        "evidence"
        + (f"-{case}" if case else "")
        + (f"-r{round_no}" if round_no is not None else "")
        + ".tar.gz"
    )
    destination = run / name
    with tempfile.NamedTemporaryFile(dir=run, delete=False) as tmp:
        tmp.write(payload)
    os.replace(tmp.name, destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--max-bytes", type=int, default=1_000_000)
    parser.add_argument("--case", help="for example gist1m-p1024")
    parser.add_argument("--round", type=int, help="zero-based repetition")
    parser.add_argument("--max-examples", type=int, default=8)
    args = parser.parse_args()
    path = export(args.run, args.max_bytes, args.case, args.round, args.max_examples)
    print(f"{path} ({path.stat().st_size:,} bytes)")
