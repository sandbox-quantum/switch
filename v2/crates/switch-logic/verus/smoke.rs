// Verus deductive verification smoke proof for `switch-logic`.
// Checked via `just verus` (requires `verus` binary on PATH).

use vstd::prelude::*;

verus! {

pub open spec fn is_next_seq(current: u64, next: Option<u64>) -> bool {
    if current < u64::MAX {
        next == Some((current + 1) as u64)
    } else {
        next == None::<u64>
    }
}

pub fn next_seq(current: u64) -> (res: Option<u64>)
    ensures
        is_next_seq(current, res),
        res.is_some() ==> res.unwrap() > current,
{
    current.checked_add(1)
}

pub fn next_fencing_token(current: u64) -> (res: Option<u64>)
    ensures
        is_next_seq(current, res),
        res.is_some() ==> res.unwrap() > current,
{
    current.checked_add(1)
}

} // verus!
