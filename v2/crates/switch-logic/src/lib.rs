//! Pure, sync, zero-I/O state-transition logic for Switch Base v2.
//!
//! This crate is the Verus verification boundary: every state-transition
//! function here is written in the Verus-verifiable Rust subset (no `tokio`,
//! no `sqlx`, no `serde`, no I/O). Ghost specifications (`spec fn`, `requires`,
//! `ensures`, `proof`) are checked directly by `just verus` (`cargo verus
//! verify`) and erased for standard `cargo build` / `cargo test`.

#![cfg_attr(not(any(test, verus_keep_ghost)), no_std)]

use vstd::prelude::*;

verus! {

pub open spec fn is_next_seq(current: u64, next: Option<u64>) -> bool {
    if current < u64::MAX {
        next == Some((current + 1) as u64)
    } else {
        next == None::<u64>
    }
}

/// Next dense monotonic sequence number for a stream.
#[inline]
pub const fn next_seq(current: u64) -> (res: Option<u64>)
    ensures
        is_next_seq(current, res),
        res.is_some() ==> res.unwrap() > current,
{
    current.checked_add(1)
}

/// Strictly monotonic fencing token advancement.
#[inline]
pub const fn next_fencing_token(current: u64) -> (res: Option<u64>)
    ensures
        is_next_seq(current, res),
        res.is_some() ==> res.unwrap() > current,
{
    current.checked_add(1)
}

} // verus!

#[cfg(test)]
mod tests {
    use super::*;

    // property: bus.seq-monotonic-dense [code]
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
