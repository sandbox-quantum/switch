use switch_logic::next_seq;

// property: bus.seq-monotonic-dense [code]
#[test]
fn next_seq_advances_monotonically_and_guards_overflow() {
    assert_eq!(next_seq(0), Some(1));
    assert_eq!(next_seq(41), Some(42));
    assert_eq!(next_seq(u64::MAX), None);
}
