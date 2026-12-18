# IVF_HNSW_FLAT on an AVX-512 server

This experiment compares Lance's existing AVX-512F float32 squared-L2 kernel (`baseline`) with a kernel that accumulates four independent 512-bit FMA chains (`avx512-4acc`). Each iteration of the candidate covers 64 coordinates. Vectors shorter than 64 coordinates use the upstream AVX-512 kernel. The branch starts at Lance commit `445528f7a`, which includes the merged AVX2 HNSW build optimization. The server builds one executable and selects the arm once in each worker process.

## Same-host accumulator and AVX2 experiment

On the server, update the existing checkout and rebuild the driver using the **same workspace as the first run**. If the previous commands used the default workspace, run the following from the repository root.

```bash
git pull --ff-only
bench=benchmarks/hnsw-avx512
"$bench/build.sh"
sudo "$bench/run-isolated.sh" --tune
```

For a custom workspace, run `"$bench/build.sh" "$work"` followed by `sudo "$bench/run-isolated.sh" --tune --work-dir "$work"`. If the first run used an explicit `--cores N`, use the same count here. The launcher verifies and reuses the prepared SIFT1M/GIST1M corpora and references. If the corpora were removed, run `prepare.py` as described below first. The previous run’s evidence stays in its own directory. To resume, pass `--resume tune-full-YYYYMMDDTHHMMSSZ-XXXXXXXX` and the same workspace to the launcher. Each completed microbenchmark block and each completed index with all its queries are retained. The launcher prints the selection before it starts the full builds.

### Stage 1. Measure the pairwise kernels

One physical worker is pinned throughout this stage. All variants get identical synthetic float32 coordinates, row order and cache-line offsets within each block. A hot measurement reuses one query and four rows. A random measurement walks a seeded permutation of all rows in a corpus of at least 128 MiB and at least twice the largest data/unified cache visible to the worker. Allocation, generation, warm-up and output are outside the timer. Index measurements use the full isolated CPU set.

| Setting | Full run |
|---|---|
| Dimensions | 128, 960, 1024 |
| AVX-512 sweep | 1, 2, 4 and 8 independent accumulators at the same source unroll of eight 16-float blocks (`a1u8` through `a8u8`) |
| Controls | Stock AVX-512, the previous `avx512-4acc` kernel, an independent repeat of `a4u8`, forced stock AVX/FMA and forced AVX2/FMA `a4u4` |
| Repetitions | Nine paired rounds for screening, nine fresh rounds for confirmation. Each of the nine arms takes each execution position once per phase and setting. Over both phases each ordered pair of distinct arms occurs twice as immediate neighbors. Total 972 timed measurements |

Each kernel first passes the numerical and pair/batch checks. Screening ranks the four counts by the median of per-round speedups against `a4u8`. Within a round the score is the geometric mean across the two access patterns. The overall score gives equal weight to all six dimension/access combinations. A separate score is also computed for each dimension to retain a gain specific to short or long vectors.

A different count advances if its median beats **both** `a4u8` and the previous `avx512-4acc` in both phases. Each phase uses the larger of a 2% margin and the median multiplicative A/A deviation for repeated `a4u8`. The candidate must beat both controls in at least seven of the nine confirmation rounds and finish within that phase’s margin of the fastest confirmation count. An inconclusive comparison retains the previous four-accumulator kernel. `selection.json` lists the observed winners, margins, scores and reason for every decision.

### Stage 2. Build and query real indexes

Both corpora use 1,024/2,048 partitions and three rounds, with the same HNSW parameters, held-out queries, probe counts, parallelism and recall@10/100 protocol as the first experiment.

- **Always** build with the forced 256-bit stock pair kernel (`avx2-baseline`), forced `avx2-a4u4` and an independent `avx2-repeat`. Search both primary index UUIDs with stock AVX-512 and with both 256-bit kernels. This tests each build with a common search kernel and compares search kernels on an identical graph. The selected ISA applies to the operation-scoped pairwise float32 L2 calls. Centroid routing and other Lance code keep native server dispatch.
- **If a different count advances** overall or at any dimension, build each distinct finalist on both real corpora. Include fresh stock AVX-512, previous `avx512-4acc` and a stock AVX-512 repeat in the same rounds. Search every index with stock AVX-512 to compare the builds. On the exact same stock-built graph, time stock, previous four and every finalist to compare search latency, throughput and returned neighbors. Also search each candidate-built graph with its own kernel. A finalist from the 1024-dimensional microbenchmark is validated end to end on the available 128- and 960-dimensional corpora.
- **If four is retained everywhere**, the timed index stage runs just the three AVX2 builds per case and round. The stock and four-accumulator implementations of both ISAs still run side by side in Stage 1. The earlier full AVX-512 index run remains available as a separate same-host reference.

With more than four workers the no-finalist run produces 36 timed builds and 1,008 search batches. One new finalist gives 84 builds and 2,160 batches. The final **`evidence.tar.gz`** retains the 1,000,000-byte limit. It includes `micro.tsv` (all timings, seeds, working-set sizes and actual kernel names), `selection.json`, a disassembly of named kernel symbols when `nm`/`objdump` and space permit, and the build/search/quality tables. Send this single archive back. `export.py` can rebuild it from the saved run. An optional short functional test is `python3 "$bench/bench.py" smoke --tune` with the same `--work-dir` if needed.

## Build and prepare on the server

Use a Linux x86-64 host with AVX-512F, the Rust toolchain pinned in `rust-toolchain.toml`, a C/C++ toolchain, CMake, pkg-config, protoc, Python 3.8+ and util-linux. The Python scripts use the standard library. The first Cargo build needs access to a crates.io mirror or a populated Cargo cache. An installed toolchain and a complete cache support `CARGO_NET_OFFLINE=true`. Preparation and measurement use local files. Choose a local filesystem with room for Cargo outputs, the two datasets, index-build spill files and one working index.

```bash
git clone --depth 1 --single-branch --branch experiment/ivf-hnsw-flat-avx512 \
    https://github.com/a-erofeev/lance-private.git lance-avx512
cd lance-avx512
bench=benchmarks/hnsw-avx512
work=/data/lance-avx512-work
"$bench/build.sh" "$work"

export SIFT1M_DIR=/data/originals/sift1m
export GIST1M_DIR=/data/originals/gist1m
python3 "$bench/prepare.py" --work-dir "$work"
python3 "$bench/bench.py" smoke --work-dir "$work"
```

Each source directory contains its original unpacked `{sift,gist}_base.fvecs`, `_query.fvecs` and `_groundtruth.ivecs` files. `--sift PATH --gist PATH` also accepts explicit paths. Preparation validates record dimensions and source sizes, preserves the original zero-based vector IDs and records SHA-256 hashes. It streams the base into Lance. SIFT uses the published top-100 for the complete base. GIST recomputes top-100 by exhaustive float64 squared L2, with the original ID as tie-breaker. This accounts for differences previously observed in the published GIST reference. The small smoke datasets use an exhaustive reference against their own first 1,024 rows. `prepare.py --smoke-only` prepares just these two subsets. `--threads N` controls ingestion and reference computation. Preparation reuses completed, verified corpora.

`build.sh` uses the repository's `release-with-debug` profile with line tables and two Cargo jobs by default. Compile and prepare as the user who will receive the results. On an AVX2-only development machine, `bench.py smoke --native-control --work-dir "$work"` exercises the entire data, index, search and export pipeline with two copies of the native kernel. Its manifest identifies it as an A/A smoke check.

## Run and resume

```bash
sudo "$bench/run-isolated.sh" --work-dir "$work"
# To request an exact number on a machine with enough cores on one NUMA node:
# sudo "$bench/run-isolated.sh" --work-dir "$work" --cores 16
# After an interruption use the directory name printed when the run started.
sudo "$bench/run-isolated.sh" --work-dir "$work" --resume full-YYYYMMDDTHHMMSSZ-XXXXXXXX
```

On a 32-physical-core server the default is up to **16 physical cores on one NUMA node**. The launcher reserves all their SMT siblings and pins the worker processes to one logical CPU per physical core. It leaves two physical cores available to the host when possible. A server reporting 32 logical CPUs may have fewer than 32 physical cores. The launcher prints the actual count and NUMA node. For example, two 16-core NUMA nodes allow a 16-core run on one node. Four 8-core nodes give eight workers in the default single-node experiment. Run `python3 "$bench/host.py"` for a read-only preview of worker CPUs, reserved CPUs, NUMA node and worker count. Use `--cores N` to request an exact count. On resume the original count is reused. Full measurements require a writable cgroup v2 hierarchy with cpuset partition and memory controllers. The launcher checks the effective partition and worker affinity, limits memory to the smaller of available memory minus 4 GiB and a worker-scaled cap (22 GiB minimum cap, 3 GiB per worker, 48 GiB cap at 16 workers), and restores governors and cgroup settings on exit. When run via sudo it executes the benchmark as the invoking user. Put the workspace on a filesystem that supports hard links. Input data files can then be shared across fresh index snapshots.

Each completed build and all searches on its UUID are committed together. An interruption restarts the unfinished build and keeps completed builds. Resume checks the executable, scripts, prepared inputs, CPU and affinity. Full measurements start with separate instrumented smoke builds and queries for both kernels on both corpora. The probes must observe calls to the selected pair kernel during actual graph search and index creation. The timed workers use the same selected functions with counting compiled out of the scoring loop.

## Measurement matrix

| Parameter | Full run |
|---|---|
| Data | SIFT1M, 1M × 128 float32. GIST1M, 1M × 960 float32 |
| Index | IVF_HNSW_FLAT, squared L2, 1,024 and 2,048 partitions, M=16, ef_construction=100 |
| Build | Three paired rounds per dataset/partition count. Each round builds baseline, candidate and an independent baseline repeat in rotating order |
| Search | Both kernels query both primary indexes. Baseline also queries the repeat. Fixed 16/64 probes, k=10/100, ef=max(64,k), concurrency 1/4 plus the physical worker count when it exceeds four (1/4/16 on a 16-worker run) |
| Queries | 32 distinct warm-up queries and the same 512 held-out queries per corpus, selected from the original query file |
| Total | 36 timed index builds and 720 timed search batches at 16 workers (480 at four or fewer), plus diagnostic work |

The build arm uses the operation-scoped float32 pair reductions for IVF training, row assignment and HNSW graph construction. During search it changes the full-vector pair reduction inside the HNSW graph, including batches of selected graph rows. Centroid routing retains Lance's usual throughput-oriented batch implementation. Other metrics and index formats follow their existing paths. Both arms use the same dispatch wrapper. The normal Lance build excludes the experiment.

Build time covers `create_index_builder(...).await`. Each timed search uses a fresh process and verifies the index UUID and ANN query plan. Query timing includes planning, search and result materialization. Opening the dataset, plan verification, warm-up and writing results are outside the timer. Filesystem caches stay warm across workers. The primary indexes are built independently with Lance's regular parallel build. Use the same-UUID comparison to isolate search rounding. Compare differences across builds with the independent baseline rebuild to estimate background graph variability.

## Take the evidence package out of the network

The last line of a successful run prints the path and size of **evidence.tar.gz**. This single file is sufficient for the two reports. The exporter validates every expected build and search on the raw results, including UUID, selected kernel, rank count and returned IDs. It retains all repetitions and enforces a decimal **1,000,000-byte** ceiling. The package contains:

| File | Contents |
|---|---|
| `manifest.json` | Run and source identity, host CPU/ISA and isolation settings, binary and input hashes, matrix, diagnostic call counts and completion counts |
| `build.tsv` | Elapsed build time per round, arm, UUID and execution position |
| `search.tsv` | QPS, p50, p95, recall numerators and denominators, query count, short result count and UUID for every arm and repetition |
| `quality.tsv` | Per-query paired comparisons aggregated by operating point. Changed sets, changed order, changes in shared distance bits and true neighbors gained/lost, including baseline rebuild controls |
| `examples.tsv` | A bounded sample of changed query IDs. Omitted when empty or when necessary to meet the byte ceiling |

The server retains raw IDs, distance bits, per-query latencies and plans. To recreate an archive or target one case after reviewing the first report:

```bash
run="$work/runs/full-YYYYMMDDTHHMMSSZ-XXXXXXXX"
python3 "$bench/export.py" "$run"
python3 "$bench/export.py" "$run" --case gist1m-p1024 --round 0 --max-examples 32 --max-bytes 250000
tar -tzf "$run/evidence.tar.gz"
```

A focused archive has its own filename. If the required tables alone exceed the chosen limit, the exporter reports their size and exits. A smaller case or round can be exported from the same raw results. The source branch contains the experiment only. All generated data, indexes, logs and benchmark results are written under the chosen workspace.
