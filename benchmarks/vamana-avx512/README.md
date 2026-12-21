# Four-accumulator L2 in IVF_VAMANA_FLAT

This branch starts at commit `95d9dfcaac0b003a2c047ea89db308d676b11dbc` of [the Vamana implementation in PR #10318](https://github.com/lance-format/lance/pull/10318). It measures float32 squared L2 during complete index builds and queries on the same host. All four kernels run in one executable. A worker selects its pairwise kernel before it opens the dataset.

| Worker | Pairwise L2 | Coordinates per main-loop iteration |
|---|---|---:|
| `baseline` | Stock AVX-512F, one 512-bit accumulator | 16 |
| `avx512-4acc` | Four independent 512-bit FMA accumulators | 64 |
| `avx2-baseline` | Stock 256-bit AVX/FMA on the AVX2 host | 8 |
| `avx2-a4u4` | Four independent 256-bit FMA accumulators | 32 |

The candidates fall back to their respective stock kernels below 64 and 32 coordinates. The selected pairwise kernel applies throughout the build or search, wherever Lance uses pairwise float32 L2. Batched distances and other CPU dispatch keep the Vamana branch defaults. All four arms use the same dispatch wrapper. The AVX2 comparison measures the pairwise implementation on the same server and build of Lance.

## Run on the AVX-512 server

From the checkout used for the HNSW experiment, the following commands reuse its default prepared datasets. They also work with a shallow, single-branch clone. If that run used a custom workspace, set `data` to its absolute `data` directory. The remote named `origin` below is the `a-erofeev/lance-private` repository.

```bash
data=$(realpath benchmarks/hnsw-avx512/work/data)
branch=experiment/ivf-vamana-flat-avx512
git fetch --depth=1 origin "refs/heads/$branch:refs/remotes/origin/$branch"
git worktree add -b "$branch" ../lance-vamana-avx512 "origin/$branch"
cd ../lance-vamana-avx512
bench=benchmarks/vamana-avx512
"$bench/build.sh"
sudo "$bench/run-isolated.sh" --data-dir "$data" --cores 14
```

The previous Xeon Gold 6151 run used 14 physical workers on one NUMA node. The launcher reserves their SMT siblings too. Run the full measurement on an idle host. A Linux x86-64 CPU with AVX-512F, AVX2 and FMA, writable cgroup v2 cpuset and memory controllers, util-linux and Python 3.10+ are required. Building uses the pinned Rust toolchain, a C/C++ toolchain, CMake, pkg-config, protoc and a Cargo registry mirror or populated cache. Build as your usual user. The build script defaults to two Cargo jobs. Only the isolation launcher needs sudo.

To use another disk, pass the workspace path as the argument to `build.sh` and as `--work-dir PATH` to the Python scripts and launcher. Allow space for Cargo, saved query results, one live index and its temporary spill files. Lance input fragments are hard-linked on the same filesystem and copied if hard links are unavailable. The prepared source is read-only throughout the benchmark.

If you only have the original TexMex files, run the following after building. Each input directory must contain the matching `*_base.fvecs`, `*_query.fvecs` and `*_groundtruth.ivecs` files.

```bash
SIFT1M_DIR=/data/sift1m GIST1M_DIR=/data/gist1m python3 "$bench/prepare.py"
sudo "$bench/run-isolated.sh" --cores 14
```

A short functional run on the server is available before the full measurement.

```bash
python3 "$bench/bench.py" smoke --data-dir "$data"
```

If you prepared new datasets in the default workspace, omit `--data-dir`. An AVX2-only development host can exercise the entire pipeline using `smoke --native-control`. This selects the same native kernel in every arm and labels the archive as a functional A/A control.

## Measurements

| Setting | Full run |
|---|---|
| Data | SIFT1M, 1,000,000 × 128 float32. GIST1M, 1,000,000 × 960 float32. |
| IVF | 1,024 and 2,048 partitions on each dataset. Sample rate 256. |
| Vamana | Full vectors, L2, maximum degree 64, build list size 100, pruning alpha 1.2. The PR uses graph seed 42. |
| Queries | Exactly 16 or 64 IVF probes. Independent top-10 and top-100 requests. Requested `ef` is 64 or 100. The PR's default shortlist is twice the requested k, so the walk list is 64 or 200. No explicit refinement or stop margin. |
| Workload | Each process runs 32 unmeasured warm-up queries followed by the same 512 held-out queries. Concurrency 1, 4 and the worker count when it exceeds 4. Filesystem caches stay warm across arms. |
| Quality reference | Published SIFT IDs and exhaustive float64 squared-L2 GIST IDs. Recall@k counts exact IDs in the reference top k. |

**Parallel performance.** For each dataset and partition count, three rounds build one fresh index per kernel and one independent stock AVX-512 repeat. The four search kernels query each primary index by its stored UUID. The repeat uses stock AVX-512 search. Build and search execution order varies across cases and rounds. Absolute build times cover `create_index`. QPS uses the wall time for all measured queries in a batch. p50 and p95 use individual query latency. Per-query outputs include returned IDs and float32 distance bits. With 14 workers, the timed stage contains 60 fresh builds and 2,448 search batches.

Compare search kernels on the **same UUID**. Compare build kernels using **the same stock search** on each independently built index. The parallel builds use normal training randomness. Their baseline repeat shows how much search results can change on an independent rebuild.

**Controlled GIST accuracy.** At 1,024 partitions, each of three training seeds (1729, 3253, 7907) gets two stock AVX-512 builds and two four-accumulator AVX-512 builds. These 12 builds use one worker, fixed sampling and k-means initialization, and stable row order within each partition. All four graphs use stock AVX-512 search at both cutoffs and probe counts, for 48 additional query batches. Their timings do not enter the performance tables.

A seed qualifies for the build-kernel comparison when all four builds have matching training inputs and each same-kernel repeat reproduces its own trained centroids, graph fingerprints, ordered result IDs and distance bits. Graph fingerprints include vertex row IDs, adjacency and graph entry metadata. Cross-kernel changes in trained centroids, graph topology or answers are measured outcomes. The archive reports failed controls and omits those seeds from the effect estimates. True hits gained and lost count individual reference neighbors, so equal recall can still hide changes to the result sets.

Before full builds, traced workers test aligned and unaligned pair inputs against float64 and verify calls in the Vamana graph-build stage and in the measured part of an indexed search. Timed workers disable counting. The launcher checks worker affinity and isolation, applies memory limits with 4 GiB of host headroom, and restores the CPU governors and cgroup settings on exit. HNSW and Vamana use the same isolation lock.

## Resume and return the evidence

The launcher prints a run name and its directory. To resume on the same machine and workspace, use the printed name:

```bash
sudo "$bench/run-isolated.sh" --resume vamana-full-YYYYMMDDTHHMMSSZ-XXXXXXXX
```

Resume verifies the driver, scripts, CPUs, input hashes and measurement settings. It recovers the original data path and core count. Each checkpoint contains one build and every query scheduled on that exact index. An interrupted checkpoint is rerun from its build. A completed checkpoint needs only its compressed records, so the runner removes the live index before starting the next one.

Copy **`work/runs/<run-name>/evidence.tar.gz`** back from the server. The exporter verifies completeness and caps this single archive at 1,000,000 bytes. It contains:

| File | Contents |
|---|---|
| `manifest.json` | Source revision, driver and data hashes, CPU and NUMA configuration, dispatch checks, reference type and matrix. |
| `build.tsv`, `search.tsv` | Per-round build time, queried UUID, execution order, QPS, p50/p95, recall and short results. |
| `quality.tsv` | Fixed-graph search comparisons and common-search build comparisons. Counts changed sets, ordering, score bits and true hits gained/lost. |
| `controlled-checks.tsv` | Per-seed acceptance checks, repeat failures and changed graph partitions. |
| `controlled-quality.tsv` | Common-search build effects, both recalls and paired changes for accepted seeds. Present when at least one seed passed. |
| `examples.tsv` | A small sample of changed query IDs, when available. |

For a completed run, `python3 "$bench/export.py" /path/to/run` regenerates the same archive locally. The full raw data stays in the run directory.
