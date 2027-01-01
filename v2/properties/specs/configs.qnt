// Bounded TLC model-checking configurations and mutants for Switch Base v2.

module bus_core_check {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1, 2),
    IDEMP_KEYS = Set("k1"),
    MAX_EVENTS = 2,
    MAX_MEMBERSHIP_OPS = 1,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set()
  ).* from "./bus_delivery"
}

module bus_deferred_check {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1, 2),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 1,
    ENABLE_DEFERRED = true,
    ENABLE_MUTATIONS = false,
    BUGS = Set()
  ).* from "./bus_delivery"
}

module bus_mutation_check {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = true,
    BUGS = Set()
  ).* from "./bus_delivery"
}

module bus_tenancy_check {
  import bus_delivery(
    TENANTS = Set(1, 2),
    STREAMS = Set(1, 2),
    STREAM_TENANT = Map(1 -> 1, 2 -> 2),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set()
  ).* from "./bus_delivery"
}

// Mutants: each switches on exactly one bug and must violate its named invariant.

module mutant_skip_seq {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("skip-seq")
  ).* from "./bus_delivery"
}

module mutant_duplicate_idempotency {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set("k1"),
    MAX_EVENTS = 2,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("duplicate-idempotency")
  ).* from "./bus_delivery"
}

module mutant_skip_membership_version_check {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 1,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("skip-membership-version")
  ).* from "./bus_delivery"
}

module mutant_resurrect_deleted_event {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = true,
    BUGS = Set("resurrect-deleted")
  ).* from "./bus_delivery"
}

module mutant_cross_tenant_write {
  import bus_delivery(
    TENANTS = Set(1, 2),
    STREAMS = Set(1, 2),
    STREAM_TENANT = Map(1 -> 1, 2 -> 2),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("cross-tenant-write")
  ).* from "./bus_delivery"
}

module mutant_orphan_pending_decision {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = true,
    ENABLE_MUTATIONS = false,
    BUGS = Set("orphan-pending-decision")
  ).* from "./bus_delivery"
}

module mutant_duplicate_delivery {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("duplicate-delivery")
  ).* from "./bus_delivery"
}

module mutant_leave_keeps_pending_deliveries {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 1,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("leave-keeps-pending")
  ).* from "./bus_delivery"
}

module mutant_silent_drop {
  import bus_delivery(
    TENANTS = Set(1),
    STREAMS = Set(1),
    STREAM_TENANT = Map(1 -> 1),
    PRINCIPALS = Set(1),
    WRITERS = Set(1),
    IDEMP_KEYS = Set(""),
    MAX_EVENTS = 1,
    MAX_MEMBERSHIP_OPS = 0,
    ENABLE_DEFERRED = false,
    ENABLE_MUTATIONS = false,
    BUGS = Set("silent-drop")
  ).* from "./bus_delivery"
}
