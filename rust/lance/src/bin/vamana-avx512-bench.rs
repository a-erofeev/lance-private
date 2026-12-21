// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: Copyright The Lance Authors

use arrow_array::cast::AsArray;
use arrow_array::types::Float32Type;
use async_trait::async_trait;
use lance_index::progress::IndexBuildProgress;
use std::fs::{self, File};
use std::io::{BufReader, Read};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Instant;

use arrow_array::{
    Array, FixedSizeListArray, Float32Array, RecordBatch, RecordBatchIterator, UInt32Array,
};
use arrow_schema::{ArrowError, DataType, Field, Schema};
use futures::{StreamExt, TryStreamExt, stream};
use lance::Dataset;
use lance::dataset::scanner::Scanner;
use lance::index::{DatasetIndexExt, DatasetIndexInternalExt, vector::VectorIndexParams};
use lance_arrow::FixedSizeListArrayExt;
use lance_index::vector::{
    ivf::IvfBuildParams, quantizer::QuantizationType, v3::subindex::SubIndexType,
    vamana::VamanaBuildParams,
};
use lance_index::{IndexType, metrics::NoOpMetricsCollector};
use lance_linalg::distance::{
    MetricType,
    l2::{l2_f32, vamana_bench},
};
use serde_json::{Value, json};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

fn read_vectors(
    reader: &mut BufReader<File>,
    n: usize,
    dim: usize,
) -> std::result::Result<Vec<f32>, ArrowError> {
    let mut bytes = vec![0; n * (dim + 1) * 4];
    reader.read_exact(&mut bytes)?;
    let mut values = Vec::with_capacity(n * dim);
    for row in bytes.chunks_exact((dim + 1) * 4) {
        if i32::from_le_bytes(row[..4].try_into().unwrap()) != dim as i32 {
            return Err(ArrowError::InvalidArgumentError(
                "wrong fvecs dimension in base file".into(),
            ));
        }
        values.extend(
            row[4..]
                .as_chunks::<4>()
                .0
                .iter()
                .map(|b| f32::from_le_bytes(*b)),
        );
    }
    if values.iter().any(|v| !v.is_finite()) {
        return Err(ArrowError::InvalidArgumentError(
            "nonfinite base vector".into(),
        ));
    }
    Ok(values)
}

async fn ingest(src: &str, path: &str, dim: usize, rows: usize) -> Result<Value> {
    let source = File::open(src)?;
    let stride = dim
        .checked_add(1)
        .and_then(|d| d.checked_mul(4))
        .ok_or("invalid TexMex dimension")?;
    let size = rows.checked_mul(stride).ok_or("invalid TexMex row count")?;
    if dim == 0
        || dim > i32::MAX as usize
        || rows == 0
        || rows > u32::MAX as usize
        || source.metadata()?.len() < size as u64
    {
        return Err("invalid TexMex base layout".into());
    }
    let schema = Arc::new(Schema::new(vec![
        Field::new("id", DataType::UInt32, false),
        Field::new(
            "vector",
            DataType::FixedSizeList(
                Arc::new(Field::new("item", DataType::Float32, true)),
                dim as i32,
            ),
            true,
        ),
    ]));
    let mut reader = BufReader::new(source);
    let output_schema = schema.clone();
    let batches = (0..rows).step_by(2048).map(
        move |start| -> std::result::Result<RecordBatch, ArrowError> {
            let n = 2048.min(rows - start);
            let values = read_vectors(&mut reader, n, dim)?;
            let vectors =
                FixedSizeListArray::try_new_from_values(Float32Array::from(values), dim as i32)?;
            RecordBatch::try_new(
                output_schema.clone(),
                vec![
                    Arc::new(UInt32Array::from_iter_values(
                        (start..start + n).map(|id| id as u32),
                    )),
                    Arc::new(vectors),
                ],
            )
        },
    );
    let ds = Dataset::write(RecordBatchIterator::new(batches, schema), path, None).await?;
    if ds.count_rows(None).await? != rows {
        return Err("incomplete ingestion".into());
    }
    Ok(json!({"rows":rows,"dimension":dim}))
}

#[derive(Debug, Default)]
struct GraphTrace {
    start: AtomicU64,
    calls: AtomicU64,
}

#[async_trait]
impl IndexBuildProgress for GraphTrace {
    async fn stage_start(&self, stage: &str, _: Option<u64>, _: &str) -> lance_core::Result<()> {
        if stage == "merge_partitions" {
            self.start.store(vamana_bench::calls(), Ordering::Relaxed);
        }
        Ok(())
    }
    async fn stage_progress(&self, _: &str, _: u64) -> lance_core::Result<()> {
        Ok(())
    }
    async fn stage_complete(&self, stage: &str) -> lance_core::Result<()> {
        if stage == "merge_partitions" {
            self.calls.store(
                vamana_bench::calls() - self.start.load(Ordering::Relaxed),
                Ordering::Relaxed,
            );
        }
        Ok(())
    }
}

async fn build(path: &str, dim: usize, rows: usize, parts: usize, trace: bool) -> Result<Value> {
    if parts == 0 || parts > rows || dim == 0 {
        return Err("invalid index shape".into());
    }
    let mut ds = Dataset::open(path).await?;
    if ds.version().version != 1 || ds.count_rows(None).await? != rows {
        return Err("build needs a fresh snapshot".into());
    }
    let mut ivf = IvfBuildParams::new(parts);
    ivf.sample_rate = 256.min(rows / parts);
    let graph = VamanaBuildParams::default()
        .with_max_degree(64)
        .with_search_list_size(100)
        .with_alpha(1.2);
    let params = VectorIndexParams::ivf_vamana(MetricType::L2, ivf, graph);
    let diagnostics = Arc::new(GraphTrace::default());
    let mut builder = ds
        .create_index_builder(&["vector"], IndexType::Vector, &params)
        .name("bench_vamana".to_owned())
        .replace(false);
    if trace {
        builder = builder.progress(diagnostics.clone());
    }
    let start = Instant::now();
    let meta = builder.await?;
    let elapsed = start.elapsed().as_nanos() as u64;
    let index = ds
        .open_vector_index("vector", &meta.uuid, &NoOpMetricsCollector)
        .await?;
    if !matches!(
        index.sub_index_type(),
        (SubIndexType::Vamana, QuantizationType::Flat)
    ) || index.metric_type() != MetricType::L2
        || index.ivf_model().dimension() != dim
        || index.ivf_model().num_partitions() != parts
        || (0..parts).map(|p| index.partition_size(p)).sum::<usize>() != rows
    {
        return Err("unexpected index type, dimensions or row coverage".into());
    }
    let controlled = vamana_bench::seed().is_some();
    let centers = if controlled {
        let values = index
            .ivf_model()
            .centroids_array()
            .ok_or("missing trained IVF centroids")?
            .values()
            .as_primitive::<Float32Type>();
        Some(
            blake3::hash(values.values().inner().as_slice())
                .to_hex()
                .to_string(),
        )
    } else {
        None
    };
    let nonempty = (0..parts).filter(|p| index.partition_size(*p) > 0).count();
    Ok(
        json!({"elapsed_ns":elapsed,"uuid":meta.uuid.to_string(),"rows":rows,"dimension":dim,
        "partitions":parts,"index_type":"IVF_VAMANA_FLAT","graph_calls":diagnostics.calls.load(Ordering::Relaxed),
        "nonempty":nonempty,"centers":centers,"audit":vamana_bench::take_audit(),"seed":vamana_bench::seed()}),
    )
}

fn queries(dir: &Path, file: &str, dim: usize) -> Result<Vec<Float32Array>> {
    if dim == 0 || dim > i32::MAX as usize {
        return Err("invalid vector dimension".into());
    }
    let bytes = fs::read(dir.join(file))?;
    if bytes.is_empty() || !bytes.len().is_multiple_of(4 * dim) {
        return Err("invalid query vector layout".into());
    }
    Ok(bytes
        .chunks_exact(dim * 4)
        .map(|row| {
            Float32Array::from_iter_values(
                row.as_chunks::<4>()
                    .0
                    .iter()
                    .map(|b| f32::from_le_bytes(*b)),
            )
        })
        .collect())
}

struct Search {
    k: usize,
    probes: usize,
    concurrency: usize,
}
type Sample = (usize, u64, Vec<u32>, Vec<u32>);
impl Search {
    fn scanner(&self, ds: &Dataset, q: &Float32Array) -> Result<Scanner> {
        let mut scan = ds.scan();
        scan.nearest("vector", q, self.k)?
            .project(&["id"])?
            .distance_metric(MetricType::L2)
            .use_index(true)
            .minimum_nprobes(self.probes)
            .maximum_nprobes(self.probes)
            .ef(self.k.max(64));
        Ok(scan)
    }
    async fn batch(&self, ds: &Dataset, qs: &[Float32Array]) -> Result<Vec<Sample>> {
        stream::iter(qs.iter().enumerate())
            .map(|(i, q)| async move {
                let start = Instant::now();
                let b = self.scanner(ds, q)?.try_into_batch().await?;
                let ids = b
                    .column_by_name("id")
                    .and_then(|a| a.as_any().downcast_ref::<UInt32Array>())
                    .ok_or("missing id")?;
                let dist = b
                    .column_by_name("_distance")
                    .and_then(|a| a.as_any().downcast_ref::<Float32Array>())
                    .ok_or("missing distance")?;
                if ids.len() > self.k || ids.null_count() != 0 || dist.null_count() != 0 {
                    return Err("invalid search output".into());
                }
                let ids = ids.values().to_vec();
                let bits = dist.values().iter().map(|x| x.to_bits()).collect();
                Ok((i, start.elapsed().as_nanos() as u64, ids, bits))
            })
            .buffer_unordered(self.concurrency)
            .try_collect()
            .await
    }
    async fn run(&self, path: &str, corpus: &Path, dim: usize, uuid: &str) -> Result<Value> {
        if self.concurrency == 0 || self.probes == 0 || !matches!(self.k, 10 | 100) {
            return Err("invalid query configuration".into());
        }
        let ds = Dataset::open(path).await?;
        let meta = ds
            .load_index_by_name("bench_vamana")
            .await?
            .ok_or("bench_vamana missing")?;
        if uuid != meta.uuid.to_string() {
            return Err("wrong search UUID".into());
        }
        let qs = queries(corpus, "queries.f32", dim)?;
        let plan = self.scanner(&ds, &qs[0])?.explain_plan(false).await?;
        if !plan.contains("ANNSubIndex") {
            return Err(format!("expected indexed ANN plan: {plan}").into());
        }
        self.batch(&ds, &queries(corpus, "warm.f32", dim)?).await?;
        let before = vamana_bench::calls();
        let start = Instant::now();
        let mut samples = self.batch(&ds, &qs).await?;
        let elapsed = start.elapsed().as_nanos() as u64;
        let traced = vamana_bench::calls() - before;
        samples.sort_unstable_by_key(|s| s.0);
        Ok(
            json!({"uuid":uuid,"k":self.k,"probes":self.probes,"ef":self.k.max(64),"effective_list":self.k.max(64).max(2*self.k),"concurrency":self.concurrency,"elapsed_ns":elapsed,"samples":samples,"measured_calls":traced,"plan":plan}),
        )
    }
}

fn numeric_check() -> Result<Value> {
    let pair = l2_f32;
    let x: Vec<f32> = (0..1080)
        .map(|i| ((i * 71 % 313) as f32 - 155.0) / 113.0)
        .collect();
    let y: Vec<f32> = (0..1080)
        .map(|i| ((i * 83 % 379) as f32 - 190.0) / 97.0)
        .collect();
    let mut cases = 0;
    for d in [
        0, 1, 7, 15, 16, 17, 31, 32, 63, 64, 65, 127, 128, 129, 191, 255, 511, 959, 960, 961, 1024,
    ] {
        for a in 0..16 {
            for b in 0..16 {
                let (u, v) = (&x[a..a + d], &y[b..b + d]);
                let exact: f64 = u
                    .iter()
                    .zip(v)
                    .map(|(&l, &r)| (f64::from(l) - f64::from(r)).powi(2))
                    .sum();
                let actual = pair(u, v);
                if !actual.is_finite()
                    || (f64::from(actual) - exact).abs() > 1e-5 * exact
                    || pair(u, u) != 0.0
                {
                    return Err(format!("L2 mismatch d={d} offsets={a},{b}").into());
                }
                cases += 1;
            }
        }
    }
    for d in [1, 64, 65, 128, 960] {
        for pos in [0, d - 1] {
            let zeros = vec![0.0; d];
            let mut exceptional = zeros.clone();
            exceptional[pos] = f32::INFINITY;
            if pair(&exceptional, &zeros) != f32::INFINITY {
                return Err("infinity mismatch".into());
            }
            exceptional[pos] = f32::NAN;
            if !pair(&exceptional, &zeros).is_nan() {
                return Err("NaN mismatch".into());
            }
        }
    }
    Ok(json!({"fixtures":cases}))
}

// Rank by nonnegative f64 distance bits, then by original row number at a tie.
fn exact_reference(src: &str, dir: &Path, dim: usize, rows: usize) -> Result<Value> {
    use rayon::prelude::*;
    use std::collections::BinaryHeap;
    if rows < 100 || rows > u32::MAX as usize || dim == 0 || dim > i32::MAX as usize {
        return Err("invalid exhaustive reference geometry".into());
    }
    let qs = queries(dir, "queries.f32", dim)?;
    let mut best = vec![BinaryHeap::<(u64, u32)>::with_capacity(101); qs.len()];
    let mut reader = BufReader::new(File::open(src)?);
    for start in (0..rows).step_by(2048) {
        let n = 2048.min(rows - start);
        let values = read_vectors(&mut reader, n, dim)?;
        best.par_iter_mut().zip(&qs).for_each(|(heap, q)| {
            for (off, v) in values.chunks_exact(dim).enumerate() {
                let mut sums = [0.0f64; 8];
                let (a, at) = v.as_chunks::<8>();
                let (b, bt) = q.values().as_chunks::<8>();
                for (a, b) in a.iter().zip(b) {
                    for i in 0..8 {
                        let d = f64::from(a[i]) - f64::from(b[i]);
                        sums[i] += d * d;
                    }
                }
                let tail: f64 = at
                    .iter()
                    .zip(bt)
                    .map(|(&l, &r)| (f64::from(l) - f64::from(r)).powi(2))
                    .sum();
                let key = (
                    (sums.iter().sum::<f64>() + tail).to_bits(),
                    (start + off) as u32,
                );
                if heap.len() < 100 {
                    heap.push(key);
                } else if key < *heap.peek().unwrap() {
                    *heap.peek_mut().unwrap() = key;
                }
            }
        });
    }
    let ids: Vec<Vec<u32>> = best
        .into_iter()
        .map(|heap| {
            heap.into_sorted_vec()
                .into_iter()
                .map(|(_, id)| id)
                .collect()
        })
        .collect();
    Ok(json!(ids))
}

async fn run(args: &[String]) -> Result<Value> {
    let parts: Vec<&str> = args.iter().map(String::as_str).collect();
    if let ["ingest", src, path, d, n] = parts.as_slice() {
        return ingest(src, path, d.parse()?, n.parse()?).await;
    }
    if let ["reference", src, dir, d, n] = parts.as_slice() {
        return exact_reference(src, Path::new(dir), d.parse()?, n.parse()?);
    }
    let [arm, mode, op @ ..] = parts.as_slice() else {
        return Err("expected ARM timed|trace OP ...".into());
    };
    let trace = match *mode {
        "timed" => false,
        "trace" => true,
        _ => return Err("invalid measure mode".into()),
    };
    let seed = match op {
        ["build-controlled", _, _, _, _, seed] => Some(seed.parse::<u64>()?),
        _ => None,
    };
    let kernel = vamana_bench::configure(arm, trace, seed)?;
    let result = match op {
        ["check"] => numeric_check()?,
        ["build", path, d, n, p] | ["build-controlled", path, d, n, p, _] => {
            build(path, d.parse()?, n.parse()?, p.parse()?, trace).await?
        }
        ["query", path, corpus, d, uuid, k, p, c] => {
            Search {
                k: k.parse()?,
                probes: p.parse()?,
                concurrency: c.parse()?,
            }
            .run(path, Path::new(corpus), d.parse()?, uuid)
            .await?
        }
        _ => return Err("invalid operation".into()),
    };
    Ok(
        json!({"arm":arm,"kernel":kernel,"trace":trace,"calls":vamana_bench::calls(),"result":result}),
    )
}
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(
            std::env::var("LANCE_CPU_THREADS")
                .unwrap_or_else(|_| "2".into())
                .parse()?,
        )
        .enable_all()
        .build()?;
    println!("{}", runtime.block_on(run(&args))?);
    Ok(())
}
