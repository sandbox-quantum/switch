//! Pure, sync, zero-I/O state-transition logic for Switch Base v2.
//!
//! This crate is the Verus verification boundary: every state-transition
//! function here is written in the Verus-verifiable Rust subset (no `tokio`,
//! no `sqlx`, no `serde`, no I/O). Ghost specifications (`spec fn`, `requires`,
//! `ensures`, `proof`) are checked by `just verus` and erased for standard
//! `cargo build` / `cargo test`.

#![no_std]

/// Next dense monotonic sequence number for a stream.
///
/// Verus specification (checked when built under `verus`, see `verus_smoke.rs`):
/// - `requires current < u64::MAX`
/// - `ensures result == current + 1 && result > current`
#[inline]
pub const fn next_seq(current: u64) -> Option<u64> {
    current.checked_add(1)
}

/// Strictly monotonic fencing token advancement.
#[inline]
pub const fn next_fencing_token(current: u64) -> Option<u64> {
    current.checked_add(1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn next_seq_advances_monotonically_and_guards_overflow() {
        assert_eq!(next_seq(0), Some(1));
        assert_eq!(next_seq(41), Some(42));
        assert_eq!(next_seq(u64::MAX), None);
    }

    #[test]
    fn next_fencing_token_advances_monotonically_and_guards_overflow() {
        assert_eq!(next_fencing_token(0), Some(1));
        assert_eq!(next_fencing_token(u64::MAX), None);
    }
}
