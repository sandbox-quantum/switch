//! Deterministic in-memory Storage, SignalBus, BlobStore, and Clock for DST & ITF replay.

use std::sync::atomic::{AtomicU64, Ordering};

use switch_proto::TimestampMs;
use switch_store::Clock;

/// Deterministic manually-advanced clock for simulation testing.
#[derive(Debug)]
pub struct SimClock {
    now_ms: AtomicU64,
}

impl SimClock {
    pub const fn new(start_ms: u64) -> Self {
        Self {
            now_ms: AtomicU64::new(start_ms),
        }
    }

    pub fn advance_ms(&self, delta_ms: u64) -> TimestampMs {
        let prev = self.now_ms.fetch_add(delta_ms, Ordering::SeqCst);
        TimestampMs(prev.saturating_add(delta_ms))
    }
}

impl Clock for SimClock {
    fn now(&self) -> TimestampMs {
        TimestampMs(self.now_ms.load(Ordering::SeqCst))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sim_clock_advances_deterministically() {
        let clock = SimClock::new(1_000);
        assert_eq!(clock.now(), TimestampMs(1_000));
        assert_eq!(clock.advance_ms(250), TimestampMs(1_250));
        assert_eq!(clock.now(), TimestampMs(1_250));
    }
}
