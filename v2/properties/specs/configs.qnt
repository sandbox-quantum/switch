// Bounded TLC model-checking configurations and mutants for Switch Base v2.
module bootstrap_check {
  import bootstrap(MAX_SEQ = 5, BUG_SKIP_SEQ = false).* from "./bootstrap"
}

module mutant_skip_seq {
  import bootstrap(MAX_SEQ = 5, BUG_SKIP_SEQ = true).* from "./bootstrap"
}
