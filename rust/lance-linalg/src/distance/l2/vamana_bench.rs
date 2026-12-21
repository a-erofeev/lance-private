// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: Copyright The Lance Authors

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};

use lance_core::utils::cpu::Kernel;

use super::{L2_F32, PairKernel};

struct Selected {
    kernel: Kernel<PairKernel>,
    score: fn(Kernel<PairKernel>, &[f32], &[f32]) -> f32,
    seed: Option<u64>,
}

static SELECTED: OnceLock<Selected> = OnceLock::new();
static CALLS: AtomicU64 = AtomicU64::new(0);
static AUDIT: Mutex<Vec<(String, String)>> = Mutex::new(Vec::new());

/// Configure one worker before opening a dataset. A seed enables only the quality controls.
pub fn configure(arm: &str, trace: bool, seed: Option<u64>) -> Result<&'static str, &'static str> {
    let candidate = match arm {
        "native-control" => L2_F32.selected(),
        #[cfg(target_arch = "x86_64")]
        "baseline" if L2_F32.selected().name() == "l2_f32_avx512" => &super::x86::L2_F32_AVX512,
        #[cfg(target_arch = "x86_64")]
        "avx512-4acc" => &super::x86::L2_F32_AVX512_4ACC,
        #[cfg(target_arch = "x86_64")]
        "avx2-baseline" => &super::x86::L2_F32_AVX_FMA,
        #[cfg(target_arch = "x86_64")]
        "avx2-a4u4" => &super::x86::L2_F32_AVX2_FMA_4ACC,
        _ => return Err("unsupported Vamana benchmark arm on this CPU"),
    };
    let kernel = candidate
        .kernel()
        .ok_or("CPU does not support requested L2 kernel")?;
    SELECTED
        .set(Selected {
            kernel,
            score: if trace { score::<true> } else { score::<false> },
            seed,
        })
        .map_err(|_| "worker was already configured")?;
    Ok(candidate.name())
}

#[inline]
fn score<const TRACE: bool>(kernel: Kernel<PairKernel>, x: &[f32], y: &[f32]) -> f32 {
    if TRACE {
        CALLS.fetch_add(1, Ordering::Relaxed);
    }
    kernel.call(x, y)
}

#[inline]
pub(super) fn pair(x: &[f32], y: &[f32]) -> Option<f32> {
    SELECTED.get().map(|s| (s.score)(s.kernel, x, y))
}

/// Number of pair evaluations in this diagnostic worker.
pub fn calls() -> u64 {
    CALLS.load(Ordering::Relaxed)
}

/// Seed of an explicitly controlled quality build.
pub fn seed() -> Option<u64> {
    SELECTED.get().and_then(|s| s.seed)
}

/// Record a training input or partition fingerprint outside measured runs.
pub fn record(key: String, hash: String) {
    AUDIT
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .push((key, hash));
}

/// Return the reproducibility evidence independently of partition completion order.
pub fn take_audit() -> Vec<(String, String)> {
    let mut entries = std::mem::take(
        &mut *AUDIT
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner),
    );
    entries.sort();
    entries
}
