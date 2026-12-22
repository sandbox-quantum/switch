// Bootstrap Quint spec verifying dense monotonic stream sequence assignment.
module bootstrap {
  var seq: int
  var log: List[int]

  action init = all {
    seq' = 0,
    log' = List(),
  }

  action append_event = all {
    seq' = seq + 1,
    log' = log.append(seq + 1),
  }

  action step = append_event

  val inv_dense_monotonic: bool = and {
    seq >= 0,
    log.length() == seq,
    0.to(log.length() - 1).forall(i => log[i] == i + 1),
  }
}
