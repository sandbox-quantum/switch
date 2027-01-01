// Bounded concurrent protocol model for Switch Base v2 streams, dense seq,
// idempotency keys, optimistic membership_version fencing, deferred routing,
// first-class edit/delete tombstones, tenant isolation, and delivery safety.
module bus_delivery {
  type Event = {
    seq: int,
    tenant: int,
    idemp_key: str,
    seen_version: int,
    committed_version: int,
    tombstoned: bool,
    deleted_once: bool,
    edited_after_delete: bool,
    routed_mode: str,
    resolved: bool,
    decided_recipients: Set[int],
  }

  type WriterTx = {
    active: bool,
    tenant: int,
    stream: int,
    seen_version: int,
    idemp_key: str,
    recipients: Set[int],
    deferred: bool,
  }

  type Delivery = {
    tenant: int,
    stream: int,
    seq: int,
    status: str,
  }

  type PendingDecision = {
    tenant: int,
    stream: int,
    seq: int,
    candidates: Set[int],
  }

  type SourceKey = (int, int)

  type State = {
    membership_version: int -> int,
    members: int -> Set[int],
    events: int -> List[Event],
    idemp_map: int -> (str -> int),
    txs: int -> WriterTx,
    deliveries: int -> Set[Delivery],
    delivery_sources: int -> List[SourceKey],
    owed: int -> Set[SourceKey],
    pending_decisions: Set[PendingDecision],
    membership_ops: int,
  }

  const TENANTS: Set[int]
  const STREAMS: Set[int]
  const STREAM_TENANT: int -> int
  const PRINCIPALS: Set[int]
  const WRITERS: Set[int]
  const IDEMP_KEYS: Set[str]
  const MAX_EVENTS: int
  const MAX_MEMBERSHIP_OPS: int
  const ENABLE_DEFERRED: bool
  const ENABLE_MUTATIONS: bool
  const BUGS: Set[str]

  pure val IDLE_TX: WriterTx = {
    active: false,
    tenant: 0,
    stream: 0,
    seen_version: 0,
    idemp_key: "",
    recipients: Set(),
    deferred: false,
  }

  var s: State

  action init = s' = {
    membership_version: STREAMS.mapBy(st => 0),
    members: STREAMS.mapBy(st => PRINCIPALS),
    events: STREAMS.mapBy(st => List()),
    idemp_map: STREAMS.mapBy(st => Map()),
    txs: WRITERS.mapBy(w => IDLE_TX),
    deliveries: PRINCIPALS.mapBy(p => Set()),
    delivery_sources: PRINCIPALS.mapBy(p => List()),
    owed: PRINCIPALS.mapBy(p => Set()),
    pending_decisions: Set(),
    membership_ops: 0,
  }

  // Snapshot membership_version outside the storage transaction (no DB lock held).
  action begin_route(
    w: int,
    tenant: int,
    stream: int,
    idemp_key: str,
    recipients: Set[int],
    deferred: bool
  ): bool = {
    val tx = s.txs.get(w)
    val tenant_ok = (tenant == STREAM_TENANT.get(stream)) or BUGS.contains("cross-tenant-write")
    val deferred_ok = not(deferred) or ENABLE_DEFERRED
    all {
      not(tx.active),
      tenant_ok,
      deferred_ok,
      s.events.get(stream).length() < MAX_EVENTS,
      s' = {
        ...s,
        txs: s.txs.set(w, {
          active: true,
          tenant: tenant,
          stream: stream,
          seen_version: s.membership_version.get(stream),
          idemp_key: idemp_key,
          recipients: recipients,
          deferred: deferred,
        }),
      },
    }
  }

  // Attempt atomic Event + (Deliveries | PendingDecision) commit.
  action commit_writer(w: int): bool = {
    val tx = s.txs.get(w)
    val st = tx.stream
    val current_version = s.membership_version.get(st)
    val stream_events = s.events.get(st)
    val stream_idemp = s.idemp_map.get(st)
    val tenant_ok = (tx.tenant == STREAM_TENANT.get(st)) or BUGS.contains("cross-tenant-write")
    val version_ok = (tx.seen_version == current_version) or BUGS.contains("skip-membership-version")
    val is_dup_key = tx.idemp_key != "" and stream_idemp.keys().contains(tx.idemp_key)
    val idemp_ok = not(is_dup_key) or BUGS.contains("duplicate-idempotency")
    all {
      tx.active,
      if (not(tenant_ok) or not(version_ok) or not(idemp_ok)) {
        // Abort cleanly: MembershipStale / IdempotencyConflict / TenantMismatch.
        s' = {
          ...s,
          txs: s.txs.set(w, IDLE_TX),
        }
      } else if (stream_events.length() >= MAX_EVENTS) {
        s' = {
          ...s,
          txs: s.txs.set(w, IDLE_TX),
        }
      } else {
        val last_seq =
          if (stream_events.length() == 0) 0
          else stream_events.nth(stream_events.length() - 1).seq
        val new_seq = if (BUGS.contains("skip-seq")) last_seq + 2 else last_seq + 1
        val decided =
          if (tx.deferred) Set()
          else tx.recipients.filter(p => s.members.get(st).contains(p))
        val ev: Event = {
          seq: new_seq,
          tenant: tx.tenant,
          idemp_key: tx.idemp_key,
          seen_version: tx.seen_version,
          committed_version: current_version,
          tombstoned: false,
          deleted_once: false,
          edited_after_delete: false,
          routed_mode: if (tx.deferred) "deferred" else "deliver",
          resolved: not(tx.deferred),
          decided_recipients: decided,
        }
        val new_idemp =
          if (tx.idemp_key == "") stream_idemp
          else stream_idemp.put(tx.idemp_key, new_seq)
        val new_deliv: Delivery = {
          tenant: tx.tenant,
          stream: st,
          seq: new_seq,
          status: "pending",
        }
        val src: SourceKey = (st, new_seq)
        val new_pds =
          if (tx.deferred)
            s.pending_decisions.union(Set({
              tenant: tx.tenant,
              stream: st,
              seq: new_seq,
              candidates: tx.recipients.filter(p => s.members.get(st).contains(p)),
            }))
          else
            s.pending_decisions
        val dup_deliv = BUGS.contains("duplicate-delivery")
        s' = {
          ...s,
          events: s.events.set(st, stream_events.append(ev)),
          idemp_map: s.idemp_map.set(st, new_idemp),
          deliveries: PRINCIPALS.mapBy(p =>
            if (decided.contains(p)) s.deliveries.get(p).union(Set(new_deliv))
            else s.deliveries.get(p)
          ),
          delivery_sources: PRINCIPALS.mapBy(p =>
            if (decided.contains(p)) {
              val once = s.delivery_sources.get(p).append(src)
              if (dup_deliv) once.append(src) else once
            } else s.delivery_sources.get(p)
          ),
          owed: PRINCIPALS.mapBy(p =>
            if (decided.contains(p)) s.owed.get(p).union(Set(src))
            else s.owed.get(p)
          ),
          pending_decisions: new_pds,
          txs: s.txs.set(w, IDLE_TX),
        }
      },
    }
  }

  // Out-of-band DecisionPlugin resolution: re-validate against current membership
  // and candidate set, then atomically remove PendingDecision and insert deliveries.
  action resolve_deferred(stream: int, seq: int, chosen_raw: Set[int]): bool = {
    val stream_events = s.events.get(stream)
    val matching_pds = s.pending_decisions.filter(pd => pd.stream == stream and pd.seq == seq)
    val pd_tenant = STREAM_TENANT.get(stream)
    val chosen = chosen_raw.filter(p =>
      matching_pds.forall(pd => pd.candidates.contains(p)) and s.members.get(stream).contains(p)
    )
    val new_deliv: Delivery = {
      tenant: pd_tenant,
      stream: stream,
      seq: seq,
      status: "pending",
    }
    val src: SourceKey = (stream, seq)
    val updated_events = stream_events.foldl(List(), (acc, ev) =>
      if (ev.seq == seq)
        acc.append({ ...ev, resolved: true, decided_recipients: chosen })
      else
        acc.append(ev)
    )
    val next_pds =
      if (BUGS.contains("orphan-pending-decision")) s.pending_decisions
      else s.pending_decisions.exclude(matching_pds)
    all {
      ENABLE_DEFERRED,
      matching_pds.size() == 1,
      s' = {
        ...s,
        events: s.events.set(stream, updated_events),
        deliveries: PRINCIPALS.mapBy(p =>
          if (chosen.contains(p)) s.deliveries.get(p).union(Set(new_deliv))
          else s.deliveries.get(p)
        ),
        delivery_sources: PRINCIPALS.mapBy(p =>
          if (chosen.contains(p)) s.delivery_sources.get(p).append(src)
          else s.delivery_sources.get(p)
        ),
        owed: PRINCIPALS.mapBy(p =>
          if (chosen.contains(p)) s.owed.get(p).union(Set(src))
          else s.owed.get(p)
        ),
        pending_decisions: next_pds,
      },
    }
  }

  // First-class event.edited: allowed only on live events unless buggy resurrection is enabled.
  action edit_event(tenant: int, stream: int, idx: int): bool = {
    val stream_events = s.events.get(stream)
    val target_seq = stream_events.nth(idx).seq
    val resurrect = BUGS.contains("resurrect-deleted")
    val updated_events = stream_events.foldl(List(), (acc, ev) =>
      if (ev.seq == target_seq and ev.tombstoned and resurrect)
        acc.append({ ...ev, tombstoned: false, edited_after_delete: true })
      else
        acc.append(ev)
    )
    all {
      ENABLE_MUTATIONS,
      tenant == STREAM_TENANT.get(stream),
      idx >= 0 and idx < stream_events.length(),
      (not(stream_events.nth(idx).tombstoned)) or resurrect,
      s' = {
        ...s,
        events: s.events.set(stream, updated_events),
      },
    }
  }

  // First-class event.deleted: tombstones payload and is idempotent on already-deleted events.
  action delete_event(tenant: int, stream: int, idx: int): bool = {
    val stream_events = s.events.get(stream)
    val target_seq = stream_events.nth(idx).seq
    val updated_events = stream_events.foldl(List(), (acc, ev) =>
      if (ev.seq == target_seq)
        acc.append({ ...ev, tombstoned: true, deleted_once: true })
      else
        acc.append(ev)
    )
    all {
      ENABLE_MUTATIONS,
      tenant == STREAM_TENANT.get(stream),
      idx >= 0 and idx < stream_events.length(),
      s' = {
        ...s,
        events: s.events.set(stream, updated_events),
      },
    }
  }

  action join_stream(tenant: int, stream: int, p: int): bool = all {
    tenant == STREAM_TENANT.get(stream),
    s.membership_ops < MAX_MEMBERSHIP_OPS,
    not(s.members.get(stream).contains(p)),
    s' = {
      ...s,
      members: s.members.set(stream, s.members.get(stream).union(Set(p))),
      membership_version: s.membership_version.set(stream, s.membership_version.get(stream) + 1),
      membership_ops: s.membership_ops + 1,
    },
  }

  action leave_stream(tenant: int, stream: int, p: int): bool = {
    val updated_delivs =
      if (BUGS.contains("leave-keeps-pending"))
        s.deliveries.get(p)
      else
        s.deliveries.get(p).map(d =>
          if (d.stream == stream and d.status == "pending") { ...d, status: "dropped" }
          else d
        )
    all {
      tenant == STREAM_TENANT.get(stream),
      s.membership_ops < MAX_MEMBERSHIP_OPS,
      s.members.get(stream).contains(p),
      s' = {
        ...s,
        members: s.members.set(stream, s.members.get(stream).exclude(Set(p))),
        membership_version: s.membership_version.set(stream, s.membership_version.get(stream) + 1),
        deliveries: s.deliveries.set(p, updated_delivs),
        membership_ops: s.membership_ops + 1,
      },
    }
  }

  action ack_delivery(p: int, stream: int, seq: int): bool = {
    val updated_delivs = s.deliveries.get(p).map(x =>
      if (x.stream == stream and x.seq == seq and x.status == "pending")
        { ...x, status: "acked" }
      else x
    )
    all {
      s.deliveries.get(p).exists(d => d.stream == stream and d.seq == seq and d.status == "pending"),
      s' = {
        ...s,
        deliveries: s.deliveries.set(p, updated_delivs),
      },
    }
  }

  action drop_delivery(p: int, stream: int, seq: int): bool = {
    val updated_delivs =
      if (BUGS.contains("silent-drop"))
        s.deliveries.get(p).filter(x => not(x.stream == stream and x.seq == seq and x.status == "pending"))
      else
        s.deliveries.get(p).map(x =>
          if (x.stream == stream and x.seq == seq and x.status == "pending")
            { ...x, status: "dropped" }
          else x
        )
    all {
      s.deliveries.get(p).exists(d => d.stream == stream and d.seq == seq and d.status == "pending"),
      s' = {
        ...s,
        deliveries: s.deliveries.set(p, updated_delivs),
      },
    }
  }

  action stutter: bool = all {
    s' = s,
  }

  action step = {
    nondet w = WRITERS.oneOf()
    nondet tenant = TENANTS.oneOf()
    nondet stream = STREAMS.oneOf()
    nondet p = PRINCIPALS.oneOf()
    nondet idemp_key = IDEMP_KEYS.oneOf()
    nondet recipients = PRINCIPALS.powerset().oneOf()
    nondet deferred = Set(false, true).oneOf()
    nondet idx = 0.to(MAX_EVENTS - 1).oneOf()
    nondet seq = 1.to(MAX_EVENTS).oneOf()
    any {
      begin_route(w, tenant, stream, idemp_key, recipients, deferred),
      commit_writer(w),
      resolve_deferred(stream, seq, recipients),
      edit_event(tenant, stream, idx),
      delete_event(tenant, stream, idx),
      join_stream(tenant, stream, p),
      leave_stream(tenant, stream, p),
      ack_delivery(p, stream, seq),
      drop_delivery(p, stream, seq),
      stutter,
    }
  }

  // @property bus.seq-monotonic-dense
  val StreamSeqDense: bool = STREAMS.forall(st => {
    val evs = s.events.get(st)
    evs.indices().forall(i => evs.nth(i).seq == i + 1)
  })

  // @property bus.idempotency-dedup
  val IdempotencyDedup: bool = STREAMS.forall(st => {
    val evs = s.events.get(st)
    val imap = s.idemp_map.get(st)
    and {
      evs.indices().forall(i => evs.indices().forall(j => {
        val ei = evs.nth(i)
        val ej = evs.nth(j)
        (ei.idemp_key != "" and ei.idemp_key == ej.idemp_key) implies (i == j)
      })),
      evs.indices().forall(i => {
        val ei = evs.nth(i)
        ei.idemp_key != "" implies (
          imap.keys().contains(ei.idemp_key) and imap.get(ei.idemp_key) == ei.seq
        )
      }),
    }
  })

  // @property bus.optimistic-membership-fence
  val OptimisticMembershipFence: bool = STREAMS.forall(st => {
    val evs = s.events.get(st)
    evs.indices().forall(i => evs.nth(i).seen_version == evs.nth(i).committed_version)
  })

  // @property bus.delete-tombstone-final
  val DeleteTombstoneFinal: bool = STREAMS.forall(st => {
    val evs = s.events.get(st)
    evs.indices().forall(i => {
      val ev = evs.nth(i)
      ev.deleted_once implies (ev.tombstoned and not(ev.edited_after_delete))
    })
  })

  // @property bus.tenant-isolation
  val TenantIsolation: bool = and {
    STREAMS.forall(st => {
      val evs = s.events.get(st)
      evs.indices().forall(i => evs.nth(i).tenant == STREAM_TENANT.get(st))
    }),
    PRINCIPALS.forall(p =>
      s.deliveries.get(p).forall(d => d.tenant == STREAM_TENANT.get(d.stream))
    ),
    s.pending_decisions.forall(pd => pd.tenant == STREAM_TENANT.get(pd.stream)),
  }

  // @property delivery.atomic-with-commit
  val AtomicEventAndDelivery: bool = and {
    STREAMS.forall(st => {
      val evs = s.events.get(st)
      evs.indices().forall(i => {
        val ev = evs.nth(i)
        val has_pd = s.pending_decisions.exists(pd => pd.stream == st and pd.seq == ev.seq)
        and {
          (ev.routed_mode == "deliver") implies and {
            not(has_pd),
            ev.decided_recipients.forall(p => s.owed.get(p).contains((st, ev.seq))),
          },
          (ev.routed_mode == "deferred") implies (has_pd == not(ev.resolved)),
        }
      })
    }),
    s.pending_decisions.forall(pd => {
      val evs = s.events.get(pd.stream)
      evs.indices().exists(i => {
        val ev = evs.nth(i)
        ev.seq == pd.seq and ev.routed_mode == "deferred" and not(ev.resolved)
      })
    }),
  }

  // @property delivery.addressed-exactly-once
  val AddressedExactlyOnce: bool = and {
    STREAMS.forall(st => {
      val evs = s.events.get(st)
      evs.indices().forall(i => {
        val ev = evs.nth(i)
        ev.decided_recipients.forall(p => {
          val srcs = s.delivery_sources.get(p)
          srcs.indices().exists(j => srcs.nth(j) == (st, ev.seq))
        })
      })
    }),
    PRINCIPALS.forall(p => {
      val srcs = s.delivery_sources.get(p)
      srcs.indices().forall(i => srcs.indices().forall(j =>
        (srcs.nth(i) == srcs.nth(j)) implies (i == j)
      ))
    }),
  }

  // @property delivery.no-deliveries-after-leave
  val NoDeliveriesAfterLeave: bool = PRINCIPALS.forall(p =>
    s.deliveries.get(p).forall(d =>
      (d.status == "pending") implies s.members.get(d.stream).contains(p)
    )
  )

  // @property delivery.no-silent-loss
  val NoSilentLoss: bool = PRINCIPALS.forall(p =>
    s.owed.get(p).forall(src =>
      s.deliveries.get(p).exists(d =>
        d.stream == src._1
        and d.seq == src._2
        and (d.status == "pending" or d.status == "acked" or d.status == "dropped")
      )
    )
  )
}
