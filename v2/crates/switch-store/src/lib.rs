//! Coarse-grained Storage, SignalBus, BlobStore, and Clock traits for Switch Base v2.

use switch_proto::TimestampMs;

/// Deterministic or wall-clock time source injected into `switch-kernel`.
pub trait Clock: Send + Sync {
    fn now(&self) -> TimestampMs;
}
