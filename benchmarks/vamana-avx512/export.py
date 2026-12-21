#!/usr/bin/env python3
"""Verify raw benchmark results and produce a size-limited, reproducible transfer package."""

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import os
import tarfile
import tempfile
from itertools import product
from pathlib import Path

from common import (
    ARMS,
    BUILDS,
    CONTROLLED,
    DATA,
    KERNELS,
    build_kernel,
    index_plan,
    read,
)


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
    with (
        gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as tar,
    ):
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
    metrics = {
        "queries": n,
        "elapsed_ns": q["elapsed_ns"],
        "qps": round(n * 1e9 / q["elapsed_ns"], 6),
        "p50_ms": latency[math.ceil(0.50 * n) - 1] / 1e6,
        "p95_ms": latency[math.ceil(0.95 * n) - 1] / 1e6,
        "hits": hits,
        "denominator": n * k,
        "recall": hits / (n * k),
        "short_queries": short,
    }
    return metrics, answers


def compare(left, right, examples, limit, keys, source_ids):
    counts = {
        "sets_changed": 0,
        "ordered_ids_changed": 0,
        "same_set_reordered": 0,
        "shared_distance_bits_changed_queries": 0,
        "true_hits_gained": 0,
        "true_hits_lost": 0,
    }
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


def checked_build(folder, build, cfg, ds, parts, uuids, seed=None):
    rec = read(folder / build / "build.json")
    b = timed_record(rec, build_kernel(build), cfg)
    if (
        not b["uuid"]
        or b["uuid"] in uuids
        or b["elapsed_ns"] <= 0
        or (b["index_type"], b["dimension"], b["rows"], b["partitions"], b["seed"])
        != ("IVF_VAMANA_FLAT", DATA[ds][0], cfg["matrix"]["rows"], parts, seed)
        or not 1 <= b["nonempty"] <= parts
        or (seed is None and (b["centers"] is not None or b["audit"]))
        or b["graph_calls"] != 0
    ):
        raise ValueError(f"Wrong or reused index: {folder}/{build}")
    uuids.add(b["uuid"])
    return rec, b


def checked_query(folder, build, search, cfg, uuid, probe, k, c):
    rec = read(folder / build / f"p{probe}-k{k}-c{c}-{search}.json.gz")
    q = timed_record(rec, search, cfg)
    if (
        q["uuid"],
        q["probes"],
        q["k"],
        q["ef"],
        q["effective_list"],
        q["concurrency"],
    ) != (uuid, probe, k, max(64, k), max(64, 2 * k), c):
        raise ValueError(
            f"Query operating point or index UUID mismatch: {folder}/{build}"
        )
    return rec, q


def fingerprints(b):
    def hashes(name):
        return sorted(value for key, value in b["audit"] if key == name)

    samples, initial = hashes("sample"), hashes("init")
    partitions = {
        key: value for key, value in b["audit"] if key.startswith("partition-")
    }
    if (
        not samples
        or not initial
        or not b["centers"]
        or len(partitions) != b["nonempty"]
        or len(samples) + len(initial) + len(partitions) != len(b["audit"])
    ):
        raise ValueError(
            "Incomplete controlled IVF training or Vamana graph fingerprints"
        )
    return samples, initial, b["centers"], partitions


def changed_partitions(a, b):
    return sum(a.get(key) != b.get(key) for key in a.keys() | b.keys())


def load_reference(run, ds, cfg):
    spec = cfg["matrix"]
    reference = read(run / "reference" / (ds + ".json"))
    inputs = reference["metadata"]
    truth = reference["truth"]

    if (
        len(truth) != spec["queries"]
        or any(
            len(t) != 100 or len(set(t)) != 100 or min(t) < 0 or max(t) >= spec["rows"]
            for t in truth
        )
        or source_digest(truth) != inputs["files"]["truth.json"]
        or source_digest(inputs) != cfg["inputs"][cfg["mode"] + "/" + ds]
    ):
        raise ValueError(f"Reference differs from the prepared corpus: {ds}")
    return inputs, truth


def controlled_quality(run, cfg, uuids):
    spec, ds = cfg["matrix"], "gist1m"
    p = spec["parts"][0]
    inputs, truth = load_reference(run, ds, cfg)
    checks, effects = [], []
    for seed in spec["quality_seeds"]:
        folder = run / "controlled" / f"{ds}-p{p}" / f"s{seed}"
        builds = {
            arm: checked_build(folder, arm, cfg, ds, p, uuids, seed)[1]
            for arm in CONTROLLED
        }
        audited = {arm: fingerprints(b) for arm, b in builds.items()}
        base, four = "baseline", "avx512-4acc"
        left, right = audited[base], audited[four]
        comparison = {"dataset": ds, "parts": p, "seed": seed, "build_threads": 1}
        same_inputs = all(item[:2] == left[:2] for item in audited.values())
        reproducible = {
            label: audited[label] == audited[label + "-repeat"]
            for label in (base, four)
        }
        mismatches = dict.fromkeys((base, four), 0)
        potential = []
        for probe, k in product(spec["probes"], spec["k"]):
            batch = {}
            truths = [set(row[:k]) for row in truth]
            for arm, b in builds.items():
                _, q = checked_query(folder, arm, base, cfg, b["uuid"], probe, k, 1)
                batch[arm] = summarize_search(q, truths, inputs)
            for label in (base, four):
                aa = compare(
                    batch[label][1], batch[label + "-repeat"][1], [], 0, {}, ()
                )
                mismatches[label] += bool(
                    aa["ordered_ids_changed"]
                    or aa["shared_distance_bits_changed_queries"]
                )
            lmetrics, rmetrics = batch[base][0], batch[four][0]
            counts = compare(batch[base][1], batch[four][1], [], 0, {}, ())
            if (
                counts["true_hits_gained"] - counts["true_hits_lost"]
                != rmetrics["hits"] - lmetrics["hits"]
            ):
                raise ValueError("Inconsistent controlled hit accounting")
            potential.append(
                dict(
                    **comparison,
                    probes=probe,
                    k=k,
                    search=base,
                    baseline_uuid=builds[base]["uuid"],
                    candidate_uuid=builds[four]["uuid"],
                    baseline_hits=lmetrics["hits"],
                    candidate_hits=rmetrics["hits"],
                    baseline_recall=lmetrics["recall"],
                    candidate_recall=rmetrics["recall"],
                    queries=len(truth),
                    denominator=len(truth) * k,
                    **counts,
                )
            )
        passed = (
            same_inputs and all(reproducible.values()) and not any(mismatches.values())
        )
        checks.append(
            dict(
                **comparison,
                passed=int(passed),
                same_sample_and_initial_centers=int(same_inputs),
                baseline_repeat_model_equal=int(reproducible[base]),
                candidate_repeat_model_equal=int(reproducible[four]),
                baseline_repeat_query_batches_changed=mismatches[base],
                candidate_repeat_query_batches_changed=mismatches[four],
                trained_centers_changed=int(left[2] != right[2]),
                changed_graph_partitions=changed_partitions(left[3], right[3]),
                baseline_nonempty=len(left[3]),
                candidate_nonempty=len(right[3]),
                sample_fingerprints_sha256=source_digest(left[0]),
                init_fingerprints_sha256=source_digest(left[1]),
            )
        )
        if passed:
            effects.extend(potential)
    return checks, effects


def source_digest(obj):
    return hashlib.sha256(
        (json.dumps(obj, separators=(",", ":")) + "\n").encode()
    ).hexdigest()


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
    checks = read(run / "dispatch.json")
    searches, pairs = index_plan()
    for ds in DATA:
        for arm in ARMS:
            d = checks[ds + "/" + arm]
            if (
                d["fixtures"] != 5376
                or not 0 < d["graph_calls"] <= d["build_calls"]
                or d["measured_search_calls"] <= 0
                or (not cfg["control"] and d["kernel"] != KERNELS[arm])
            ):
                raise ValueError("Dispatch evidence missing")
    for ds, p in cases:
        inputs, truth = load_reference(run, ds, cfg)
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
            for build in BUILDS:
                rec, b = checked_build(folder, build, cfg, ds, p, uuids)
                id_by_build[build] = b["uuid"]
                build_rows.append(
                    {
                        "dataset": ds,
                        "parts": p,
                        "round": r,
                        "build": build,
                        "position": rec["position"],
                        "invocation": rec["invocation"],
                        "index_uuid": b["uuid"],
                        "kernel": rec["kernel"],
                        "elapsed_ns": b["elapsed_ns"],
                    }
                )
            for probe, k, c in product(spec["probes"], spec["k"], spec["concurrency"]):
                keys = {
                    "dataset": ds,
                    "parts": p,
                    "round": r,
                    "probes": probe,
                    "k": k,
                    "concurrency": c,
                }
                cells = {}
                truths = [set(t[:k]) for t in truth]
                for build in BUILDS:
                    for search in searches[build]:
                        rec, q = checked_query(
                            folder, build, search, cfg, id_by_build[build], probe, k, c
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
                                effective_list=q["effective_list"],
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
    controls, effects = controlled_quality(run, cfg, uuids)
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
    manifest = {
        "schema": 1,
        "run": run.name,
        "mode": cfg["mode"],
        "native_control": cfg["control"],
        "complete": True,
        "build": cfg["build"],
        "scripts": cfg["scripts"],
        "host": host_data,
        "matrix": spec,
        "dispatch": checks,
        "inputs": training,
        "selection": {"case": case, "round": round_no},
        "timed_builds": len(build_rows),
        "timed_searches": len(search_rows),
        "comparisons": len(comparisons),
        "protocol": {
            "metric": "squared L2",
            "index": "IVF_VAMANA_FLAT",
            "max_degree": 64,
            "construction_list": 100,
            "alpha": 1.2,
            "vamana_graph_seed": 42,
            "requested_ef": "max(64, k)",
            "effective_search_list": "max(64, 2*k) before any partition-size bound",
            "controlled_builds_per_seed": len(CONTROLLED),
            "accepted_quality_seeds": [
                row["seed"] for row in controls if row["passed"]
            ],
            "quality_dataset": "gist1m",
            "quality_partitions": spec["parts"][0],
            "ivf_sample_rate": "min(256, rows/partitions)",
            "filesystem_cache": "retained",
            "p95": "per-batch nearest rank",
        },
    }
    files = {
        "build.tsv": tsv(build_rows),
        "search.tsv": tsv(search_rows),
        "quality.tsv": tsv(comparisons),
        "controlled-checks.tsv": tsv(controls),
    }
    if effects:
        files["controlled-quality.tsv"] = tsv(effects)
    if examples:
        files["examples.tsv"] = tsv(examples)

    def pack():
        manifest["examples"] = len(examples) if "examples.tsv" in files else 0
        files["manifest.json"] = json.dumps(
            manifest, sort_keys=True, separators=(",", ":")
        ).encode()
        return archive(files)

    payload = pack()
    if len(payload) > max_bytes and "examples.tsv" in files:
        del files["examples.tsv"]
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
    accepted = sum(row["passed"] for row in controls)
    print(
        f"Controlled GIST quality: {accepted}/{len(controls)} seeds passed the repeat checks.",
        flush=True,
    )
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
