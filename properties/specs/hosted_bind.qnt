// How a warm-pool box becomes a person's (`visibility/box_provision.py`,
// `box_operator.py`'s `bind`), and how a bind that fails is cleaned up (the
// reaper, the removal path), with no clock.
//
// One pool box, its namespace made and waiting. A person's claim takes it
// under the claims lock (T1): the pool row goes to `claimed`, a machine row
// with the pool box's id is made for the person, and Core asks for a `bind`.
// An operator claims the bind for a lease and carries it out:
//
// - B1: the namespace is there, annotated with the machine;
// - Core records `owner_writing`, only while this claim is current;
// - B2: `box-owners[namespace] = person`, add-only;
// - B3: the box's `agent-egress`;
// - Core is asked again whether this claim is current;
// - B4: the box-map entry; then `done`.
//
// The lease can lapse while its holder still works, and another operator
// then claims the bind (a new token, so the first one's calls to Core are
// refused, while its writes to the cluster still land). Core fails a bind
// still open past its timeout (`expire_binds`): before `owner_writing` the
// pool box retires as reapable and the machine is deleted at once, from it
// on the machine is wanted deleted and the box goes down the removal path.
// The reaper reads the cluster's lists, then deletes, in two steps; the
// removal path is Core naming the box, the operator listing it in
// `box-removals`, the remover deleting it, and Core counting it deleted.
// The scaler asks Core for the box's enrolment code (`prepare`) and starts it.
// A person with no pool box to take gets a box made from scratch, which is
// ready at once here.
//
// Time is gone: a timeout and a lease lapse are events that may happen at
// any point, and fairness promises them, as `ownership_eventual.qnt` does.
// A claim's token is the operator that holds it: an operator holds one claim
// at a time, and loses it when it crashes.
//
// Left out on purpose: several pool boxes (the claims lock serialises
// claims, and a claim takes one box), the operator's create-or-match steps
// for a box made from scratch, the image, the size and the limits, the
// admission policies (whatever the cluster would refuse, this checks what
// the services decide), and how long anything takes.
module hosted_bind {
  const PEOPLE: Set[int]
  const OPERATORS: Set[int]
  const MAX_FAULTS: int
  const BUGS: Set[str]

  // The pool box's machine id; a box made from scratch has its person's.
  pure val POOLED = 0

  // A machine row: whose, whether it is the pool box's, what Core wants of it
  // (`running` or `deleted`), what it is (`provisioning`, `ready`,
  // `deleted`), and whether Core gave its box an enrolment code.
  type Machine = {
    owner: int,
    pooled: bool,
    desired: str,
    state: str,
    code: bool,
  }

  // The pool box's `bind` request: asked for, who it is for, the operator
  // whose claim is current (0: none yet), whether that claim's lease holds,
  // whether `owner_writing` was recorded, and its result (`""`, `done`,
  // `failed`).
  type Bind = {
    asked: bool,
    person: int,
    holder: int,
    leased: bool,
    owner_writing: bool,
    result: str,
  }

  // An operator: where it is in the bind it holds (`idle`, `claimed`, `b1`,
  // `ow`, `egress_first`, `b2`, `b3`, `checked`, `b4`, `fail`).
  type Op = { pc: str }

  type State = {
    // The pool row: `waiting`, `claimed`, `retiring`, `gone`; whether its
    // retire reason lets the reaper take it.
    pool: str,
    reapable: bool,
    machines: int -> Machine,
    bind: Bind,
    ops: int -> Op,
    // The cluster: the namespace, its `box-owners` entry (0: none), its
    // `agent-egress`, the machines `box-map` maps to it, and whether it is in
    // `box-removals`.
    ns: bool,
    owner: int,
    egress: bool,
    mapped: Set[int],
    removal: bool,
    // Core named the box for removal (`box_deleted`'s entry).
    removal_named: bool,
    // The reaper: `idle`, or `read` with what its read of the lists said.
    reaper: str,
    reaper_safe: bool,
    // Ghosts the invariants read, never the system: claims that took the
    // pool box, and whether the reaper deleted a namespace with an owner.
    pool_claims: int,
    reaped_owned: bool,
    faults: int,
  }

  var s: State

  action init = {
    s' = {
      pool: "waiting",
      reapable: false,
      machines: Map(),
      bind: {
        asked: false, person: 0, holder: 0, leased: false,
        owner_writing: false, result: "",
      },
      ops: OPERATORS.mapBy(_ => { pc: "idle" }),
      ns: true,
      owner: 0,
      egress: false,
      mapped: Set(),
      removal: false,
      removal_named: false,
      reaper: "idle",
      reaper_safe: false,
      pool_claims: 0,
      reaped_owned: false,
      faults: 0,
    }
  }

  def has_machine(st: State, m: int): bool = st.machines.keys().contains(m)

  def live_of(st: State, p: int): Set[int] =
    st.machines.keys().filter(m => and {
      st.machines.get(m).owner == p,
      st.machines.get(m).desired != "deleted",
    })

  // ── Core ──────────────────────────────────────────────────────────────

  // `CloudMachineStore.claim` under `lock_claims`: a person with no live box
  // takes the waiting pool box (`claim_pool_box`), or gets one made from
  // scratch. The mutant `claim-without-lock` skips the live-box check, as
  // two claims crossing without the lock would; `pool-claim-ignores-state`
  // takes the pool box in any state but gone, as `mark_claimed` without its
  // `state == "waiting"` would.
  action claim(p: int): bool = {
    val takeable = s.pool == "waiting"
      or (BUGS.contains("pool-claim-ignores-state") and s.pool != "gone")
    all {
      live_of(s, p).size() == 0 or BUGS.contains("claim-without-lock"),
      if (takeable) s' = {
        ...s,
        pool: "claimed",
        machines: s.machines.put(POOLED, {
          owner: p, pooled: true, desired: "running", state: "provisioning",
          code: false,
        }),
        bind: {
          asked: true, person: p, holder: 0, leased: false,
          owner_writing: false, result: "",
        },
        pool_claims: s.pool_claims + 1,
      }
      else all {
        not(has_machine(s, p)),
        s' = {
          ...s,
          machines: s.machines.put(p, {
            owner: p, pooled: false, desired: "running", state: "ready",
            code: true,
          }),
        },
      },
    }
  }

  // `fail_bind`: before `owner_writing` the pool box retires as reapable and
  // the machine is deleted at once; from it on the machine is wanted deleted
  // and the pool row stays. The mutant `fail-bind-ignores-owner` retires the
  // box as reapable whatever the bind reached; `fail-bind-keeps-pool` never
  // retires it.
  def failed(st: State): State = {
    val reached = st.bind.owner_writing
    val retire = st.pool == "claimed"
      and (not(reached) or BUGS.contains("fail-bind-ignores-owner"))
      and not(BUGS.contains("fail-bind-keeps-pool"))
    val m = st.machines.get(POOLED)
    {
      ...st,
      bind: { ...st.bind, result: "failed", leased: false },
      pool: if (retire) "retiring" else st.pool,
      reapable: if (retire) true else st.reapable,
      machines: st.machines.put(POOLED, {
        ...m,
        desired: "deleted",
        state: if (reached) m.state else "deleted",
      }),
    }
  }

  // `expire_binds`: a bind still open past its timeout fails, taken or not.
  action expire_bind: bool = all {
    s.bind.asked,
    s.bind.result == "",
    s' = failed(s),
  }

  // `retire_stale_pool_boxes`, under the claims lock: a waiting box past its
  // day, made at an older template, or beyond the pool's size.
  action retire_stale: bool = all {
    s.pool == "waiting",
    s' = { ...s, pool: "retiring", reapable: true },
  }

  // `owner_written`, which `prepare` asks before it gives a pool box's
  // machine a code: its bind recorded `owner_writing`, or is done. The
  // mutant `prepare-skips-owner-written` gives one regardless.
  def owner_written(st: State): bool =
    st.bind.owner_writing or st.bind.result == "done"
      or BUGS.contains("prepare-skips-owner-written")

  // The scaler asks for the pool box's machine's code (it asks for pool
  // boxes as for mapped ones), and Core answers.
  action prepare: bool = {
    val m = s.machines.get(POOLED)
    all {
      has_machine(s, POOLED),
      m.desired == "running",
      m.state != "deleted",
      not(m.code),
      owner_written(s),
      s' = { ...s, machines: s.machines.put(POOLED, { ...m, code: true }) },
    }
  }

  // The scaler starts a mapped box with its code, and its controller enrols.
  action start: bool = {
    val m = s.machines.get(POOLED)
    all {
      has_machine(s, POOLED),
      m.desired == "running",
      m.state == "provisioning",
      m.code,
      s.mapped.contains(POOLED),
      s' = { ...s, machines: s.machines.put(POOLED, { ...m, state: "ready" }) },
    }
  }

  // `box_deleted`'s removal entry, once the box of a machine wanted deleted
  // is at 0: only a box whose bind reached its owner (one that never did was
  // deleted at once, its pool box left to the reaper). The mutant
  // `deleted-box-never-named` never names it.
  action name_removal: bool = {
    val m = s.machines.get(POOLED)
    all {
      not(BUGS.contains("deleted-box-never-named")),
      has_machine(s, POOLED),
      m.desired == "deleted",
      m.state != "deleted",
      s.bind.owner_writing,
      not(s.removal_named),
      s' = { ...s, removal_named: true },
    }
  }

  // The operator confirms the removal once the namespace is gone: Core
  // counts the box deleted.
  action box_deleted: bool = {
    val m = s.machines.get(POOLED)
    all {
      s.removal_named,
      not(s.ns),
      has_machine(s, POOLED),
      m.state != "deleted",
      s' = { ...s, machines: s.machines.put(POOLED, { ...m, state: "deleted" }) },
    }
  }

  // ── The operator's bind ───────────────────────────────────────────────

  def current(st: State, o: int): bool =
    st.bind.holder == o and st.bind.result == ""

  def at(o: int, pc: str): State = { ...s, ops: s.ops.set(o, { pc: pc }) }

  // `claim_provision`: an open bind whose lease is free, claimed for the
  // lease under a new token.
  action op_claim(o: int): bool = all {
    s.ops.get(o).pc == "idle",
    s.bind.asked,
    s.bind.result == "",
    not(s.bind.leased),
    s' = {
      ...at(o, "claimed"),
      bind: { ...s.bind, holder: o, leased: true },
    },
  }

  // B1: the namespace is there with the machine's annotation.
  action op_b1(o: int): bool = all {
    s.ops.get(o).pc == "claimed",
    s' = at(o, if (s.ns) "b1" else "fail"),
  }

  // Core records `owner_writing` only for the current claim of an open bind;
  // a 409 is `bind_closed`. The mutant `owner-without-asking` goes on to B2
  // without asking.
  action op_owner_writing(o: int): bool = all {
    s.ops.get(o).pc == "b1",
    if (BUGS.contains("owner-without-asking")) s' = at(o, "ow")
    else if (current(s, o)) s' = {
      ...at(o, "ow"),
      bind: { ...s.bind, owner_writing: true },
    }
    else s' = at(o, "fail"),
  }

  // B2, the owner, add-only: the same entry again is fine, another person's
  // is `bind_owner_taken`. The mutant `egress-before-owner` gives the box its
  // egress (B3) first.
  action op_owner(o: int): bool = {
    val pc = s.ops.get(o).pc
    val first = BUGS.contains("egress-before-owner")
    val writes = if (first) pc == "egress_first" else pc == "ow"
    all {
      writes,
      if (s.owner == 0 or s.owner == s.bind.person) s' = {
        ...at(o, if (first) "b3" else "b2"),
        owner: s.bind.person,
      }
      else s' = at(o, "fail"),
    }
  }

  // B3, the box's `agent-egress`.
  action op_egress(o: int): bool = {
    val pc = s.ops.get(o).pc
    val first = BUGS.contains("egress-before-owner")
    all {
      if (first) pc == "ow" else pc == "b2",
      s' = { ...at(o, if (first) "egress_first" else "b3"), egress: true },
    }
  }

  // Before B4, `action_is_open`: is this claim still current?
  action op_recheck(o: int): bool = all {
    s.ops.get(o).pc == "b3",
    s' = at(o, if (current(s, o)) "checked" else "fail"),
  }

  // B4, the box-map entry, add-only.
  action op_map(o: int): bool = all {
    s.ops.get(o).pc == "checked",
    s' = { ...at(o, "b4"), mapped: s.mapped.union(Set(POOLED)) },
  }

  // The result, which Core takes only from the current claim of an open
  // bind; a refused one changes nothing.
  action op_result(o: int): bool = {
    val pc = s.ops.get(o).pc
    all {
      pc == "b4" or pc == "fail",
      if (not(current(s, o))) s' = at(o, "idle")
      else if (pc == "b4") s' = {
        ...at(o, "idle"),
        bind: { ...s.bind, result: "done", leased: false },
      }
      else s' = { ...failed(s), ops: s.ops.set(o, { pc: "idle" }) },
    }
  }

  // The lease runs out, whether or not its holder is still working.
  action lapse: bool = all {
    s.bind.leased,
    s' = { ...s, bind: { ...s.bind, leased: false } },
  }

  // The operator crashes, or restarts: it forgets the claim it held.
  action crash(o: int): bool = all {
    s.faults < MAX_FAULTS,
    s.ops.get(o).pc != "idle",
    s' = { ...at(o, "idle"), faults: s.faults + 1 },
  }

  // The operator lists a named removal in `box-removals`.
  action list_removal: bool = all {
    s.removal_named,
    not(s.removal),
    s' = { ...s, removal: true },
  }

  // ── The reaper and the remover ────────────────────────────────────────

  // `reap_once` reads Core's retiring list and the cluster's lists: a
  // namespace may go when it has no `box-owners` and no `box-map` entry
  // (`reapable`). Skipping the owners (`reaper-ignores-owners`) is not a
  // mutant: Core retires a pool box as reapable only before `owner_writing`,
  // and the owner is written only after it, so `OwnedNeverReaped` holds
  // without the reaper's own check, which guards against Core being wrong.
  action reaper_read: bool = all {
    s.reaper == "idle",
    s.pool == "retiring",
    s.reapable,
    s.ns,
    s' = {
      ...s,
      reaper: "read",
      reaper_safe: (s.owner == 0 or BUGS.contains("reaper-ignores-owners"))
        and s.mapped == Set(),
    },
  }

  // It deletes on what it read, with no precondition.
  action reaper_delete: bool = all {
    s.reaper == "read",
    s' = {
      ...s,
      reaper: "idle",
      ns: if (s.reaper_safe) false else s.ns,
      reaped_owned: s.reaped_owned or (s.reaper_safe and s.ns and s.owner != 0),
    },
  }

  // Once the namespace is gone it tells Core, which takes it only for a
  // reapable box whose bind never recorded `owner_writing`.
  action reaper_gone: bool = all {
    s.pool == "retiring",
    s.reapable,
    not(s.ns),
    not(s.bind.owner_writing),
    s' = { ...s, pool: "gone" },
  }

  // `remove_once`: a namespace in `box-removals` whose removal Core backs.
  action remove: bool = all {
    s.removal,
    s.removal_named,
    s.ns,
    s' = { ...s, ns: false },
  }

  // Nothing happens. A run that has settled goes on in this state.
  action idle = s' = s

  action step = {
    nondet p = PEOPLE.oneOf()
    nondet o = OPERATORS.oneOf()
    any {
      idle,
      claim(p),
      expire_bind,
      retire_stale,
      prepare,
      start,
      name_removal,
      box_deleted,
      op_claim(o),
      op_b1(o),
      op_owner_writing(o),
      op_owner(o),
      op_egress(o),
      op_recheck(o),
      op_map(o),
      op_result(o),
      lapse,
      crash(o),
      list_removal,
      reaper_read,
      reaper_delete,
      reaper_gone,
      remove,
    }
  }

  // ── Safety ────────────────────────────────────────────────────────────

  /// @property hosted.one-live-box
  /// A person has at most one live box, the pool box is claimed at most
  /// once, and its namespace is mapped to no machine but its own.
  val OneLiveBox = and {
    PEOPLE.forall(p => live_of(s, p).size() <= 1),
    s.pool_claims <= 1,
    s.mapped.subseteq(Set(POOLED)),
  }

  /// @property hosted.box-serves-its-owner
  /// The box's owner entry names the person its bind was for, who is the
  /// owner of its machine while the machine stands.
  val OwnerIsTheClaimant = s.owner != 0 implies and {
    s.owner == s.bind.person,
    has_machine(s, POOLED) implies s.machines.get(POOLED).owner == s.owner,
  }

  /// @property hosted.box-serves-its-owner
  /// The pool box reaches nothing until its owner is written.
  val EgressOnlyWithOwner = s.egress implies s.owner != 0

  /// @property hosted.box-serves-its-owner
  /// The pool box's machine gets an enrolment code only once the box is
  /// committed to its person: its bind recorded `owner_writing` (from then
  /// on the reaper never takes it), or is done.
  val CodeOnlyForCommittedBox =
    (has_machine(s, POOLED) and s.machines.get(POOLED).code)
      implies (s.bind.owner_writing or s.bind.result == "done")

  /// @property hosted.reaper-spares-owned
  /// The reaper never deletes a namespace that has an owner.
  val OwnedNeverReaped = not(s.reaped_owned)

  // ── Liveness ──────────────────────────────────────────────────────────

  // What the system does on its own, each if it stays possible: Core's sweep
  // (the bind timeout, the pool's retirement, naming a removal), the scaler,
  // each operator's steps and claims, the lease running out, the reaper and
  // the remover. A person's claim and an operator's crash are not promised.
  temporal Fair = and {
    weakFair(expire_bind, s),
    weakFair(prepare, s),
    weakFair(start, s),
    weakFair(name_removal, s),
    weakFair(box_deleted, s),
    weakFair(lapse, s),
    weakFair(list_removal, s),
    weakFair(reaper_read, s),
    weakFair(reaper_delete, s),
    weakFair(reaper_gone, s),
    weakFair(remove, s),
    OPERATORS.forall(o => and {
      weakFair(op_claim(o), s),
      weakFair(op_b1(o), s),
      weakFair(op_owner_writing(o), s),
      weakFair(op_owner(o), s),
      weakFair(op_egress(o), s),
      weakFair(op_recheck(o), s),
      weakFair(op_map(o), s),
      weakFair(op_result(o), s),
    }),
  }

  // Nothing is left waiting: the bind has its result, every machine wanted
  // running is ready and every one wanted deleted is deleted, a pool box
  // retired is gone, and a bind that failed before its owner left its pool
  // box gone.
  def settled(st: State): bool = and {
    st.bind.asked implies st.bind.result != "",
    st.machines.keys().forall(m => {
      val x = st.machines.get(m)
      if (x.desired == "running") x.state == "ready" else x.state == "deleted"
    }),
    st.pool != "retiring",
    (st.bind.result == "failed" and not(st.bind.owner_writing))
      implies st.pool == "gone",
  }

  /// @property hosted.claim-settles
  /// Whatever the operators' crashes and lapsed leases, every bind ends with
  /// a result, every machine wanted running becomes ready, and every box a
  /// failed bind leaves is reaped or removed.
  temporal ClaimSettles = Fair implies eventually(always(settled(s)))
}
