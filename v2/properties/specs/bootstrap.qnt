// Bootstrap Quint spec verifying dense monotonic stream sequence assignment.
module bootstrap {
  const MAX_SEQ: int
  const BUG_SKIP_SEQ: bool

  var seq: int
  var log: List[int]

  action init = all {
    seq' = 0,
    log' = List(),
  }

  action append_event = {
    val next_val = if (BUG_SKIP_SEQ) seq + 2 else seq + 1
    all {
      seq < MAX_SEQ,
      seq' = next_val,
      log' = log.append(next_val),
    }
  }

  action done = all {
    seq >= MAX_SEQ,
    seq' = seq,
    log' = log,
  }

  action step = any {
    append_event,
    done,
  }

  val inv_dense_monotonic: bool = and {
    seq >= 0,
    log.length() == seq,
    0.to(log.length() - 1).forall(i => log[i] == i + 1),
  }
}
