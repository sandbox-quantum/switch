//! Async orchestration shell for Switch Base v2.
//!
//! Calls pure state transitions in `switch-logic` and delegates persistence
//! and wake-ups to `switch-store` traits. Zero SQL, zero network I/O.

use switch_store::Clock;

#[derive(Debug)]
pub struct Kernel<C: Clock> {
    clock: C,
}

impl<C: Clock> Kernel<C> {
    pub const fn new(clock: C) -> Self {
        Self { clock }
    }

    pub fn clock(&self) -> &C {
        &self.clock
    }
}
