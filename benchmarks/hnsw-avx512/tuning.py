"""Paired AVX-512 accumulator screening, independent confirmation and index selection."""

import math
import random
import re
import shutil
import subprocess
from itertools import product
from pathlib import Path
from statistics import median

from common import KERNELS, REPEATS, read, save, worker

COUNTS = (1, 2, 4, 8)
U8 = tuple(f"a{count}u8" for count in COUNTS)
MICRO_ARMS = (
    *U8,
    "a4u8-repeat",
    "baseline",
    "avx512-4acc",
    "avx2-baseline",
    "avx2-a4u4",
)
DIMS = (128, 960, 1024)
ACCESS = ("hot", "random")
PHASES = ("screen", "confirm")


def micro_spec(cpu, smoke):
    sizes = []
    for cache in Path(f"/sys/devices/system/cpu/cpu{cpu}/cache").glob("index*"):
        if (cache / "type").read_text().strip() in ("Data", "Unified"):
            value = (cache / "size").read_text().strip()
            suffix = value[-1].upper()
            sizes.append(
                int(value[:-1]) * {"K": 1024, "M": 1024**2, "G": 1024**3}[suffix]
                if suffix in "KMG"
                else int(value)
            )
    llc = max(sizes, default=0)
    return dict(
        cpu=cpu,
        cache_bytes=llc,
        random_bytes=256 * 1024 if smoke else max(128 * 1024**2, 2 * llc),
        rounds=1 if smoke else len(MICRO_ARMS),
        smoke=smoke,
        dims=list(DIMS),
        modes=list(ACCESS),
        phases=list(PHASES),
        arms=list(MICRO_ARMS),
    )


def cells(spec):
    return product(PHASES, range(spec["rounds"]), DIMS, ACCESS)


def cell_plan(spec, phase, r, dim, access):
    condition = DIMS.index(dim) * len(ACCESS) + ACCESS.index(access)
    group = PHASES.index(phase) * len(DIMS) * len(ACCESS) + condition
    seed = 924731 + group * 65537 + r * 193
    labels = list(MICRO_ARMS)
    random.Random(condition + 197).shuffle(labels)
    # Odd-order Williams design. Reversing the second square balances predecessor ISA as well as position.
    count = len(labels)
    offsets = [0]
    for i in range(1, count // 2 + 1):
        offsets.extend((i, count - i))
    if phase == "confirm":
        offsets.reverse()
    order = [labels[(i + r) % count] for i in offsets]
    size = 4 * dim * 4 if access == "hot" else spec["random_bytes"]
    rows = (size + 4 * dim - 1) // (4 * dim)
    passes = (
        2
        if spec["smoke"]
        else (max(1, (128 * 1024**2) // (rows * dim)) if access == "hot" else 4)
    )
    return order, seed, size, rows, passes


def cell_path(run, phase, r, dim, access):
    return run / "micro" / phase / f"r{r}-{dim}-{access}.json"


def validate_cell(cfg, cell, batch):
    phase, r, dim, access = cell
    spec = cfg["micro"]
    order, seed, _, rows, passes = cell_plan(spec, *cell)
    if len(batch) != len(order):
        raise ValueError(f"Incomplete micro block {cell}")
    geometry = dict(
        seed=seed,
        dim=dim,
        access=access,
        rows=rows,
        corpus_bytes=rows * dim * 4,
        passes=passes,
        pairs=rows * passes,
        cpu=str(spec["cpu"]),
        query_offset=seed % 16,
        row_offset=seed // 16 % 16,
    )
    for position, (label, record) in enumerate(zip(order, batch)):
        kernel = REPEATS.get(label, label)
        x = record["result"]
        if (
            record["label"] != label
            or record["position"] != position
            or record["trace"]
            or record["calls"] != 0
            or record["arm"] != ("native-control" if cfg["control"] else kernel)
            or (not cfg["control"] and record["kernel"] != KERNELS[kernel])
            or any(x[key] != value for key, value in geometry.items())
            or x["elapsed_ns"] <= 0
            or x["checksum"] <= 0
            or not math.isfinite(x["checksum"])
            or x["fingerprint"] != batch[0]["result"]["fingerprint"]
            or not math.isclose(
                x["checksum"], batch[0]["result"]["checksum"], rel_tol=1e-5
            )
        ):
            raise ValueError(f"Invalid paired measurement for {cell}/{label}")


def assembly(driver):
    """Keep the server's actual loops for checking accumulator chains and compiler unrolling."""
    if not all(shutil.which(tool) for tool in ("nm", "objdump")):
        return "GNU nm or objdump unavailable.\n"
    names = "|".join(map(re.escape, KERNELS.values()))
    symbol = re.compile(r"(?:" + names + r")(?:\.|$)|l2_avx512_u8")
    snippets = []
    with subprocess.Popen(
        ["nm", "-S", "--defined-only", driver], stdout=subprocess.PIPE, text=True
    ) as proc:
        for line in proc.stdout:
            fields = line.split()
            if (
                len(fields) != 4
                or fields[2].lower() != "t"
                or not symbol.search(fields[3])
            ):
                continue
            address, size = (int(value, 16) for value in fields[:2])
            result = subprocess.run(
                [
                    "objdump",
                    "-d",
                    "-M",
                    "intel",
                    "--no-show-raw-insn",
                    f"--start-address={address}",
                    f"--stop-address={address + size}",
                    driver.name,
                ],
                cwd=driver.parent,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                snippets.append(result.stdout)
        if proc.wait():
            return "No symbol table available.\n"
    return "\n".join(snippets) or "No matching text symbols.\n"


def run_micro(work, run, cfg):
    spec = cfg["micro"]
    disassembly = run / "kernel-assembly.txt"
    if not disassembly.exists() and not cfg["control"]:
        pending = disassembly.with_suffix(".tmp")
        pending.write_text(assembly(work / "bin/driver"))
        pending.replace(disassembly)
    diagnostics = run / "micro-checks.json"
    if not diagnostics.exists():
        checks = {
            arm: worker(
                work,
                ["check"],
                1,
                arm,
                cfg["control"],
                True,
                run / "worker.log",
                spec["cpu"],
            )
            for arm in KERNELS
        }
        save(diagnostics, checks)
    for cell in cells(spec):
        dest = cell_path(run, *cell)
        if dest.exists():
            validate_cell(cfg, cell, read(dest))
            continue
        phase, r, dim, access = cell
        if dim == DIMS[0] and access == ACCESS[0]:
            print(
                f"L2 {phase}: round {r + 1}/{spec['rounds']} on CPU {spec['cpu']}",
                flush=True,
            )
        order, seed, size, _, passes = cell_plan(spec, *cell)
        batch = []
        for position, label in enumerate(order):
            result = worker(
                work,
                ["micro", dim, access, size, passes, seed],
                1,
                REPEATS.get(label, label),
                cfg["control"],
                False,
                run / "worker.log",
                spec["cpu"],
            )
            batch.append(dict(label=label, position=position, **result))
        validate_cell(cfg, cell, batch)
        save(dest, batch)


def select(times, rounds):
    scopes = {}
    for scope, dims in [("all", DIMS), *((str(d), (d,)) for d in DIMS)]:
        phases = {}
        for phase in PHASES:

            def ratios(label, reference):
                blocks = []
                for r in range(rounds):
                    logs = [
                        math.log(
                            times[phase, r, d, a, reference]
                            / times[phase, r, d, a, label]
                        )
                        for d, a in product(dims, ACCESS)
                    ]
                    blocks.append(math.exp(sum(logs) / len(logs)))
                return blocks

            noise = ratios("a4u8-repeat", "a4u8")
            margin = max(1.02, median(max(v, 1 / v) for v in noise))
            scores = {}
            for label in U8:
                fixed, current = ratios(label, "a4u8"), ratios(label, "avx512-4acc")
                scores[label] = dict(
                    vs_u8_four=median(fixed),
                    vs_current_four=median(current),
                    wins_both=sum(min(a, b) > 1 for a, b in zip(fixed, current)),
                )
            phases[phase] = dict(margin=margin, scores=scores)

        def fastest(phase):
            scores = phases[phase]["scores"]
            return max(U8, key=lambda a: (scores[a]["vs_u8_four"], a == "a4u8"))

        best = fastest("screen")
        confirm_best = fastest("confirm")
        confirmed = phases["confirm"]["scores"]
        reason = "confirmed"
        if best == "a4u8":
            reason = "four won screening"
        elif any(
            min(
                stage["scores"][best]["vs_current_four"],
                stage["scores"][best]["vs_u8_four"],
            )
            <= stage["margin"]
            for stage in phases.values()
        ):
            reason = "advantage over four is within the margin"
        elif confirmed[best]["wins_both"] < math.ceil(0.75 * rounds):
            reason = "inconsistent confirmation rounds"
        elif (
            confirmed[confirm_best]["vs_u8_four"] / confirmed[best]["vs_u8_four"]
            > phases["confirm"]["margin"]
        ):
            reason = "confirmation favors a different count"
        scopes[scope] = dict(
            fastest_screen=best,
            fastest_confirm=confirm_best,
            reason=reason,
            selected=best if reason == "confirmed" else "avx512-4acc",
            selected_count=COUNTS[U8.index(best)] if reason == "confirmed" else 4,
            phases=phases,
        )
    finalists = [
        a
        for a in U8
        if a != "a4u8" and any(v["selected"] == a for v in scopes.values())
    ]
    return dict(scopes=scopes, finalists=finalists)


def micro_evidence(run, cfg):
    spec = cfg["micro"]
    checks = read(run / "micro-checks.json")
    if set(checks) != set(KERNELS):
        raise ValueError("Missing kernel checks")
    for arm, rec in checks.items():
        if (
            rec["arm"] != ("native-control" if cfg["control"] else arm)
            or (not cfg["control"] and rec["kernel"] != KERNELS[arm])
            or not rec["trace"]
            or rec["calls"] <= 0
            or rec["result"]["fixtures"] != 5376
        ):
            raise ValueError(f"Missing numeric validation for {arm}")
    rows, times = [], {}
    for cell in cells(spec):
        phase, r, dim, access = cell
        batch = read(cell_path(run, *cell))
        validate_cell(cfg, cell, batch)
        for rec in batch:
            v = rec["result"]
            ns = v["elapsed_ns"] / v["pairs"]
            label = rec["label"]
            times[(*cell, label)] = ns
            rows.append(
                dict(
                    phase=phase,
                    round=r,
                    variant=label,
                    kernel=rec["kernel"],
                    position=rec["position"],
                    **v,
                    ns_per_pair=ns,
                )
            )
    decision = select(times, spec["rounds"])
    if cfg["control"]:
        # A/A smoke uses the native kernel for every label; its timings have no ISA meaning.
        decision["finalists"] = []
        for scope in decision["scopes"].values():
            scope["selected"] = "avx512-4acc"
            scope["selected_count"] = 4
            scope["reason"] = "native A/A smoke"
    decision.update(checks=checks, native_control=cfg["control"], rule="paired-u8-v1")
    return decision, rows
