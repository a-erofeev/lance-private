// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: Copyright The Lance Authors

mod micro;

use std::fs::{self, File};
use std::io::{BufReader, Read};
use std::path::Path;
use std::sync::Arc;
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
    hnsw::builder::HnswBuildParams, ivf::IvfBuildParams, quantizer::QuantizationType,
    v3::subindex::SubIndexType,
};
use lance_index::{IndexType, metrics::NoOpMetricsCollector};
use lance_linalg::distance::{
    MetricType,
    l2::{F32L2Kernel, hnsw_bench},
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

async fn build(path: &str, dim: usize, rows: usize, parts: usize) -> Result<Value> {
    if parts == 0 || parts > rows || dim == 0 {
        return Err("invalid index shape".into());
    }
    let mut ds = Dataset::open(path).await?;
    if ds.version().version != 1 || ds.count_rows(None).await? != rows {
        return Err("build needs a fresh snapshot".into());
    }
    let mut ivf = IvfBuildParams::new(parts);
    ivf.sample_rate = 256.min(rows / parts);
    let params = VectorIndexParams::ivf_hnsw(
        MetricType::L2,
        ivf,
        HnswBuildParams {
            m: 16,
            ef_construction: 100,
            ..Default::default()
        },
    );
    let start = Instant::now();
    let meta = ds
        .create_index_builder(&["vector"], IndexType::Vector, &params)
        .name("bench_hnsw".into())
        .await?;
    let elapsed = start.elapsed().as_nanos() as u64;
    let index = ds
        .open_vector_index("vector", &meta.uuid, &NoOpMetricsCollector)
        .await?;
    if !matches!(
        index.sub_index_type(),
        (SubIndexType::Hnsw, QuantizationType::Flat)
    ) || index.metric_type() != MetricType::L2
        || index.ivf_model().dimension() != dim
        || index.ivf_model().num_partitions() != parts
        || (0..parts).map(|p| index.partition_size(p)).sum::<usize>() != rows
    {
        return Err("unexpected index type, dimensions or row coverage".into());
    }
    Ok(
        json!({"elapsed_ns":elapsed,"uuid":meta.uuid.to_string(),"rows":rows,"partitions":parts,"dimension":dim}),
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
            .load_index_by_name("bench_hnsw")
            .await?
            .ok_or("bench_hnsw missing")?;
        if uuid != meta.uuid.to_string() {
            return Err("wrong search UUID".into());
        }
        let qs = queries(corpus, "queries.f32", dim)?;
        let plan = self.scanner(&ds, &qs[0])?.explain_plan(false).await?;
        if !plan.contains("ANNSubIndex") {
            return Err(format!("expected indexed ANN plan: {plan}").into());
        }
        self.batch(&ds, &queries(corpus, "warm.f32", dim)?).await?;
        let before = hnsw_bench::calls();
        let start = Instant::now();
        let mut samples = self.batch(&ds, &qs).await?;
        let elapsed = start.elapsed().as_nanos() as u64;
        let traced = hnsw_bench::calls() - before;
        samples.sort_unstable_by_key(|s| s.0);
        Ok(
            json!({"uuid":uuid,"k":self.k,"probes":self.probes,"ef":self.k.max(64),"concurrency":self.concurrency,"elapsed_ns":elapsed,"samples":samples,"measured_calls":traced,"plan":plan}),
        )
    }
}

fn numeric_check() -> Result<Value> {
    let pair = F32L2Kernel::FourAccumulators.pair();
    let batch = F32L2Kernel::FourAccumulators.pair_batch();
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
                if d != 0 {
                    let rows = [v, u, v].concat();
                    let mut out = [0.0; 3];
                    batch(u, &rows, d, &mut out);
                    if out.map(f32::to_bits) != [actual.to_bits(), 0, actual.to_bits()] {
                        return Err("pair/batch reduction mismatch".into());
                    }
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
    let kernel = hnsw_bench::configure(arm, trace)?;
    let result = match op {
        ["check"] => numeric_check()?,
        ["micro", d, access, bytes, passes, seed] => micro::measure(
            d.parse()?,
            access,
            bytes.parse()?,
            passes.parse()?,
            seed.parse()?,
        )?,
        ["build", path, d, n, p] => build(path, d.parse()?, n.parse()?, p.parse()?).await?,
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
    Ok(json!({"arm":arm,"kernel":kernel,"trace":trace,"calls":hnsw_bench::calls(),"result":result}))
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
