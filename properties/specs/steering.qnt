// Mid-turn steering, turn & activity item lifecycle, orphaned-turn reaping,
// and interactive approval/question settlement.
//
// Models `session_activity/service.py`, `session_activity/bridge_turns.py`,
// `db/stores/session_activity_store.py`, and the host steering state machine
// (`agent-providers/src/host/session-host.ts`).
module steering {
  type Turn = {
    status: str,             // "none" | "queued" | "running" | "completed" | "interrupted" | "error"
    rev: int,
    steered: List[int],      // steered message ids in arrival order
    work_markers: Set[int],  // message ids currently holding a work marker
    last_activity: int,
    reaped: bool,
    reaped_while_live: bool,
    reaped_early: bool,
    reaped_with_open_approval: bool,
    reopened: bool,
    attached_after_end: bool,
  }

  type ItemState = {
    rev: int,
    regressed: bool,
  }

  type MsgState = {
    state: str,     // "unsent" | "queued" | "steered" | "started" | "completed" | "dropped"
    turn: int,      // 0 when not attached to a turn
    delivery: str,  // "" | "steered" | "queued"
    arrival: int,
    steered_with_open_approval: bool,
  }

  type Approval = {
    turn: int,
    state: str,      // "none" | "open" | "answered" | "closed" | "expired"
    expires_at: int,
    settled_by: int, // 0 when not answered
    settled_count: int,
    settled_after_expiry: bool,
  }

  type State = {
    can_steer: bool,
    session_live: bool,
    clock: int,
    next_arrival: int,
    turns: int -> Turn,
    items: int -> ItemState,
    messages: int -> MsgState,
    approvals: int -> Approval,
    allowed_actors: Set[int],
  }

  const TURNS: Set[int]
  const MESSAGES: Set[int]
  const ITEMS: Set[int]
  const APPROVALS: Set[int]
  const ACTORS: Set[int]
  const ALLOWED: Set[int]
  const CAN_STEER: bool
  const QUIET_BOUND: int
  const APPROVAL_TTL: int
  const MAX_REV: int
  const MAX_CLOCK: int
  const BUGS: Set[str]

  pure val ENDED: Set[str] = Set("completed", "interrupted", "error")

  pure val EMPTY_TURN: Turn = {
    status: "none",
    rev: 0,
    steered: List(),
    work_markers: Set(),
    last_activity: 0,
    reaped: false,
    reaped_while_live: false,
    reaped_early: false,
    reaped_with_open_approval: false,
    reopened: false,
    attached_after_end: false,
  }

  pure val EMPTY_ITEM: ItemState = { rev: 0, regressed: false }
  pure val EMPTY_MSG: MsgState = {
    state: "unsent",
    turn: 0,
    delivery: "",
    arrival: 0,
    steered_with_open_approval: false,
  }
  pure val EMPTY_APPROVAL: Approval = {
    turn: 0,
    state: "none",
    expires_at: 0,
    settled_by: 0,
    settled_count: 0,
    settled_after_expiry: false,
  }

  var s: State

  def has_open_approval(st: State, t: int): bool =
    APPROVALS.exists(r => st.approvals.get(r).turn == t and st.approvals.get(r).state == "open")

  def running_turns(st: State): Set[int] =
    TURNS.filter(t => st.turns.get(t).status == "running")

  action init = s' = {
    can_steer: CAN_STEER,
    session_live: true,
    clock: 0,
    next_arrival: 1,
    turns: TURNS.mapBy(t => EMPTY_TURN),
    items: ITEMS.mapBy(i => EMPTY_ITEM),
    messages: MESSAGES.mapBy(m => EMPTY_MSG),
    approvals: APPROVALS.mapBy(r => EMPTY_APPROVAL),
    allowed_actors: ALLOWED,
  }

  // Start a new turn for an unsent or queued message when no turn is running.
  action start_turn(t: int, m: int): bool = {
    val turn = s.turns.get(t)
    val msg = s.messages.get(m)
    all {
      turn.status == "none",
      running_turns(s) == Set(),
      msg.state == "unsent" or msg.state == "queued",
      s.session_live,
      s' = { ...s,
        turns: s.turns.set(t, { ...turn,
          status: "running",
          rev: 1,
          last_activity: s.clock,
        }),
        messages: s.messages.set(m, {
          state: "started",
          turn: t,
          delivery: msg.delivery,
          arrival: if (msg.arrival > 0) msg.arrival else s.next_arrival,
          steered_with_open_approval: msg.steered_with_open_approval,
        }),
        next_arrival: if (msg.arrival > 0) s.next_arrival else s.next_arrival + 1,
      },
    }
  }

  // A new message arrives while turn `t` is running: steer only when the host
  // supports steering and no approval is open; otherwise queue.
  action arrive_during_turn(t: int, m: int): bool = {
    val turn = s.turns.get(t)
    val msg = s.messages.get(m)
    val open_req = has_open_approval(s, t)
    val may_steer =
      (s.can_steer and (not(open_req) or BUGS.contains("steer-with-open-approval")))
        or BUGS.contains("steer-without-capability")
    val already = turn.steered.indices().exists(i => turn.steered.nth(i) == m)
    val next_steered =
      if (BUGS.contains("duplicate-steer"))
        turn.steered.append(m).append(m)
      else if (BUGS.contains("reverse-steer-order"))
        List(m).concat(turn.steered)
      else
        turn.steered.append(m)
    all {
      turn.status == "running",
      msg.state == "unsent",
      not(already),
      if (may_steer)
        s' = { ...s,
          turns: s.turns.set(t, { ...turn,
            steered: next_steered,
            work_markers: turn.work_markers.union(Set(m)),
            last_activity: s.clock,
          }),
          messages: s.messages.set(m, {
            state: "steered",
            turn: t,
            delivery: "steered",
            arrival: s.next_arrival,
            steered_with_open_approval: open_req,
          }),
          next_arrival: s.next_arrival + 1,
        }
      else
        s' = { ...s,
          messages: s.messages.set(m, {
            state: "queued",
            turn: 0,
            delivery: "queued",
            arrival: s.next_arrival,
            steered_with_open_approval: false,
          }),
          next_arrival: s.next_arrival + 1,
        },
    }
  }

  // Concurrent race: turn `t` ends as message `m` arrives. Either `m` is
  // queued for a subsequent turn, or (under a mutant) dropped or attached to
  // the already-ended turn.
  action steer_race_turn_end(t: int, m: int): bool = {
    val turn = s.turns.get(t)
    val msg = s.messages.get(m)
    all {
      ENDED.contains(turn.status),
      msg.state == "unsent",
      if (BUGS.contains("drop-on-turn-end-race"))
        s' = { ...s,
          messages: s.messages.set(m, {
            state: "dropped",
            turn: 0,
            delivery: "",
            arrival: s.next_arrival,
            steered_with_open_approval: false,
          }),
          next_arrival: s.next_arrival + 1,
        }
      else if (BUGS.contains("attach-to-ended-turn"))
        s' = { ...s,
          turns: s.turns.set(t, { ...turn,
            steered: turn.steered.append(m),
            attached_after_end: true,
          }),
          messages: s.messages.set(m, {
            state: "steered",
            turn: t,
            delivery: "steered",
            arrival: s.next_arrival,
            steered_with_open_approval: false,
          }),
          next_arrival: s.next_arrival + 1,
        }
      else
        s' = { ...s,
          messages: s.messages.set(m, {
            state: "queued",
            turn: 0,
            delivery: "queued",
            arrival: s.next_arrival,
            steered_with_open_approval: false,
          }),
          next_arrival: s.next_arrival + 1,
        },
    }
  }

  // Report an activity item revision; stale/equal revisions are ignored unless
  // the mutant allows regression.
  action report_item(i: int, rev: int): bool = {
    val cur = s.items.get(i)
    val stale = rev <= cur.rev
    all {
      rev >= 1 and rev <= MAX_REV,
      if (not(stale))
        s' = { ...s, items: s.items.set(i, { ...cur, rev: rev }) }
      else if (BUGS.contains("allow-stale-revision"))
        s' = { ...s, items: s.items.set(i, { rev: rev, regressed: true }) }
      else
        s' = s,
    }
  }

  // End a running turn with a terminal status, clearing all work markers.
  action end_turn(t: int, terminal: str): bool = {
    val turn = s.turns.get(t)
    all {
      turn.status == "running",
      ENDED.contains(terminal),
      s' = { ...s,
        turns: s.turns.set(t, { ...turn,
          status: terminal,
          rev: turn.rev + 1,
          work_markers:
            if (BUGS.contains("leak-work-markers")) turn.work_markers
            else Set(),
          last_activity: s.clock,
        }),
        messages: s.messages.keys().mapBy(m => {
          val msg = s.messages.get(m)
          if (msg.turn == t and (msg.state == "started" or msg.state == "steered"))
            { ...msg, state: "completed" }
          else msg
        }),
      },
    }
  }

  // Mutant: an ended turn accepts a non-terminal transition back to running.
  action reopen_ended_turn(t: int): bool = {
    val turn = s.turns.get(t)
    all {
      BUGS.contains("reopen-ended-turn"),
      ENDED.contains(turn.status),
      s' = { ...s,
        turns: s.turns.set(t, { ...turn,
          status: "running",
          rev: turn.rev + 1,
          reopened: true,
        }),
      },
    }
  }

  // Orphaned-turn reaper (`end_orphaned_turns`): ends a quiet running turn as
  // interrupted only when its session is offline, no approval is open, and
  // `clock - last_activity >= QUIET_BOUND`.
  action reap_orphaned_turn(t: int): bool = {
    val turn = s.turns.get(t)
    val open_req = has_open_approval(s, t)
    val is_quiet = s.clock - turn.last_activity >= QUIET_BOUND
    all {
      turn.status == "running",
      not(s.session_live) or BUGS.contains("reap-live-session"),
      is_quiet or BUGS.contains("reap-before-quiet"),
      not(open_req) or BUGS.contains("reap-with-open-approval"),
      s' = { ...s,
        turns: s.turns.set(t, { ...turn,
          status: "interrupted",
          rev: turn.rev + 1,
          work_markers:
            if (BUGS.contains("leak-work-markers")) turn.work_markers
            else Set(),
          reaped: true,
          reaped_while_live: s.session_live,
          reaped_early: not(is_quiet),
          reaped_with_open_approval: open_req,
        }),
        messages: s.messages.keys().mapBy(m => {
          val msg = s.messages.get(m)
          if (msg.turn == t and (msg.state == "started" or msg.state == "steered"))
            { ...msg, state: "completed" }
          else msg
        }),
      },
    }
  }

  // Open an approval/question request on a running turn.
  action open_approval(r: int, t: int): bool = {
    val req = s.approvals.get(r)
    val turn = s.turns.get(t)
    all {
      req.state == "none",
      turn.status == "running",
      s' = { ...s,
        approvals: s.approvals.set(r, {
          turn: t,
          state: "open",
          expires_at: s.clock + APPROVAL_TTL,
          settled_by: 0,
          settled_count: 0,
          settled_after_expiry: false,
        }),
      },
    }
  }

  // Answer an approval request.
  action answer_approval(r: int, actor: int): bool = {
    val req = s.approvals.get(r)
    val authorized = s.allowed_actors.contains(actor)
    val unexpired = s.clock < req.expires_at
    val is_open = req.state == "open"
    all {
      req.state != "none",
      is_open or BUGS.contains("double-settle-approval"),
      authorized or BUGS.contains("skip-approval-authz"),
      unexpired or BUGS.contains("settle-expired-approval"),
      s' = { ...s,
        approvals: s.approvals.set(r, { ...req,
          state: "answered",
          settled_by: actor,
          settled_count: req.settled_count + 1,
          settled_after_expiry: req.settled_after_expiry or not(unexpired),
        }),
      },
    }
  }

  // Expire an open approval request once its deadline has passed.
  action expire_approval(r: int): bool = {
    val req = s.approvals.get(r)
    all {
      req.state == "open",
      s.clock >= req.expires_at,
      s' = { ...s,
        approvals: s.approvals.set(r, { ...req,
          state: "expired",
          settled_count: req.settled_count + 1,
        }),
      },
    }
  }

  action session_offline: bool = all {
    s.session_live,
    s' = { ...s, session_live: false },
  }

  action session_online: bool = all {
    not(s.session_live),
    s' = { ...s, session_live: true },
  }

  action tick: bool = all {
    s.clock < MAX_CLOCK,
    s' = { ...s, clock: s.clock + 1 },
  }

  action step = {
    nondet t = TURNS.oneOf()
    nondet m = MESSAGES.oneOf()
    nondet i = ITEMS.oneOf()
    nondet rev = 1.to(MAX_REV).oneOf()
    nondet terminal = ENDED.oneOf()
    nondet r = APPROVALS.oneOf()
    nondet actor = ACTORS.oneOf()
    any {
      start_turn(t, m),
      arrive_during_turn(t, m),
      steer_race_turn_end(t, m),
      report_item(i, rev),
      end_turn(t, terminal),
      reopen_ended_turn(t),
      reap_orphaned_turn(t),
      open_approval(r, t),
      answer_approval(r, actor),
      expire_approval(r),
      session_offline,
      session_online,
      tick,
    }
  }

  /// @property steering.capability-respected
  /// No message is delivered as "steered" unless the host supports steering
  /// and the turn has no open approval request.
  val CapabilityRespected = MESSAGES.forall(m =>
    s.messages.get(m).delivery == "steered" implies (
      s.can_steer and not(s.messages.get(m).steered_with_open_approval)
    ))

  /// @property steering.order-preserved
  /// Every turn's steered messages are strictly increasing in arrival order
  /// and contain no duplicates.
  val OrderPreserved = TURNS.forall(t => {
    val steered = s.turns.get(t).steered
    steered.indices().forall(i => steered.indices().forall(j =>
      i < j implies (
        steered.nth(i) != steered.nth(j)
          and s.messages.get(steered.nth(i)).arrival < s.messages.get(steered.nth(j)).arrival
      )
    ))
  })

  /// @property steering.turn-end-race-no-loss
  /// No message is dropped on a turn-end race and no message is attached to an
  /// already-ended turn.
  val TurnEndRaceNoLoss = and {
    MESSAGES.forall(m => s.messages.get(m).state != "dropped"),
    TURNS.forall(t => not(s.turns.get(t).attached_after_end)),
  }

  /// @property steering.work-markers-cleared
  /// Ended turns retain no work markers, and every active steered message
  /// holds its marker while its turn is running.
  val WorkMarkersCleared = TURNS.forall(t => {
    val turn = s.turns.get(t)
    and {
      ENDED.contains(turn.status) implies turn.work_markers == Set(),
      turn.status == "running" implies
        turn.steered.indices().forall(i => turn.work_markers.contains(turn.steered.nth(i))),
    }
  })

  /// @property session.item-revision-monotonic
  /// No activity item ever regresses to a stale or equal revision.
  val ItemRevisionMonotonic = ITEMS.forall(i => not(s.items.get(i).regressed))

  /// @property session.turn-ended-terminal
  /// Once a turn ends, it is never reopened and accepts no new steered message.
  val TurnEndedTerminal = TURNS.forall(t =>
    not(s.turns.get(t).reopened) and not(s.turns.get(t).attached_after_end))

  /// @property session.orphaned-turn-reaped-only-offline
  /// A reaped turn was never live, never reaped before QUIET_BOUND, and never
  /// reaped while waiting on an open approval request.
  val OrphanedTurnReapedOnlyOffline = TURNS.forall(t => {
    val turn = s.turns.get(t)
    turn.reaped implies (
      not(turn.reaped_while_live)
        and not(turn.reaped_early)
        and not(turn.reaped_with_open_approval)
    )
  })

  /// @property session.approval-authz
  /// Every answered approval request was answered by an authorized actor.
  val ApprovalAuthz = APPROVALS.forall(r => {
    val req = s.approvals.get(r)
    req.state == "answered" implies s.allowed_actors.contains(req.settled_by)
  })

  /// @property session.approval-single-settlement
  /// Every approval request settles at most once and never past its expiry.
  val ApprovalSingleSettlement = APPROVALS.forall(r => {
    val req = s.approvals.get(r)
    req.settled_count <= 1 and not(req.settled_after_expiry)
  })
}
