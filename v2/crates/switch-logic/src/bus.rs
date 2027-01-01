//! Pure bus and delivery state-transition contracts for Switch Base v2.
//!
//! Phase 1 freezes all `spec fn` predicates and `pub fn` `requires`/`ensures`
//! contracts. Phase 2 removes `#[verifier::external_body]` and implements the
//! verified bodies without altering any contract signature.

use vstd::prelude::*;

verus! {

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PayloadState {
    Live,
    Tombstoned,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MutationKind {
    Edit,
    Delete,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MutationOutcome {
    Updated,
    Tombstoned,
    RejectedDeleted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeliveryStatusLogic {
    Pending,
    Acked,
    Dropped,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IdempotencyCheck {
    New,
    Existing { seq: u64 },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MembershipCheck {
    Fresh,
    Stale { current_version: u64 },
}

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

pub open spec fn idempotency_spec(existing_seq: Option<u64>, res: IdempotencyCheck) -> bool {
    match existing_seq {
        Some(seq) => res == IdempotencyCheck::Existing { seq },
        None => res == IdempotencyCheck::New,
    }
}

#[allow(unused_variables)]
#[verifier::external_body]
pub fn check_idempotency(existing_seq: Option<u64>) -> (res: IdempotencyCheck)
    ensures
        idempotency_spec(existing_seq, res),
{
    unimplemented!()
}

pub open spec fn membership_version_spec(expected: u64, current: u64, res: MembershipCheck) -> bool {
    if expected == current {
        res == MembershipCheck::Fresh
    } else {
        res == MembershipCheck::Stale { current_version: current }
    }
}

#[allow(unused_variables)]
#[verifier::external_body]
pub fn check_membership_version(expected: u64, current: u64) -> (res: MembershipCheck)
    ensures
        membership_version_spec(expected, current, res),
{
    unimplemented!()
}

pub open spec fn event_mutation_spec(
    state: PayloadState,
    kind: MutationKind,
    res: (PayloadState, MutationOutcome),
) -> bool {
    match (state, kind) {
        (PayloadState::Live, MutationKind::Edit) => {
            res == (PayloadState::Live, MutationOutcome::Updated)
        },
        (PayloadState::Live, MutationKind::Delete) => {
            res == (PayloadState::Tombstoned, MutationOutcome::Tombstoned)
        },
        (PayloadState::Tombstoned, MutationKind::Edit) => {
            res == (PayloadState::Tombstoned, MutationOutcome::RejectedDeleted)
        },
        (PayloadState::Tombstoned, MutationKind::Delete) => {
            res == (PayloadState::Tombstoned, MutationOutcome::Tombstoned)
        },
    }
}

#[allow(unused_variables)]
#[verifier::external_body]
pub fn apply_event_mutation(state: PayloadState, kind: MutationKind) -> (res: (
    PayloadState,
    MutationOutcome,
))
    ensures
        event_mutation_spec(state, kind, res),
        state == PayloadState::Tombstoned ==> res.0 == PayloadState::Tombstoned,
        kind == MutationKind::Delete ==> res.0 == PayloadState::Tombstoned,
{
    unimplemented!()
}

pub open spec fn tenant_matches(request_tenant: u128, resource_tenant: u128) -> bool {
    request_tenant == resource_tenant
}

#[allow(unused_variables)]
#[verifier::external_body]
pub fn check_tenant_match(request_tenant: u128, resource_tenant: u128) -> (res: bool)
    ensures
        res == tenant_matches(request_tenant, resource_tenant),
{
    unimplemented!()
}

pub open spec fn delivery_transition_spec(
    current: DeliveryStatusLogic,
    target: DeliveryStatusLogic,
    res: Option<DeliveryStatusLogic>,
) -> bool {
    match (current, target) {
        (DeliveryStatusLogic::Pending, DeliveryStatusLogic::Acked) => {
            res == Some(DeliveryStatusLogic::Acked)
        },
        (DeliveryStatusLogic::Pending, DeliveryStatusLogic::Dropped) => {
            res == Some(DeliveryStatusLogic::Dropped)
        },
        _ => res == None::<DeliveryStatusLogic>,
    }
}

#[allow(unused_variables)]
#[verifier::external_body]
pub fn transition_delivery_status(
    current: DeliveryStatusLogic,
    target: DeliveryStatusLogic,
) -> (res: Option<DeliveryStatusLogic>)
    ensures
        delivery_transition_spec(current, target, res),
        current != DeliveryStatusLogic::Pending ==> res.is_none(),
{
    unimplemented!()
}

} // verus!
