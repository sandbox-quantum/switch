#!/usr/bin/env python3
"""Run the Quint models: check the invariants, and see each fail on its bug.

    python3 properties/specs/run.py verify            # every check must pass
    python3 properties/specs/run.py verify --deep     # and the larger bounds
    python3 properties/specs/run.py mutants           # every mutant must be caught
    python3 properties/specs/run.py                   # verify and mutants

`verify` has TLC search every state `delivery.qnt`, `ownership.qnt`, `signals.qnt` and `hosted_bind.qnt` can reach in the bounds
`configs.qnt` gives a module, and checks each invariant in all of them. It is
exhaustive in those bounds and says nothing about more rooms, agents, rows or
writers. `ownership_eventual.qnt` and `hosted_bind.qnt`'s `ClaimSettles` are checked the same way for a temporal
property (`TEMPORAL`): over every run, under the fairness it states.
`mutants` does the same on a module with one behaviour that is not in the code
switched on, and expects the named property to be violated: a property that
holds on a system with that bug could not have caught it. Both need `quint` and
Java.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SPECS = Path(__file__).resolve().parent

INVARIANTS = [
    "RoomSeqDense",
    "DecidedAtWrite",
    "OwnSeqContiguous",
    "AddressedExactlyOnce",
    "NoEventsAfterLeave",
    "NoSilentLoss",
]

LEASE_INVARIANTS = ["NoOverlap", "FencedTakeover"]

LEASE_TEMPORAL = ["OwnershipEventual"]

BIND_INVARIANTS = [
    "OneLiveBox",
    "OwnerIsTheClaimant",
    "EgressOnlyWithOwner",
    "CodeOnlyForCommittedBox",
    "OwnedNeverReaped",
]

BIND_TEMPORAL = ["ClaimSettles"]

# Properties checked as temporal formulas (`--temporal`), over whole runs and
# under the fairness each states, rather than as invariants of every state.
TEMPORAL = set(LEASE_TEMPORAL) | set(BIND_TEMPORAL)

SIGNAL_INVARIANTS = [
    "NoWrongAnswerPastBound",
    "LossOnlyDelays",
    "NoStrandedRow",
    "ReadsEveryRow",
]

STEERING_INVARIANTS = [
    "CapabilityRespected",
    "OrderPreserved",
    "TurnEndRaceNoLoss",
    "WorkMarkersCleared",
    "ItemRevisionMonotonic",
    "TurnEndedTerminal",
    "OrphanedTurnReapedOnlyOffline",
    "ApprovalAuthz",
    "ApprovalSingleSettlement",
]

# Modules in configs.qnt whose every invariant must hold, with those it names,
# and the ones that take minutes.
CHECKS = [
    ("bus", INVARIANTS),
    ("retention", INVARIANTS),
    ("recipients", INVARIANTS),
    ("lease", LEASE_INVARIANTS),
    ("signals_view", SIGNAL_INVARIANTS),
    ("signals_cache", SIGNAL_INVARIANTS),
    ("signals_room", SIGNAL_INVARIANTS),
    ("lease_eventual", LEASE_TEMPORAL),
    ("hosted_bind_check", BIND_INVARIANTS),
    ("hosted_bind_eventual", BIND_TEMPORAL),
    ("steering_steer", STEERING_INVARIANTS),
    ("steering_queue", STEERING_INVARIANTS),
]
DEEP_CHECKS = [
    ("recipients_deep", INVARIANTS),
    ("lease_deep", LEASE_INVARIANTS),
    ("lease_eventual_deep", LEASE_TEMPORAL),
]

# (module in configs.qnt, the invariant it must violate)
MUTANTS = [
    ("mutant_room_seq_from_counter", "RoomSeqDense"),
    ("mutant_late_delivery", "DecidedAtWrite"),
    ("mutant_number_from_highest_retained", "OwnSeqContiguous"),
    ("mutant_no_source_dedupe", "AddressedExactlyOnce"),
    ("mutant_forget_without_lock", "NoEventsAfterLeave"),
    ("mutant_store_skips_membership_recheck", "NoEventsAfterLeave"),
    ("mutant_expire_without_drop_mark", "NoSilentLoss"),
    ("mutant_own_seq_released_early", "NoSilentLoss"),
    ("mutant_created_at_transaction_start", "NoSilentLoss"),
    ("mutant_claim_ignores_holder", "NoOverlap"),
    ("mutant_release_before_stop", "NoOverlap"),
    ("mutant_stop_at_full_lease", "NoOverlap"),
    ("mutant_write_without_token", "FencedTakeover"),
    ("mutant_view_acts_on_payload", "LossOnlyDelays"),
    ("mutant_no_resync", "LossOnlyDelays"),
    ("mutant_no_recheck", "NoWrongAnswerPastBound"),
    ("mutant_applies_overtaken_reread", "LossOnlyDelays"),
    ("mutant_skips_if_changed_since", "LossOnlyDelays"),
    ("mutant_cache_acts_on_payload", "NoWrongAnswerPastBound"),
    ("mutant_hold_survives_reconnect", "NoWrongAnswerPastBound"),
    ("mutant_no_generation", "NoWrongAnswerPastBound"),
    ("mutant_ttl_from_store", "NoWrongAnswerPastBound"),
    ("mutant_no_wake_on_reconnect", "NoStrandedRow"),
    ("mutant_reads_announced_row", "ReadsEveryRow"),
    ("mutant_lapsed_holder_kept", "OwnershipEventual"),
    ("mutant_eventual_claim_ignores_holder", "OwnershipEventual"),
    ("mutant_no_suspend", "OwnershipEventual"),
    ("mutant_renews_after_death", "OwnershipEventual"),
    ("mutant_live_ignores_lapse", "OwnershipEventual"),
    ("mutant_owner_excludes_self", "OwnershipEventual"),
    ("mutant_no_handoff", "OwnershipEventual"),
    ("mutant_keeps_rows_on_resume", "OwnershipEventual"),
    ("mutant_claim_without_lock", "OneLiveBox"),
    ("mutant_pool_claim_ignores_state", "OneLiveBox"),
    ("mutant_owner_without_asking", "OwnedNeverReaped"),
    ("mutant_fail_bind_ignores_owner", "OwnedNeverReaped"),
    ("mutant_egress_before_owner", "EgressOnlyWithOwner"),
    ("mutant_prepare_skips_owner_written", "CodeOnlyForCommittedBox"),
    ("mutant_fail_bind_keeps_pool", "ClaimSettles"),
    ("mutant_deleted_box_never_named", "ClaimSettles"),
    ("mutant_steer_without_capability", "CapabilityRespected"),
    ("mutant_steer_with_open_approval", "CapabilityRespected"),
    ("mutant_duplicate_steer", "OrderPreserved"),
    ("mutant_reverse_steer_order", "OrderPreserved"),
    ("mutant_drop_on_turn_end_race", "TurnEndRaceNoLoss"),
    ("mutant_attach_to_ended_turn", "TurnEndRaceNoLoss"),
    ("mutant_leak_work_markers", "WorkMarkersCleared"),
    ("mutant_allow_stale_revision", "ItemRevisionMonotonic"),
    ("mutant_reopen_ended_turn", "TurnEndedTerminal"),
    ("mutant_reap_live_session", "OrphanedTurnReapedOnlyOffline"),
    ("mutant_reap_before_quiet", "OrphanedTurnReapedOnlyOffline"),
    ("mutant_reap_with_open_approval", "OrphanedTurnReapedOnlyOffline"),
    ("mutant_skip_approval_authz", "ApprovalAuthz"),
    ("mutant_double_settle_approval", "ApprovalSingleSettlement"),
    ("mutant_settle_expired_approval", "ApprovalSingleSettlement"),
]


def check(module: str, invariants: list[str]) -> tuple[str, str]:
    """What `quint verify` concluded for a module, from the JSON it writes with
    `--out` rather than from what it prints: `ok`, `violation`, or `error` when
    it concluded nothing (a type error, a crash of TLC or Java, a changed
    format), with whatever it said. A module's properties are all invariants
    or all temporal (`TEMPORAL`)."""
    temporal = [name for name in invariants if name in TEMPORAL]
    if temporal and len(temporal) != len(invariants):
        return "error", f"{module} mixes invariants and temporal properties"
    flag = "--temporal" if temporal else "--invariant"
    with tempfile.TemporaryDirectory() as work:
        report = Path(work) / "report.json"
        run = subprocess.run(
            [
                "quint",
                "verify",
                "--backend=tlc",
                f"--main={module}",
                "--init=init",
                "--step=step",
                f"{flag}={','.join(invariants)}",
                f"--out={report}",
                str(SPECS / "configs.qnt"),
            ],
            capture_output=True,
            text=True,
            cwd=work,
        )
        said = run.stdout + run.stderr
        try:
            result = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            return "error", f"no report: {error}\n{said}"
    status = result.get("status")
    if result.get("stage") != "verifying":
        return (
            "error",
            f"stopped at {result.get('stage')}: {result.get('errors')}\n{said}",
        )
    if status == "ok" and run.returncode == 0:
        return "ok", said
    if status == "violation" and run.returncode != 0:
        return "violation", said
    return "error", f"status {status!r}, exit {run.returncode}\n{said}"


def _parse_shard(spec: str) -> tuple[int, int]:
    parts = spec.split("/")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise argparse.ArgumentTypeError(f"shard must be K/N (got {spec!r})")
    index, total = int(parts[0]), int(parts[1])
    if total < 1 or not (1 <= index <= total):
        raise argparse.ArgumentTypeError(
            f"shard index must satisfy 1 <= K <= N (got {spec!r})"
        )
    return index, total


def _take_shard[T](items: list[T], shard: tuple[int, int] | None) -> list[T]:
    if shard is None:
        return items
    index, total = shard
    return items[index - 1 :: total]


def verify(modules: list[tuple[str, list[str]]], *, jobs: int = 1) -> int:
    def _one(entry: tuple[str, list[str]]) -> tuple[str, list[str], str, str, float]:
        module, invariants = entry
        started = time.monotonic()
        status, said = check(module, invariants)
        return module, invariants, status, said, time.monotonic() - started

    failures = 0
    if jobs <= 1:
        results = (_one(entry) for entry in modules)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            results = iter(list(pool.map(_one, modules)))
    for module, invariants, status, said, elapsed in results:
        if status == "ok":
            print(
                f"ok     {module} ({elapsed:.1f}s): {', '.join(invariants)}",
                flush=True,
            )
            continue
        failures += 1
        print(
            f"FAILED {module} ({elapsed:.1f}s): {status}", file=sys.stderr, flush=True
        )
        print(said[-4000:], file=sys.stderr, flush=True)
    return failures


def mutants(entries: list[tuple[str, str]] | None = None, *, jobs: int = 1) -> int:
    selected = MUTANTS if entries is None else entries

    def _one(entry: tuple[str, str]) -> tuple[str, str, str, str, float]:
        module, invariant = entry
        started = time.monotonic()
        status, said = check(module, [invariant])
        return module, invariant, status, said, time.monotonic() - started

    failures = 0
    if jobs <= 1:
        results = (_one(entry) for entry in selected)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            results = iter(list(pool.map(_one, selected)))
    for module, invariant, status, said, elapsed in results:
        if status == "violation":
            print(
                f"ok     {module} ({elapsed:.1f}s) violates {invariant}",
                flush=True,
            )
            continue
        failures += 1
        reason = (
            f"{invariant} held, so it cannot see this bug"
            if status == "ok"
            else "the check did not run to a conclusion"
        )
        print(
            f"FAILED {module} ({elapsed:.1f}s): {reason}", file=sys.stderr, flush=True
        )
        print(said[-4000:], file=sys.stderr, flush=True)
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "mode", nargs="?", choices=["verify", "mutants", "all"], default="all"
    )
    parser.add_argument("--deep", action="store_true", help="also the larger bounds")
    parser.add_argument(
        "--shard",
        type=_parse_shard,
        default=None,
        help="run only shard K/N (1-indexed round-robin across checks and mutants)",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="concurrent quint/TLC processes within this worker (default: 1)",
    )
    args = parser.parse_args()
    failures = 0
    if args.mode in ("verify", "all"):
        modules = _take_shard(CHECKS + (DEEP_CHECKS if args.deep else []), args.shard)
        failures += verify(modules, jobs=args.jobs)
    if args.mode in ("mutants", "all"):
        failures += mutants(_take_shard(MUTANTS, args.shard), jobs=args.jobs)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
