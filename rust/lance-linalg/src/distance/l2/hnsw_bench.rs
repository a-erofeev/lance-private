// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: Copyright The Lance Authors

//! Benchmark-only dispatch. Each worker configures exactly one arm before opening a dataset.
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};

use lance_core::utils::cpu::Kernel;

use super::{L2_F32, PairKernel, assert_batch_output_layout, assert_equal_lengths};

static CONFIG: OnceLock<Selected> = OnceLock::new();
static CALLS: AtomicU64 = AtomicU64::new(0);

pub(super) struct Selected {
    kernel: Kernel<PairKernel>,
    pub(super) pair: fn(&[f32], &[f32]) -> f32,
    pub(super) batch: fn(&[f32], &[f32], usize, &mut [f32]),
}

pub(super) fn configured() -> Option<&'static Selected> {
    CONFIG.get()
}

/// Whether this worker has explicitly selected a benchmark kernel.
pub fn enabled() -> bool {
    CONFIG.get().is_some()
}

/// Select a checked kernel. The native control is only for local A/A plumbing tests.
pub fn configure(arm: &str, trace: bool) -> Result<&'static str, &'static str> {
    if matches!(arm, "baseline" | "avx512-4acc")
        && (L2_F32.selected().name() != "l2_f32_avx512"
            || super::L2_F32_FOUR_ACCUMULATORS.selected().name() != "l2_f32_avx512")
    {
        return Err("this experiment requires stock AVX-512F dispatch in both build and search");
    }
    let candidate = match arm {
        "native-control" => L2_F32.selected(),
        #[cfg(target_arch = "x86_64")]
        "baseline" => &super::x86::L2_F32_AVX512,
        #[cfg(target_arch = "x86_64")]
        "avx512-4acc" => &super::x86::L2_F32_AVX512_4ACC,
        #[cfg(target_arch = "x86_64")]
        "a1u8" => &super::x86::L2_F32_AVX512_A1U8,
        #[cfg(target_arch = "x86_64")]
        "a2u8" => &super::x86::L2_F32_AVX512_A2U8,
        #[cfg(target_arch = "x86_64")]
        "a4u8" => &super::x86::L2_F32_AVX512_A4U8,
        #[cfg(target_arch = "x86_64")]
        "a8u8" => &super::x86::L2_F32_AVX512_A8U8,
        #[cfg(target_arch = "x86_64")]
        "avx2-baseline" => &super::x86::L2_F32_AVX_FMA,
        #[cfg(target_arch = "x86_64")]
        "avx2-a4u4" => &super::x86::L2_F32_AVX2_FMA_4ACC,
        _ => return Err("unknown benchmark kernel"),
    };
    let kernel = candidate.kernel().ok_or("unsupported kernel")?;
    let selected = if trace {
        Selected {
            kernel,
            pair: pair::<true>,
            batch: batch::<true>,
        }
    } else {
        Selected {
            kernel,
            pair: pair::<false>,
            batch: batch::<false>,
        }
    };
    CONFIG
        .set(selected)
        .map_err(|_| "worker configured twice")?;
    Ok(candidate.name())
}

/// Pair scores counted only in diagnostic processes, including batched scores.
pub fn calls() -> u64 {
    CALLS.load(Ordering::Relaxed)
}

fn pair<const TRACE: bool>(x: &[f32], y: &[f32]) -> f32 {
    assert_equal_lengths(x.len(), y.len());
    if TRACE {
        CALLS.fetch_add(1, Ordering::Relaxed);
    }
    CONFIG
        .get()
        .expect("configured pair kernel")
        .kernel
        .call(x, y)
}

fn batch<const TRACE: bool>(x: &[f32], rows: &[f32], dim: usize, out: &mut [f32]) {
    assert_batch_output_layout(x.len(), rows.len(), dim, out.len());
    if TRACE {
        CALLS.fetch_add(out.len() as u64, Ordering::Relaxed);
    }
    let kernel = CONFIG.get().expect("configured batch kernel").kernel;
    for (row, value) in rows.chunks_exact(dim).zip(out) {
        *value = kernel.call(x, row);
    }
}
