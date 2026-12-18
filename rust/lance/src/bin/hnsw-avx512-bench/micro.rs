// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: Copyright The Lance Authors

use std::hint::black_box;
use std::time::Instant;

use lance_linalg::distance::l2::F32L2Kernel;
use rand::rngs::SmallRng;
use rand::seq::SliceRandom;
use rand::{Rng, SeedableRng};
use serde_json::{Value, json};

use super::Result;

/// Time one fixed operation count; allocation, permutation, warm-up and output are outside the timer.
pub(super) fn measure(
    dim: usize,
    mode: &str,
    bytes: usize,
    passes: usize,
    seed: u64,
) -> Result<Value> {
    if !matches!(dim, 128 | 960 | 1024) || passes == 0 || !matches!(mode, "hot" | "random") {
        return Err("invalid pairwise L2 measurement geometry".into());
    }
    let rows = bytes.div_ceil(dim * 4);
    if !(1..=4 * 1024 * 1024).contains(&rows) || (mode == "hot" && rows != 4) {
        return Err("invalid L2 working set".into());
    }
    let mut rng = SmallRng::seed_from_u64(seed);
    // Matched arms use the same coordinates, cache-line offsets and random permutation.
    let q_offset = (seed % 16) as usize;
    let row_offset = (seed / 16 % 16) as usize;
    let mut query_storage = vec![0f32; dim + 32];
    let start = query_storage.as_ptr().align_offset(64) + q_offset;
    let query = &mut query_storage[start..start + dim];
    let mut storage = vec![0f32; rows * dim + 32];
    let start = storage.as_ptr().align_offset(64) + row_offset;
    let corpus = &mut storage[start..start + rows * dim];
    for value in query.iter_mut().chain(corpus.iter_mut()) {
        *value = rng.random::<f32>() - 0.5;
    }
    let mut order: Vec<_> = (0..rows).collect();
    order.shuffle(&mut rng);
    let fingerprint = [
        query[0].to_bits(),
        corpus[order[0] * dim].to_bits(),
        order[0] as u32,
    ];
    let pair = F32L2Kernel::FourAccumulators.pair();
    let run = |n| {
        let mut sum = 0.0_f64;
        for _ in 0..n {
            for &i in &order {
                let offset = i * dim;
                sum += f64::from(pair(
                    black_box(&*query),
                    black_box(&corpus[offset..offset + dim]),
                ));
            }
        }
        black_box(sum)
    };
    black_box(run((passes / 8).max(1)));
    let start = Instant::now();
    let checksum = run(passes);
    let elapsed_ns = start.elapsed().as_nanos() as u64;
    let status = std::fs::read_to_string("/proc/self/status")?;
    let affinity = status
        .lines()
        .find_map(|s| s.strip_prefix("Cpus_allowed_list:"))
        .ok_or("missing CPU affinity")?
        .trim();
    Ok(
        json!({"dim":dim, "access":mode, "rows":rows, "corpus_bytes":rows*dim*4,
        "passes":passes, "pairs":rows*passes, "seed":seed, "query_offset":q_offset,
        "row_offset":row_offset, "fingerprint":fingerprint, "checksum":checksum,
        "elapsed_ns":elapsed_ns, "cpu":affinity}),
    )
}
