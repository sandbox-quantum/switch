# Test suite consolidation: from unit tests to properties

Status: Wave 1 (Phase 0 tooling and Phases 1 to 9, unit-to-unit cleanup and harness speedups) is merged in #2560. Wave 2 (replacing unit tests with property checkers, contracts and fast-lane scenarios) is starting on `main` (Track A) with the v1 property checkers, followed by Track B once `work/property-testing-v2` merges.

Switch's core test suite has grown one unit test at a time. Property-based
testing (`docs/design/property-testing-v1.md`, the `testing` skill) now checks
many of the same behaviours at a higher level: Hypothesis state machines on
real Postgres, Quint models, pure properties over generated inputs, the HTTP
surface fuzzer and the fast lane. New work prefers those checkers. This plan
cleans up the existing suite to match. It deletes or merges unit tests whose
claims a higher-level checker already holds, and writes the missing checkers
where it does not.

The aim is a better return on the suite: fewer lines to maintain, less CI time
and fewer tests that break on a refactor while the behaviour stays the same.
**Correctness is not traded for it.** Each deletion has to show that something
still catches what the deleted test caught (see "Gates").

Scope: the core test suites, which are `core/tests/` and
`deploy/hosted/controller/tests/`. Console's TypeScript tests are out of scope
for now.

## Where we start

Measured on main on 6 December 2026 with `just test-baseline` and
`just test-inventory --ci-runs 15`.

| | |
| --- | --- |
| Test files | 1,220 (1,172 in `core/tests/`, 48 in `deploy/hosted/controller/tests/`), plus their helper modules |
| Lines | about 455k |
| Collected tests | 22,651, of which 8,915 reach the database |
| Files using mocks or `monkeypatch` | 429 |
| Test time | about 4,050 seconds summed over workers, measured under coverage, so higher than a plain run |
| PR CI | three shards of about five minutes each |
| Failures in the last 15 failed PR CI runs on main | 7, in four files |

By area, largest first (seconds are under coverage, summed over workers;
"unique lines" are product lines that only that area's files run):

| Area | Files | Lines | Tests | Seconds | Unique lines |
| --- | --- | --- | --- | --- | --- |
| bridges/collaboration | 230 | 100,033 | 5,236 | 241 | 15,547 |
| gateway | 173 | 80,143 | 3,611 | 1,777 | 7,996 |
| hosted (core and controller) | 82 | 43,553 | 2,534 | 247 | 7,671 |
| top-level | 146 | 41,165 | 2,155 | 402 | 4,070 |
| bridges/agent | 136 | 38,783 | 1,551 | 151 | 4,611 |
| db | 80 | 22,862 | 779 | 113 | 1,132 |
| management | 47 | 22,237 | 910 | 349 | 3,010 |
| delivery-bus | 58 | 20,726 | 899 | 129 | 1,788 |
| connections | 22 | 15,230 | 986 | 89 | 1,127 |
| everything else | 246 | 70,330 | 3,990 | 554 | 10,537 |

What stands out:

- **Lines and time are in different places.** `bridges/collaboration` has
  the most lines but takes only 6% of the time. `gateway` has 18% of the
  lines and 44% of the time. One file, `gateway/role_matrix/test_role_matrix.py`
  (412 tests), takes 554 seconds alone, 14% of the suite. The next slowest
  are `role_matrix/test_flags_match_routes.py` (139 s),
  `tests/test_e2e_surface.py` (131 s) and `gateway/test_name_rules.py`
  (101 s). For CI time, phase 6 pays most. For maintenance, phase 4 does.
- **Few failures on main.** CI failures on main cluster in
  `management/test_controllers_across_processes.py` and
  `gateway/test_authkit_sign_in.py`. Flaky tests are not a major cost
  today.
- **`deploy/hosted/controller/tests/test_migration_copy.py` fails on macOS.**
  The copy reads its SQLite store through `/proc/self/fd`, which exists only
  on Linux. CI runs on Linux. `just test-baseline` therefore exits non-zero
  on a Mac after writing everything it measured.

## Principles

- **Group by claim, not by function.** For each area, list what the tests
  claim about Switch's behaviour, then decide where each claim should be
  checked. A claim checked in three layers (route, service, store) needs one
  good checker, not three.
- **Choose the level the `testing` skill gives.** A property for anything that
  crosses processes, tenants, the bridge, the bus, leases or retries. The fast
  lane for a user-visible flow. A unit test for pure logic (parsing, mapping,
  formatting, error classification) and for fail-loud behaviour (missing
  config raises).
- **Unit tests that earn their place stay.** The cleanup is not about deleting
  unit tests. It is about removing the ones that repeat a higher-level check
  or only pin how the code is written.
- **Cleanup PRs do not change behaviour.** If the work finds a bug, it is fixed
  in its own PR with a regression check and a CHANGELOG entry.

## Gates

A test is deleted only when all of these hold. Each cleanup PR reports them.

1. **Mutation parity.** Run mutation testing on the area's product modules,
   once with the old tests and once with the tests that remain plus the
   checkers that replace them. Every mutant the old tests killed must still be
   killed. Where one is not, the PR either keeps a test for it or says why the
   mutant does not matter, for example because it is equivalent to the
   original code. Mutation runs are slow, so they run locally for each cleanup
   PR, not in CI. They are a tool for deciding what a cleanup may delete, not
   part of the test suite: nothing runs them on a change, and their result is
   only recorded in the cleanup PR.
2. **Deterministic kills only.** A machine at the `ci` profile draws only a few
   random examples, so it may catch a mutant in one run and miss it in the
   next, where a unit test always fails. For parity, machines run
   derandomized, and a mutant counts as killed only if it is killed on every
   run. A mutant caught only sometimes keeps its old test, or gets a fixed
   scenario beside the machine.
3. **Only PR-gating checkers replace a test.** On a product-code pull request,
   these run: Hypothesis state machines at the `ci` profile, pure properties
   and contract/golden-vector suites under `core/tests/switch_core/properties/`
   (everything not marked `schemathesis`), and the fast lane (`e2e-fast`).
   These do not gate product-code PRs: the HTTP surface fuzzer
   (`test_http_surface.py`, marked `schemathesis` and run nightly), Quint
   models (`properties-model`, which triggers only when `properties/specs/**`
   changes), the system lanes and their history checks, the migration
   end-to-end run, machines at the nightly profile and the deep Quint bounds.
   They add depth, but deleting a test in their favour would move a failure
   from the pull request to the next morning.
4. **Unique coverage is replaced.** Per-test coverage contexts show which lines
   only one test reaches. Those lines need another checker before the test
   goes. Tests that reach nothing unique are the first candidates.
5. **Regression pins stay.** A test that reproduces a specific bug (a race, a
   lost message, a cross-tenant read) is kept, or moved into a machine's fixed
   scenarios. It is never just dropped.
6. **Shared harnesses are not test files to clean up.** Checkers import
   `tests/conftest.py`, `tests/switch_core/hosted_machine_helpers.py`,
   `properties/hosted_core.py`, `bridges/collaboration/bridge_processes.py` and
   `deploy/hosted/controller/tests/fake_cluster.py`, among others. Before a
   file is deleted, check that no checker imports from it.

## Phase 0: measure and build the tools

Built in `scripts/test_suite/`, with tests in
`core/tests/test_test_suite_tools.py`. None of the output is committed: it
goes to `build/test-suite/`.

- **`just test-baseline`** runs both suites once under coverage with
  per-test contexts (`pytest-cov`, `--cov-context=test`) and JUnit timings.
  It takes noticeably longer than `just test`.
- **`just test-inventory`** (`inventory.py`) writes one row per file in
  `files.csv`, and a total for each area in `areas.csv` and `summary.md`:
  - lines and test count;
  - tests that reach the database (their fixtures include `postgres_url`);
  - Hypothesis tests and property tags;
  - uses of mocks and `monkeypatch`;
  - seconds, and product lines that no other file's tests run (from the
    baseline run, if there is one);
  - failures in the last N failed PR CI runs on main (`--ci-runs N`);
  - which test files import it, and whether a property checker does (gate
    6).

  The areas follow the phase table below (`CORE_AREAS` in the script).
- **`just mutation-parity`** (`mutation_parity.py`) mutates product modules
  and runs each mutant against two selections: `--old`, and either `--new`
  or the old one minus `--drop`:
  - It exits 1 on any mutant that the old selection kills and the new one
    does not.
  - Each mutant runs only the tests that coverage shows reach its lines.
  - A mutant is loaded at import time by a pytest plugin, so nothing in the
    tree is edited and several mutants run at once.
  - Where Hypothesis is installed, a kill must hold under every seed in
    `--seeds` (gate 2).
  - The operators are in `mutants.py`. They leave alone what is not behaviour:
    annotations, logging calls, docstrings and `@dataclass` arguments.
  - `--coverage build/test-suite/core.coverage` reuses the baseline's
    coverage in place of a run per selection. With `--drop` and no
    `--module`, the modules are every product file a dropped test reaches.
    `--skip-unaffected` does not run mutants whose covering tests are the
    same in both selections, so only mutants on lines a dropped test reaches
    run.
  - A test that runs longer than `--test-timeout` (60 seconds) under a mutant
    fails, which counts as a kill. A whole run past `--timeout` is
    interrupted as a process group, so pytest tears down the database
    container it started.
  - Results are saved as each mutant finishes (`rows.jsonl`), and `--resume`
    carries on from them.
  - `--matrix` records which test kills which mutant, for the old selection,
    and reports the tests that a greedy cover of every killed mutant does not
    need.

  The tool was checked by planting bugs in the runner. One counted a survivor
  as killed, another skipped the check for mutants no test runs. Each made
  the tests fail.

Speed: a pilot on `delivery/addressing.py` took about six seconds per mutant
per selection at four jobs. The largest modules have several hundred mutants,
so a parity run for one module can take up to an hour.

Mutation scores are measured when an area's phase starts, not for the whole
suite up front: that would mean running every mutant of every module.

A parity run can take hours. Run it under `caffeinate -i` on a Mac: one left
to idle sleep overnight got almost nothing done.

**The kill matrix does not pay for a whole area.** It runs every covering
test for each mutant, without stopping at the first failure. For
delivery-bus that came to 2,410 mutants and about 161,000 test runs. On one
laptop it would have taken about a day, so it was stopped. Use the matrix
for one module at a time, if at all. The way to choose deletions is
targeted parity: read the tests for repeated claims, then check the chosen
set with `--drop --coverage --skip-unaffected`. That runs only the mutants
the deletion could change, and stops at the first failing test.

## Phases

One area at a time, in order of how much the existing checkers already cover.
Each phase is one PR or more, one per sub-area if it is large.

| # | Area | What replaces the unit tests | Notes |
| --- | --- | --- | --- |
| 1 | `delivery/`, `transport/`, `messages/`, the message and cursor stores | Delivery machine, Quint delivery model, addressing oracle | Well covered. Proves the steps before the big areas |
| 2 | Hosted boxes: `gateway/test_hosted_*`, `gateway/test_cloud_controller*`, `visibility/test_hosted_*`, `visibility/test_box_*`, `db/stores/test_hosted_*`, `accounts/test_organization_purge.py`, and `deploy/hosted/controller/tests/` | The hosted claim, fence, deletion, migration, update, cluster and rollout machines, and the `hosted_bind` model | The system lane and migration end-to-end run only nightly, so they do not replace PR tests (gate 3) |
| 3 | Ownership, leases, presence (`management/`, ownership tests in `bridges/collaboration`) | Ownership, takeover and lease/presence machines, ownership models | Mostly mock-driven race tests |
| 4 | `bridges/collaboration` | Bridge machine, bridge format properties, and one adapter contract test run against all five platforms | The largest area. Each platform's tests repeat the same cases |
| 5 | `bridges/agent` | Agent surface and controller stream machines, the MCP tool surface test | |
| 6 | `gateway` (everything not in phase 2) | HTTP surface fuzzing, tenancy properties, a table-driven role matrix, fast-lane scenarios for user flows | Per-route authorization and tenant checks repeat across many files |
| 7 | `connections` | Broker, refresh and revocation machines | |
| 8 | `visibility`, `telemetry`, `observability`, `session_activity`, `accounts`, `retention`, and the rest | Case by case. New catalog entries where there is a real promise to check, the erasure machine for retention | |
| 9 | Top-level files, including `test_config_*` | Merged into table-driven or `@given` tests | |

## Phase 1: delivery and the bus (done)

The property checkers this phase was meant to lean on (the delivery machine
and the Quint delivery model) are not merged yet, so phase 1 removed only
tests that the remaining unit and journey tests already cover. The delivery
machine's share comes later, as a follow-up.

- **How the tests were chosen.** Three reviewers read the area's tests for
  claims made twice, and proposed 34 deletions and a few merges. One proposal
  was dropped on review: the two tests looked alike but reach the gate by
  different code paths. Where a dropped test made one assertion the kept test
  lacked, the assertion was moved into the kept test first.
- **What went.** Most of the deletions are of three kinds:
  - A second block of tests in `transport/test_content.py` that repeated
    earlier ones with weaker substring checks.
  - Store tests in `db/stores/test_message_store.py` repeated by the
    transport.
  - Rule-level tests in `delivery/test_conversation.py` whose scenario a
    journey test runs end to end without checking a reason string.

  Four greeting tests and four "nothing stored" arrival tests became two
  parametrized tests.
- **The parity check.** It ran over the whole core suite with the 33
  deletions dropped, and the modules picked from what the dropped tests
  reach: 80 modules and 8,641 mutants. 3,226 of those mutants are on lines a
  dropped test runs, and the dropped tests kill 1,050 of them. The remaining
  tests kill all 1,050, so there were no parity failures.
- **What it bought.** 35 fewer tests (899 to 864) and 398 fewer lines in the
  area. The dropped tests took 2.9 seconds of the area's 129, so CI time
  barely moves.

The area was already in good shape. Its tests are mostly organised one claim
to a file, written against real Postgres through the routing harness. Most
files with no unique coverage turned out to be focused checks of one claim
each (exact wording, failure isolation, a structural invariant), not
repeats. Expect the larger gains in phases where tests repeat one another
across files, and where the time is: the gateway, and the collaboration
bridges' per-platform files.

## Phase 2: hosted boxes (done)

Like phase 1, this phase removed only tests the remaining tests already
cover; the hosted machines' share is a follow-up. It covered core's hosted
tests and the box controller's own suite
(`deploy/hosted/controller/tests/`), checked as two projects.

- **How the tests were chosen.** Four reviewers read the area (core's gateway
  files, core's other hosted files, and the controller in two halves) and
  proposed 54 deletions, merges and folds. One merge was not made, because it
  meant rewriting a table of eight cases to save one test.
- **Tests that could not fail.** The sweep moved out of the controller's poll
  some time ago, but 17 tests in `gateway/test_hosted_controller.py` still
  read the machine list without sweeping. Each asserted that a machine was
  left alone, which held whatever the timeout, retention and idle rules did,
  and mutation parity would have called them free to drop. They now run the
  sweep first, as their neighbours do, and all pass. A test that passes
  without running the code it names is worse than no test. Look for this
  shape in later phases: an "is left alone" assertion on a read that never
  calls the code making the decision.
- **The parity check.** Run from the whole suite with the candidates dropped:
  - In core, 11,817 mutants, of which the dropped tests kill 773. The
    remaining tests kill 771.
  - In the controller (without `test_migration_copy.py`, which needs Linux),
    4,407 mutants, of which the dropped tests kill 836. The remaining tests
    kill 834.

  Each of the four mutants the remaining tests miss named a test the
  reviewers had wrongly paired, and those four tests stay:
  - the per-workspace limit called directly, for `serving or 0`;
  - the pure low-severity check, since the sweep reads `None` as `"none"`;
  - the pool-and-bind build flag;
  - the shared-snapshot refusal.

  Two `__name__ == "__main__"` mutants came back as errors and are not
  counted: they run the module's entry point at import.
- **What went.** The repeats sat in a few places:
  - The box cluster gate was tested on its own and again in the route walk.
  - `visibility/test_hosted_access_boxes.py` repeated two scenarios from
    `test_hosted_access.py`.
  - `Workers` tests repeated `RegistrationCodes` scenarios with weaker
    checks.
  - "The scaler is unchanged without hook X" stubs repeated the scaler's own
    tests.
  - A few tests checked weaker copies of a scenario another test also ran.

  Near-identical tests became parametrized cases. Where a dropped test made
  an assertion the kept test lacked, the assertion was moved into the kept
  test first.
- **What it bought.** 46 fewer tests (24 in core's changed files, 22 in the
  controller) and about 470 fewer lines. The removed tests took about 6
  seconds of the area's 247. Two cases of the route walk, the slowest file
  here, account for most of that.

## Phase 3: ownership, leases and presence (done)

Again without the property checkers. The area is small: 10 files and 5,512
lines, almost all of them race and hand-over tests that run two processes
against real Postgres.

- **How the tests were chosen.** One reviewer proposed 7 deletions and 2
  folds:
  - two copies of reply tests in `TestV1Machines`;
  - "posted, answered or told once" checks that a longer hand-over test
    already makes with both processes up;
  - a hash-split check and a lease-lapse take-over that a neighbouring test
    already holds.
- **The parity check.** 12,568 mutants. The dropped tests kill 871, and the
  remaining tests kill 868. The three missed mutants are all at one step: a
  post the read-back hands on again is marked handled. They were the
  planned fold. The handled-once count moved into the kept read-back test,
  and a targeted run shows that test kills all three. The run took about 4
  hours, longer than phase 2's: every mutant a dropped test kills reruns
  the remaining tests that reach it, and here each one starts two
  processes.
- **A test that could not fail.**
  `test_an_unbound_agent_is_the_registrys_as_before` checked an empty
  registry, so it held whatever the registry did with an unbound agent. It
  now opens a direct connection and checks that the agent reads as live and
  counted while unbound. A targeted run shows it kills the mutants on that
  path.
- **What it bought.** 9 fewer tests and 153 fewer lines. The removed tests
  took about 7 seconds of the area's 67. Most of the area's cost is
  multi-process boots and fixed sleeps, which this kind of cleanup does not
  touch.

## Phase 4: the collaboration bridges (done)

The largest area by lines (about 100k in 230 files), reviewed by platform:
Slack, Teams, Discord, Telegram with Mattermost, and the platform-neutral
files in three parts.

- **Where the time was.** Two Slack tests took 120 of the area's 241
  seconds. Each waited out a real rate limit (two 30-second sleeps), because
  it did not patch `asyncio.sleep`. One repeated a faster test, so its one
  extra check moved there. The other is the only test of its path, so it
  stays with the sleep patched out. Slack's files now take about 3 seconds.
  When a file's time is far out of line with its test count, look for a real
  sleep before looking for duplicates.
- **What went.** 120 tests:
  - per-platform interrupt-control tests that repeated the card-press tests
    (the press handling is shared after the action id is parsed);
  - early adapter unit tests that the outbound golden tests now pin byte for
    byte;
  - plain-name display-name tests beside the stronger escaping tests on the
    same send path;
  - a `TestProposals` block in `test_install_claim.py` that repeated the
    claim tests, since a claim proposes first;
  - layers of `test_telegram_adapter.py` that repeated earlier blocks with
    weaker checks.

  Near-identical tests became parametrized cases, and a dropped test's extra
  assertion moved into the kept test first.
- **The parity check.** 19,201 mutants. The dropped tests kill 2,169,
  and the remaining tests kill 2,167. The two missed mutants each named a
  test that had to stay:
  - a notice-button check that only the press-by-position case reaches, now
    one case of a merged test;
  - the admin check on turning a platform on from a member's link, a
    security check the reviewers had paired with the wrong test.

  Targeted runs show both are caught again.
- **Tests that could not fail.** Ten were fixed, each proved by planting the
  bug it guards:
  - assertions inside a loop over elements that might not be drawn;
  - a "nothing updated" check against a fake that records only successes;
  - a test with no assertion at all;
  - a "settled card" test that passed an open card;
  - a team check that read back the value the test had just set;
  - two answer tests whose failures a broad `except Exception` swallowed.
- **What it bought.** 120 fewer tests (5,270 to 5,150), 1,626 fewer lines,
  and about 2 minutes less CI time, almost all of it from the sleeps.

## Phase 5: the agent bridge (done)

Four reviewers covered the area: protocol in two halves, the top-level files
(mostly in-room commands and the bearer middleware), and `operations/`,
`api/` and `mcp/`.

- **What went.** 52 collected tests, 78 test functions:
  - an older block of gap and resume tests in `protocol/test_stream.py`
    that a later class repeats with stronger checks;
  - copy-pasted status tests;
  - `test_connect_to_room_eviction.py` repeating the claim helper's tests
    through `connect_to_room`;
  - display-name escaping tests copied per command, now one parametrized
    test per command;
  - a bearer-middleware file whose tests the tenant-binding tests already
    run.

  One reviewer proposed deleting a public-path allowlist check because a
  pinned set implies it. It stays, as a second guard on a security list.
- **The parity check.** 3,202 mutants on lines a dropped test runs; the
  dropped tests kill 923, and the remaining tests kill 922. The one missed
  mutant was the close when a heartbeat lapses, which a planned fold moved
  into the kept stream test; a targeted run shows it caught again. Merges
  were left out of the parity run, since they keep every case.
- **Tests that could not fail.** Four fixed, each proved by a planted bug:
  - a limit clamp tested with a single row;
  - a rename test that read back the room state it had set, which now reads
    the roster through the core;
  - two refusal checks written as `all(...)` over replies that could be
    empty.
- **Time.** Two waits were cut, about 4 seconds of test time:
  - template tests sat out a 0.2-second poll for a client the fixture never
    starts;
  - a stream test waited out a 1-second timeout.
- **What it bought.** 902 fewer lines. The area is mostly one claim per
  test against real Postgres, so the gain is small, as in phases 1 and 3.

## Phase 6: the gateway (done)

Four reviewers split the area's files, and a fifth looked only at where the
time goes.

- **What went.** 78 test functions (81 collected tests):
  - single-status "a member gets 403" tests that a role-matrix row asserts
    for the same role and route;
  - handler-level template tests that the over-HTTP template tests repeat;
  - per-provider known-agent tests that the table test
    `test_every_stored_known_agent_type_resolves_as_before` replaced;
  - mock cross-workspace tests with real-Postgres twins, folded into the
    twins;
  - a handful of in-file copies, and folds that moved a telemetry, bridge
    or revocation check into the test with the same setup.

  These stay: the room-resource IDOR regression pins, the admin icon and
  display-name tests (stronger than the matrix's status check), the
  every-route admin guard in `test_teams_placements.py`, and the
  hidden-character cases in `test_name_rules.py`, which the route cache made
  cheap enough to keep.
- **The parity check.** 6,056 mutants on lines a dropped test runs; the
  dropped tests kill 2,021, and the remaining tests kill 2,003. Of the 18
  misses:
  - 8 are caught again by the planned folds;
  - 9 were not real. Planted by hand, each is caught by the over-HTTP
    template tests or the role matrix. The parity tool selects tests by
    per-test coverage, and code a test reaches through the in-process HTTP
    client is not attributed to it, so such a test is never run against
    the mutant. The error only ever keeps a test, never drops one;
  - 1 (the template size limit) did not repeat on a targeted re-run.
- **A weak spot fixed.** The check that a box never wakes for a workspace
  its owner left had no positive control; it now first shows the box waking
  while the owner is a member, and fails when the membership check is
  removed.
- **Time.** 83% of a role-matrix test was FastAPI analysing the same 410
  routes again for each fresh app. `role_matrix/route_cache.py` analyses
  each router once per process while `build_gateway` runs, and gives every
  app its own copy of each route, bound to that app. A guard test compares a
  cached build with an uncached one route by route, and each way of
  breaking the cache that was tried makes a guard test fail. Passwords are
  hashed at bcrypt cost 4 in every core test (a fixture in
  `core/tests/conftest.py`), and one test pins production's cost of 12.
  The role matrix went from 690 to 208 seconds of test time and the
  login-limit tests from 62 to 7.
- **What it bought.** About 220 seconds less summed test time over the
  area (1,777 to about 1,558, with Postgres start-up per worker now the
  larger share), and 804 fewer lines.
- **Failing before this phase.** `test_free_beta_seen.py` and
  `test_hosted_network_threat.py` each have a test that fails on the
  branch's base as well, and `test_authkit_sign_in.py` has a flaky test
  (about one run in five, also on the base). They are left for their own
  fix.

## Phase 7: connections (done)

Two reviewers covered the area: the broker, registry, app and per-service
files, and the loaders, adapters, OAuth clients and sign-in flows.

- **What went.** 37 collected tests (986 to 949):
  - an older block of identity-result tests in
    `adapters/test_mcp_identity.py` that `test_mcp_identity_failure_reasons`
    repeats with the exact reason, the message and the log checks;
  - weaker copies of the pass-through warning tests in `test_broker.py`,
    and the gate-on cases of the workspace-switch test, which the
    off-by-default test ends with;
  - Asana identity tests repeating the Sentry ones;
  - generic static and dynamic client tests in `test_registry.py` that the
    per-vendor tests repeat.

  Per-vendor registry tests became two parametrized tests and nine "the
  skill keeps safe defaults" tests became one, with every case kept.
- **The parity check.** 3,175 mutants on lines a dropped test runs; the
  dropped tests kill 1,095, and the remaining tests kill all 1,095.
- **Time.** Nothing waited out a sleep or timeout; the area's time is
  Postgres set-up per test, spread evenly.
- **What it bought.** 353 fewer lines and a few seconds. The area was
  mostly one claim per test already.

## Phase 8: the rest (done)

The areas left after phases 1 to 7, apart from the top-level files and
config (phase 9): `db`, `management`, `telemetry`, `observability`,
`visibility`, `session_activity`, `accounts`, `retention`, `clients`,
`decision`, `operator_commands`, `trust`, `bridges/resource`, `providers`,
`sessions` and `provisioning`. Five reviewers split them, and a sixth looked
only at where the time goes. The tooling files (the e2e and integration
harnesses, the conftest pins, the benchmarks and this plan's own tool tests)
were left out of the review.

- **What went.** 66 test functions:
  - `observability/test_hosted_metrics_v1.py` had copied about half of
    `test_hosted_metrics.py`, sometimes with weaker checks;
  - single-path activity tests in `telemetry/test_snapshot.py` that the
    later "four paths agree" class covers;
  - mock tests of the bridge store's tenant isolation with real-Postgres
    twins, and model-level "same value in two tenants" tests that the
    per-store tenant tests make stronger;
  - single-case refusal tests beside the parametrized door table in
    `management/test_hosted_block_refusals.py`;
  - refusals the role matrix asserts for the same role and route, and
    route-over-service repeats in `session_activity`;
  - a handful of folds and merges, each keeping every case.
- **The parity check.** 4,872 mutants on lines a dropped test runs; the
  dropped tests kill 1,555, and the remaining tests kill 1,539. Of the 16
  misses:
  - 10 were tool errors: the baseline coverage still names tests that
    phase 5 deleted, so pytest was handed ids that no longer exist. Planted
    by hand, the kept tests kill all 10;
  - 1 was the in-process HTTP limit from phase 6; planted by hand, 13 kept
    tests catch it;
  - 2 are caught again by a fold;
  - 3 put two tests back. `AgentStore.get_by_api_key_id` (two mutants) has no caller in
    the product, so the dropped test was its only coverage (gate 4); and a
    mock test pins the flush in `merge_connection_config`, which no real
    test can see because the commit flushes anyway. It stays rather than
    being argued away.
- **Time.** The route cache from phase 6 moved to `core/tests/route_cache.py`
  and now also serves the management harness and `test_e2e_surface.py`
  (about 55 seconds to 9 alone). Four files that parsed the whole package
  in every test now parse it once. A decision-client stub server no longer
  holds its teardown for its full 2-second delay, and the template-update
  tests work out the shipped template's revision once per module. Two
  ideas were left: a shorter settle wait in `session_activity` would weaken
  its "nothing else happened" checks, and an earlier watch patch in
  `management/test_controllers_across_processes.py` makes a race that is
  already there show more often.
- **What it bought.** About 1,000 fewer lines. On the same suites, run the
  same way before and after (gateway included, since it shares the
  harnesses), summed test time went from 2,575 to 2,269 seconds and wall
  time from 334 to 250.
- **Leftover containers.** The runs set `TESTCONTAINERS_RYUK_DISABLED`, so a
  run killed part way leaves its Postgres containers behind. After two days
  of parity runs about 30 had piled up and Docker stopped answering for an
  hour. Remove stale ones between long runs.

## Phase 9: top-level files and config (done)

The files directly under `core/tests/switch_core/` and `core/tests/`: the
`test_config_*` files, logging, rooms and room service, schedules, and the
data-migration tests. Three reviewers split them, and a fourth looked only at
where the time goes.

- **What went.** 12 test functions and one whole file
  (`test_logging_context.py`, which `test_request_context.py` and two
  agent-bridge tests repeat), and near-identical tests merged into
  parametrized ones, each keeping every case:
  - per-setting config tests became one table per settings group;
  - room, alias and channel tests that asked the same question with a
    different value;
  - six "this migration only adds" checks became one parametrized test in
    `test_migration_chain.py`, and the operator, OIDC and upstream-merge
    scenarios one test each.
  Collected tests in the touched files went from 820 to 802.
- **The parity check.** 4,894 mutants on lines a dropped test runs; the
  dropped tests kill 495, and the remaining tests kill all 495. The tool
  cannot mutate migration scripts, because Alembic loads them by path rather
  than by import (2,579 "not-loaded" mutants). So no migration test was
  deleted on parity alone: the migration changes are merges, which keep
  every case. `test_migration_upstream_merge.py::test_a_database_at_the_twelfth_merge_runs_ours_after_it`
  stays because the tool cannot check it.
- **A test that could not fail properly.** "Running it twice is a no-op" in
  `test_migration_operator_owns_tenant_zero.py` ran the upgrade once, so the
  second run was never tested. It now stamps back to the revision before the
  migration and upgrades again. A planted bug that only shows on a second
  run (the update turning an owner back into a member) fails this test and
  no other.
- **Time.** The migration tests spent about 83% of their time building an
  empty database up to their starting revision. `core/tests/migration_templates.py`
  does that climb once per revision and process: it upgrades from the
  nearest template already built and keeps the result as a Postgres
  template, so each later test starts with a `CREATE DATABASE ... TEMPLATE`.
  The steps a test checks still run for real. Two tests keep the straight
  upgrade from an empty database, so the order a merge is applied in is
  still covered: `test_migration_parity.py` and
  `test_a_fresh_database_upgrades_to_the_head`. The `postgres_url` fixture
  drops the templates when the session ends, and a run that died first
  leaves them for the next run to drop. Tests whose first step is under test
  now start at the parent revision.
- **What it bought.** About 410 fewer test lines, and a 181-line helper. On
  the touched files, run the same way before and after, summed test time went
  from 444 to 286 seconds and wall time from 63 to 45 on a quiet run. A noisier
  run gave 449 to 392 and 65 to 60.

## Steps for each area

1. Run the inventory for the area and group its tests by claim.
2. Map each claim to an existing property, a new catalog entry and checker, a
   fast-lane scenario, or "stays a unit test".
3. Write the missing checkers first. Prove each one by planting the bug it is
   meant to catch (the `testing` skill, section 5).
4. Run mutation parity on the chosen deletions, from the whole suite:
   `just mutation-parity --coverage build/test-suite/core.coverage
   --skip-unaffected --old core/tests --drop <tests>`. A parity failure puts
   the test it names back, or gets a written reason (gates 1, 2 and 4).
5. Delete or merge the old tests.
6. In the PR, report lines and runtime before and after, mutation score
   before and after, any mutants accepted and why, and the plants table.

Once phase 1 has proven the steps, areas in later phases can be worked in
parallel, each in its own branch.

## Measuring progress

The table below is filled in from the Phase 0 baseline and updated by each
cleanup PR.

Lines and seconds "before" are the baseline above. Mutation scores are
measured when a phase starts.

| Area | Lines before | Lines after | Seconds before | Seconds after | Mutation score before | Mutation score after |
| --- | --- | --- | --- | --- | --- | --- |
| delivery-bus | 20,726 | 20,328 | 129 | about 126 (129 less the dropped tests) | not measured: the kill matrix was stopped | parity: 0 failures over the 1,050 mutants the dropped tests killed |
| hosted | 43,553 | 43,083 | 247 | about 241 (247 less the dropped tests) | not measured | parity: 4 of the 1,609 mutants the dropped tests killed were missed, and the 4 tests that caught them stay; 17 tests that could not fail now run the sweep |
| ownership | 5,512 | 5,359 | 67 | about 60 (67 less the dropped tests) | not measured | parity: 3 of the 871 mutants the dropped tests killed were missed, all caught again by a fold; 1 test that could not fail fixed |
| bridges/collaboration | 100,033 | 98,407 | 241 | about 116 (two real 60-second sleeps patched out) | not measured | parity: 2 of the 2,169 mutants the dropped tests killed were missed, and both are caught again; 10 tests that could not fail fixed |
| bridges/agent | 38,783 | 37,881 | 151 | about 145 (dropped tests and two waits) | not measured | parity: 1 of the 923 mutants the dropped tests killed was missed, caught again by a fold; 4 tests that could not fail fixed |
| gateway | 80,143 | 79,339 | 1,777 | about 1,558 (measured; the route cache and cheap bcrypt) | not measured | parity: 18 of the 2,021 mutants the dropped tests killed were missed; 8 caught again by folds, 9 caught by kept tests the tool does not credit, 1 flaky; 1 weak test fixed |
| connections | 15,230 | 14,877 | 89 | about 86 (89 less the dropped tests) | not measured | parity: 0 failures over the 1,095 mutants the dropped tests killed |
| phase 8 areas (db, management, telemetry and the rest) | 101,247 | about 100,240 | about 808 | measured on the same suites: 2,575 to 2,269 summed, with gateway | not measured | parity: 16 of the 1,555 mutants the dropped tests killed were missed; 11 caught by kept tests when planted, 2 by a fold, 3 put 2 tests back |
| top-level files and config | 49,302 | 48,893 (and a 181-line migration template helper) | 444 (measured on the touched files) | about 286 (the migration template cache) | not measured | parity: 0 failures over the 495 mutants the dropped tests killed; migration scripts can't be mutated, so migration tests were only merged; 1 test that could not fail fixed |

## Wave 2: replacing unit tests with properties and contracts

Wave 1 (#2560) removed ~480 duplicate unit tests (~6,000 lines) and cut CI time
through harness caches without leaning on the property checkers. Now that the
v1 property checkers are on `main` (55 catalog properties, 18 Hypothesis state
machines, plus pure properties) and `work/property-testing-v2` (CHOO-5025,
Phases 1–3) adds steering/approvals, language-agnostic contracts and golden
vectors (`properties/contracts/` + `test_contracts.py`), and domain property
suites (82 catalog properties, 77 checked), Wave 2 replaces redundant unit
tests with those checkers while keeping every gate intact.

### Operational refinements for Wave 2

- **`flaky-kill` becomes a fixed scenario.** Under Gate 2, a state machine at
  the `ci` profile counts as killing a mutant only if every seed in `--seeds`
  kills it. When a mutant is `flaky-kill`, add a concise fixed scenario in
  `test_<name>_machine.py` (or tighten `SHOULD_REACH` / generator weights)
  rather than keeping a large mock-driven unit test.
- **Contract-first deletion.** Where `properties/contracts/*.json` and
  `test_contracts.py` pin an OpenAPI route schema, MCP tool definition, DB
  trigger/NOTIFY DDL, wire shape or golden vector, the check is fast and 100%
  deterministic. Retire redundant hand-written shape and vector unit tests in
  favour of contracts first.
- **Fast-lane replacements use planted-bug parity.** `mutation_parity.py` runs
  Python `pytest` only. When a PR-gating fast-lane scenario
  (`console/tooling-e2e/src/fast/*.ts`) replaces a unit test, prove it by
  planting the bug and confirming the scenario fails (`testing` skill, section
  5), and record the plants table in the PR.
- **Small, reviewable PRs.** Aim for one sub-area (roughly 1,000–5,000 lines
  deleted) per PR rather than a single multi-hundred-file PR.

### Phase W2.0: tooling upgrades and fresh baseline

Before deleting tests in Wave 2, fix the tooling friction seen in Wave 1:

1. **Fresh baseline (`just test-baseline` and `just test-inventory`)** on
   `main` so `core.coverage` includes the v1 property checkers and has no stale
   test IDs from Wave 1 (re-run once after `work/property-testing-v2` merges).
2. **`--always-include` in `scripts/test_suite/mutation_parity.py`** so
   in-process HTTP suites (`test_role_matrix.py`, `test_contracts.py`, or
   selected property files) can be consulted even when per-test coverage misses
   code reached through an in-process ASGI client (the false misses in Wave 1
   phases 6 and 8).
3. **`flaky-kill` triage section in `mutation_parity.py`'s `report.md`**,
   grouping `flaky-kill` parity failures by module and line so they map
   directly to fixed scenarios.
4. **Docker container cleanup in `mutation_parity.py`** so long or interrupted
   parity runs do not leave Postgres containers behind under
   `TESTCONTAINERS_RYUK_DISABLED`.

### Track A (immediate on `main`, v1 checkers) and Track B (after `work/property-testing-v2` merges)

| Phase | Track | Area | Replacing checkers | Why this order |
| --- | --- | --- | --- | --- |
| W2.0 | A | Tooling & baseline | `mutation_parity.py` upgrades, fresh `test-baseline` + `test-inventory` | Needed for accurate parity with property checkers |
| W2.1 | A | Hosted boxes (`core` + `controller`, ~43k lines) | 7 v1 hosted machines (`hosted_claim`, `hosted_cluster`, `hosted_deletion`, `hosted_fence`, `hosted_migration`, `hosted_rollout`, `hosted_update`) + `test_hosted_wake.py` | High leverage on `main` today (`test_box_operator.py` alone is 130 KB); system lane and migration E2E remain nightly-only (Gate 3) |
| W2.2 | A | Delivery, bus, ownership, leases, presence, connections (~41k lines) | v1 `delivery_machine`, `test_addressing_oracle`, `ownership_machine`, `takeover_machine`, `lease_presence_machine`, `broker_machine`, `refresh_machine`, `revocation_machine`, `test_tool_levels`, `test_github_placement` | Retires mock-driven race tests and multi-process duplicates using v1 checkers already on `main` |
| W2.3 | B | Contract & golden-vector sweep (cross-cutting) | v2 Phase 2 `properties/contracts/*` + `test_contracts.py` (`openapi-gateway`, `openapi-agent`, `mcp-tools`, `db-triggers`, `wire-legacy`, `crypto-vectors`, `addressing-vectors`, `bridge-format-vectors`, `session-v1`) | Fastest, 100% deterministic sweep once v2 merges |
| W2.4 | B | `bridges/collaboration` (~121k lines, #1 by lines) | v1 `bridge_machine` + `test_bridge_formats`; v2 `test_bridge_domain` + `bridge-format-vectors`; new shared multi-platform adapter contract suite | Highest line reduction: build one parameterized adapter contract suite across Slack, Teams, Discord, Telegram and Mattermost, keeping only genuinely platform-specific unit tests; multi-actor agentic E2E (#2803) is nightly-only and does not replace PR tests (Gate 3) |
| W2.5 | B (Simon) | `gateway` (~79k lines, #1 by CI time) | v2 `openapi-gateway.json`, `test_auth_crypto_domain`, `test_rooms_domain`; v1 `chats_machine`, `test_admin_privacy`, `test_origin_check`; `role_matrix` + fast-lane scenarios | Highest CI-time reduction; `test_http_surface.py` stays nightly-only and does not replace PR tests |
| W2.6 | B (Simon) | `bridges/agent`, `session_activity`, `retention/accounts`, `rooms/decision` | v1 `agent_surface_machine`, `controller_stream_machine`, `erasure_machine`, `test_org_offboarding`; v2 `test_steering_machine`, `test_session_contract`, `test_retention_domain`, `test_rooms_domain`, `test_decision_domain`, `openapi-agent.json`, `mcp-tools.json` | Covers the remaining areas once v2 Phases 1–3 land |

### Measuring Wave 2 progress

Baseline measured on `main` on 15 December 2026 (with v1 property checkers included): **1,334 files, 503,525 lines, 24,817 tests** (9,460 database tests, 474 files with mocks, 3,615 summed seconds under coverage; `properties` area is 31 files, 4,490 lines, 189 tests, 540 s, 4,273 unique product lines). Across both suites, **300 test files (48,817 lines, 2,146 tests)** now have zero unique product-line coverage.

| Phase | Area | Lines before | Lines after | Tests before | Tests after | Seconds before | Seconds after | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| W2.0 | Tooling & baseline | 503,525 | 503,525 | 24,817 | 24,817 | 3,615 | 3,615 | Done: added `--always-include`, `flaky-kill` triage table, and leaked testcontainer cleanup in `mutation_parity.py`; refreshed baseline and inventory |
| W2.1 (slice 1) | Hosted (`test_hosted_pool_api.py`, `test_hosted_machines.py`) | 45,047 | 44,605 | 2,723 | 2,693 | 230 | ~224 | −30 tests (−442 lines); parity: 340/354 mutants killed deterministically by remaining tests + hosted machines; 7 tests kept (6 for surviving mutants + cross-owner HTTP security pin) |
| W2.1 (slice 2) | Hosted (`test_hosted_machine_store.py`, `test_pool_bind_crash.py`) | 44,605 | 43,820 | 2,693 | 2,638 | ~224 | ~218 | −55 tests (−785 net lines); retired `test_pool_bind_crash.py` (234/236 killed, 1 `stop_after` test moved to `test_reaper.py`) and removed 25 test functions from `test_hosted_machine_store.py` (147/153 killed, 4 tests kept for the 6 surviving mutants) |
| W2.1 (slice 3) | Hosted (`test_hosted_controller.py`, `test_box_operator.py`) | 43,820 | 43,399 | 2,638 | 2,603 | ~218 | ~213 | −35 tests (−421 lines); `test_hosted_controller.py` (52/53 killed across `hosted_controller.py` + `cloud_controllers.py`, 1 test kept for `_box_not_made`) and `test_box_operator.py` (199/204 killed, 5 tests kept); also added stale-nodeid filtering and per-run labelled container cleanup to `mutation_parity.py` |
| W2.2 (part 1) | Delivery-bus, connections (`test_message_store.py`, `test_delivery_cursor_store.py`, `test_broker.py`) | 44,695 | 43,935 | 2,222 | 2,192 | 307 | ~299 | −30 net tests (−760 net lines); trimmed `test_message_store.py` to `TestRoomsPast` (`types=` filter + 40k-room bind-parameter pin), retired `test_delivery_cursor_store.py` (1 `flaky-kill` at `delivery_cursor_store.py:119` turned into a fixed scenario in `test_delivery_machine.py`, verified 1/1 across all 3 seeds), and removed 4 tests from `test_broker.py` (222/237 killed; kept tests for surviving mutants plus mid-issue revocation, unknown-slug 404, read-level permissions, and deleted-agent orphan revocation) |
| W2.2 (part 2) | Pure-Python property-backed suites (`test_addressing.py`, `gateway/test_origin_check.py`, `connections/adapters/test_github_placement.py`, `bridges/collaboration/test_discord_chunking.py`) | 2,261 | 1,134 | 290 | 145 | 4.0 | ~1.5 | −145 unit tests (−1,127 unit lines; +271 property lines); backed by `test_addressing_oracle.py` (70/73 killed, 2 tests kept for `:124` and `:215`), strengthened `properties/test_origin_check.py` (80/84 killed; added safe-method, cookieless/bearer, sign-in pass/refusal, Console rule-3, empty-allowed forged-`Host`, and malformed extra-origin properties; kept `test_start_up_fails_with_no_origins`, 2 config/loopback tests, and logging/wiring/security pins), strengthened `properties/test_github_placement.py` (45/51 killed; added exact `reason` and `fix_url` assertions; kept 2 tests for legacy choices `:88–97` and `:152`), and strengthened `properties/test_bridge_formats.py` (125/163 killed; added reopened `marker + info` property and indented/nested/trailing-whitespace fence generation; kept exact-boundary tests, `@pytest.mark.timeout(10)` loop pins, and `split_fenced_code` tests) |
| W2.2 (part 3) | Authz & Slack format properties (`test_authz.py`, `bridges/collaboration/test_slack_adapter.py`) | 2,559 | 2,115 | 173 | 120 | 126 | ~125 | −53 unit tests (−444 unit lines; +191 property lines); retired `test_authz.py` completely (72/72 mutants killed deterministically on `authz.py` by strengthened `properties/test_admin_privacy.py`) and removed 5 duplicate Slack text-translation tests from `test_slack_adapter.py` after adding prefix-collision (`bob` vs `bob.smith`) and sentence-ending (`...`, `-`, `_`) coverage to `properties/test_bridge_formats.py` |
| W2.3 | Contract & golden-vector sweep (`test_keys.py`, `transport/test_content.py`, `clients/test_mentions.py`) | 552 | 448 | 74 | 59 | 0.15 | ~0.12 | −15 unit tests (−104 unit lines; +3 property lines); backed by `properties/contracts/` (`crypto-vectors.json`, `wire-legacy.json`, `addressing-vectors.json` via `test_contracts.py`) and `properties/test_auth_crypto_domain.py` (added `is_current` assertions); kept all fail-loud parsing/error tests, XSS/HTML sanitization security pins, and token/inline-code mention tests |
| W2.4a | Collaboration bridge core & store (`test_bridge_message_map_store.py`, `test_bridge_ownership.py`, `test_bridge_inbound_once.py`) | 1,625 | 1,420 | 41 | 33 | ~18 | ~15 | −8 unit tests (−205 unit lines; +14 property lines); refreshed Track B baseline on `main` (1,363 files, 515,406 lines, 24,808 tests, 2,888s); backed by `properties/test_bridge_domain.py` (16/16 mutants killed on `bridge_message_map_store.py`, kept stale-claim and `TestCardAnswer`) and strengthened `properties/bridge_machine.py` (added `ExternalUser` uniqueness check per platform user in `_check`; 27/28 mutants killed on `workspace_consumer.py`; kept retry-delay, crash-before-cursor, approval-card dedup, `TestAlreadyHandedIn`, and read-back/`LOUD_CHAT` tests) |
| W2.4b | Shared `PlatformAdapter` contract suite (`test_slack_adapter.py`, `test_discord_adapter.py`, `test_teams_adapter.py`, `test_telegram_adapter.py`, `test_google_chat_adapter.py`) | 10,533 | 10,025 (plus 1,114-line shared `test_adapter_contract.py`) | 538 | 512 (plus 34 contract cases) | ~125 | ~125 | −26 duplicated per-adapter unit tests (−508 unit lines); introduced `test_adapter_contract.py` parameterized across Slack, Discord, Teams, Telegram, and Google Chat (inbound bridging, reply `root_id`/top-level `None`, `self_mention_token`, bang-command routing, own-bot drop, duplicate message-ID dedupe, Hypothesis plain-text translation roundtrip); proved against 4 planted bugs; parity: 193/193 mutants killed across all 5 adapter modules (`0` parity failures) |
| W2.4c | Extended `PlatformAdapter` contract suite to Matrix, Rocket.Chat, Zulip, and Signal (`test_matrix_inbound.py`, `test_rocketchat_inbound.py`, `test_zulip_adapter.py`, `test_signal_adapter.py`) | 3,354 | 3,188 (contract suite now 9 adapters / 58 cases in 0.6 s) | 208 | 193 (plus 24 new contract cases) | ~1.1 | ~1.0 | −15 duplicated per-adapter unit tests (−166 unit lines); extended `test_adapter_contract.py` to 9 of 12 `PlatformAdapter`s (adding Matrix, Rocket.Chat, Zulip, and Signal, plus `sender_is_app is False` and `cmd.sender_name` checks across all 9); proved against 4 planted bugs; parity: 219/219 mutants killed across all 4 adapter modules (`0` parity failures) |
| W2.4d | Zero-unique collaboration sweep (`test_slack_outbound_escaping.py`) | 106 | 0 (+69 property lines in `properties/test_bridge_formats.py`) | 10 | 0 (+1 property test) | 0.02 | 0 | Retired `test_slack_outbound_escaping.py` completely after strengthening `properties/test_bridge_formats.py` (`<!subteam^...>`, `<!channel>`, `<!here|here>`, `&` query-param URLs, `@opsbot` agent-group mentions, `escape_label_for_body` roundtrip oracle, `render_app_mention`); parity: 21/21 mutants killed on `slack/adapter.py` + `slack/mrkdwn.py` (`0` parity failures); audited remaining zero-unique files and kept security/doc-sync/logging pins (`test_connection_config_errors.py`, `test_*_distributed_app.py`, `test_teams_graph_escaping.py`, `test_collaboration_cooldown.py`, `test_directory_search_capability.py`, `test_session_provider_labels.py`) |
| W2.4e | Extended `PlatformAdapter` contract suite to Webex and WhatsApp (`test_webex_adapter.py`, `test_whatsapp_adapter.py`) | 3,802 | 3,727 (contract suite now 11 of 12 adapters / 70 cases in 0.7 s) | 150 | 144 (plus 12 new contract cases) | ~1.5 | ~1.5 | −6 duplicated per-adapter unit tests (−75 unit lines); extended `test_adapter_contract.py` to 11 of 12 `PlatformAdapter`s (all except Mattermost, which is covered by `bridge_machine.py`); proved against 2 planted bugs; parity: 128/128 mutants killed across `webex/adapter.py` and `whatsapp/adapter.py` (`0` parity failures) |
| W2.5a | CI-time sleep fixes + `org_lifecycle_machine` (`test_slack_adapter.py`, `test_lifecycle_start_guards.py`, `test_skill_import.py`, `test_organization_users_routes.py`, `test_organization_routes.py`, `test_tenant_api_routes.py`) | 7,029 | 6,625 (plus `org_lifecycle_machine.py` + `test_org_lifecycle_machine.py`) | 236 | 220 (plus 3 property tests) | ~195 | ~50 | Cut ~145s of unintended real waits (`test_slack_adapter.py` 120.1s → 0.28s, `test_lifecycle_start_guards.py` 20.1s → 0.06s, `test_skill_import.py` 5.0s → 0.02s + fixed 1-worker executor self-deadlock); added `org_lifecycle_machine` (`accounts.org-admin-and-membership-lifecycle`, `accounts.invitation-single-use-and-bound`), proved against 3 planted bugs; retired 16 covered unit tests (−404 unit lines); parity: 33/33 mutants killed deterministically across `organizations.py`, `organization_workspaces.py`, and `tenants.py` (`0` parity failures) |
| W2.6a | `session_activity_machine` (`session_activity/test_publisher.py`) | 2,087 | 1,973 (plus `session_activity_machine.py` + `test_session_activity_machine.py`) | 82 | 77 (plus 2 property tests) | ~61 | ~60 | Added `session_activity_machine` (`session.activity-publisher-lifecycle`, all 8/8 `SHOULD_REACH` targets hit); retired 5 covered unit tests (−114 unit lines); parity: 78/78 mutants killed deterministically on `session_activity/publisher.py` (`0` parity failures) |
| W2.4f | Shared `remove_publication` card-removal contract suite (`test_*_card_removal.py` across Slack, Teams, Telegram, Mattermost, Discord) | 980 | 316 (plus 565-line `test_card_removal_contract.py`) | 60 | 17 (plus 42 contract cases in 0.21 s) | ~0.5 | ~0.2 | Retired `test_slack_card_removal.py` and `test_mattermost_card_removal.py` completely and removed 24 duplicated tests from Teams, Telegram, and Discord (−664 unit lines, −98 net lines); parity: 79/79 mutants killed deterministically across all 5 adapter modules (`0` parity failures) |
| W2.4g | Shared interrupt-control contract suite (`test_*_interrupt_control.py` across Discord, Teams, Telegram, Mattermost) | 1,609 | 1,239 (plus 379-line `test_interrupt_control_contract.py`) | 84 | 49 (plus 36 contract cases in 0.18 s) | ~0.4 | ~0.3 | Introduced `test_interrupt_control_contract.py` parameterized across Discord, Teams, Telegram, and Mattermost (running/queued stop control, `interrupt_turn_id=None`, finished turn, unwired handler, queued note presence/omission, redraw removal and repointing); retired 35 duplicated unit tests (−370 unit lines); parity: 172/172 mutants killed deterministically across all 4 adapter modules (`0` parity failures) |
| W2.4h | Shared UI-card settle & admin-notice update contract suite (`test_*_ui_cards.py` across Slack, Discord, Teams, Telegram, Mattermost) | 2,735 | 2,471 (plus 525-line `test_ui_cards_contract.py`) | 101 | 89 (plus 12 contract cases in 0.14 s) | ~0.5 | ~0.4 | Introduced `test_ui_cards_contract.py` parameterized across Slack, Discord, Telegram, and Mattermost (`settle_card_press`: removes action buttons, preserves links, appends escaped chooser line) and Slack, Discord, and Teams (`update_admin_card`: ended notice removes buttons, new state redraws buttons and expiry, refused update logs warning without raising); retired 12 duplicated unit tests (−264 unit lines); parity: 162/162 mutants killed deterministically across all 5 adapter modules (`0` parity failures; 4 stale-nodeid errors verified directly with fresh coverage) |
| W2.4i–W2.4p | Eight additional collaboration contract suites (`card_buttons`, `activity_view`, `link_prompts`, `channel_rename`, `distributed_app_docs`, `admin_cards`, `platform_takebacks`, `mention_only`) | — | +2,590 contract lines / −2,225 unit lines across 26 platform files | — | 12 collaboration contract suites total | — | — | Landed in #2875 (rolling up #2881, #2882); replaced duplicated per-platform unit files across Slack, Discord, Teams, Telegram, and Mattermost with shared parameterized contracts under deterministic mutation parity |
| W2.6b | Extended `session_activity_machine` (`session_activity/test_publisher.py`) | — | +120 / −92 lines | — | — | — | — | Landed in #2875 (#2882); extended `session_activity_machine` with steered marks, awaiting states, and lookups, and tightened assertions |
| CI-time wins (#2886) & PR test selection | `role_matrix/test_role_matrix.py`, `role_matrix/test_flags_match_routes.py`, `test_ownership.py`, `test_publisher.py`, `test_membership_signals.py`, `scripts/test_suite/select_tests.py` | — | +1,400 / −230 lines (tooling + harness) | — | — | ~160+ | pending fresh baseline | Landed in #2875 (#2886); reused module-scoped gateway + read-only GET world in `role_matrix` and `test_flags_match_routes`, cut ~28s of fixed `asyncio.sleep` waits, and wired coverage-backed PR test selection (`select_tests.py`) in dry-run mode in `.github/workflows/pr-ci.yml` backed by a nightly `core-coverage-map` job in `.github/workflows/properties-scheduled.yml` |
| Skills rewrite (#2831) | `skills` (`test_skill_tools.py`, `test_skills_routes.py`, `test_skill_import.py` → `skills_machine.py` + 5 property files) | — | −1,456 unit lines / +6,153 property, harness & product-fix lines | — | +7 catalog properties (`skills.yaml`) | — | pending fresh baseline | CHOO-5081: rewrote skills unit tests as property suites and a Hypothesis state machine (`skills_machine.py`), and fixed bugs uncovered during the rewrite |

## Stock-take & next steps (21 December 2026)

### Where we stand

- **Property & contract coverage is strong:** `properties/catalog/` now holds **92 properties across 25 domains** (**79 `checked`**, 12 `proposed`, 1 `retired`). `core/tests/switch_core/properties/` has **48 test files** (11.4k lines; 26.8k lines including machine modules), and `bridges/collaboration/` has **12 shared contract suites**.
- **Suite volume is still growing net-positive:** From 1,220 files / ~455k lines (6 Dec) → 1,363 files / ~515.4k lines (17 Dec, 24,808 tests) → **1,421 `test_*.py` files / 548,054 lines / 26,100 tests** (10,097 DB tests, **6,810 summed seconds** under coverage across 6 workers) measured on 21 Dec (+32.6k lines in four days, driven by new feature areas such as `plugins`, `agent_secrets`, `hosted` updates, `gateway`, and `collaboration`, plus +3.3k lines in `properties/`).
- **Line-by-line unit deletion alone will not win the CI-time battle:** Mutation-parity slices raise test value and maintainability, but most collaboration/unit slices save `< 1s` each. On the fresh 21 Dec baseline (post-#2886), `gateway` and `properties` together account for **50% of total backend test time**:
  1. `gateway` (**1,723s**, 25.3% of suite, 94.6k lines): `test_role_matrix.py` (147s), `test_service_flows.py` (119s), `test_chats_routes.py` (90s), `test_hosted_update_now.py` (82s), `test_tenant_api_routes.py` (61s), `test_organization_routes.py` (56s), `test_flags_match_routes.py` (55s).
  2. `properties` (**1,679s**, 24.7% of suite, 48 files / 331 tests): `test_broker.py` (142s), `test_hosted_update_machine.py` (141s), `test_org_lifecycle_machine.py` (129s), `test_skills_machine.py` (126s), `test_bridge_machine.py` (117s), `test_hosted_cluster_machine.py` (100s), `test_chats.py` (94s), `test_revocation.py` (78s), `test_session_activity_machine.py` (63s).
  3. `hosted` (**506s**), `management` (**480s**: `test_agent_operations.py` 86s), `top-level` + `tooling` (**560s** combined: `test_test_suite_tools.py` 85s with 0 unique product lines).
  4. `connections` (**269s**: `test_broker.py` 104s, `test_loader.py` 66s), `bridges/agent` (**247s**), `delivery-bus` (**247s**), `bridges/collaboration` (**242s**, 122.4k lines), `session_activity` (**144s**: `test_publisher.py` 66s).

### Next steps (four tracks, ordered by leverage)

#### Track A — Graduate PR test selection (`select_tests.py`) from dry-run to active (highest CI-time lever)

1. Validate `select_tests.py build-map` and `select_tests.py select` locally against recent `main` PRs (measure selection ratio, fallback causes, and verify zero missed failures on historical bug-fix/regression commits).
2. Confirm the nightly `core-coverage-map` job in `.github/workflows/properties-scheduled.yml` builds and caches `coverage-map.json.gz` cleanly, and audit PR dry-run artifacts in `.github/workflows/pr-ci.yml`.
3. Address any under-selection or over-fallback edge cases (e.g., cache key / restore-key behavior, in-process ASGI coverage gaps, `NON_CORE_BACKEND_PATHS` granularity, and `always_properties` runtime budget).
4. Promote PR CI to run selected tests (plus an always-on fast property/contract smoke set), while `push` to `main` and `FULL_SUITE_TRIGGERS` continue to run 100% of `core/tests/`.

#### Track B — Refresh baseline & keep tracking current

1. Re-run `just test-baseline && just test-inventory` on `main` post-#2875/#2886/#2831 so `core.coverage` has no stale nodeids and timings reflect the `role_matrix` and sleep fixes plus the new machines.
2. Keep this document's progress table updated per merged consolidation PR.

#### Track C — Highest-ROI remaining Wave 2 slices (CI time + value)

1. **`gateway` (W2.5, #1 by CI time):** Port the #2886 module-scoped gateway / shared read-only fixture pattern to `test_service_flows.py`, `test_chats_routes.py`, `test_tenant_api_routes.py`, `test_chats_groups.py`, and `test_organization_routes.py`, and retire route/authz unit tests already held by `chats_machine`, `org_lifecycle_machine`, `role_matrix`, `openapi-gateway.json`, and `test_auth_crypto_domain`.
2. **`session_activity`, `bridges/agent`, and `management` (W2.6):** Reduce `session_activity/test_publisher.py` (61s) against `session_activity_machine`; audit `bridges/agent/test_skill_tools.py` against the #2831 skills property suite; audit `management/test_agent_operations.py` (33s) and `test_controller_routes.py` (19s) against `agent_surface_machine`, `controller_stream_machine`, `steering_machine`, and contracts.
3. **Standalone CI-time hotspots:** Profile and trim `test_test_suite_tools.py` (58s) and `test_main_boot.py` (27s).
4. **Stop diminishing-returns sweeps in `bridges/collaboration`:** With 12 contract suites in place, leave genuinely platform-specific protocol/rendering tests alone unless a clear cross-platform contract repeats.

#### Track D — Bound `properties/` PR-CI cost & bend the growth curve

1. **Manage `properties/` PR-CI budget:** Keep `ci` profile `max_examples` and `stateful_step_count` tight on the slowest machines (`test_bridge_machine.py`, `test_broker.py`, `test_chats.py`, `test_revocation.py`) while nightly `properties-scheduled.yml` runs deep exploration.
2. **Close the 12 `proposed` catalog properties:** `auth.rbac-matrix-enforced`, `bus.room-seq-dense`, `rooms.yaml-reconcile-idempotent`, `rooms.schedule-fires-once`, `decision.unavailable-fails-visibly`, 3 in `bridge`, and 4 in `steering`.
3. **Property-first for new features:** Apply the #2831 (skills) pattern to new areas (`plugins`, `agent_secrets`, etc.) so new work adds high-signal properties and state machines instead of large unit-test suites that later need pruning.
