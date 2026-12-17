from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import threading
import uuid
import warnings
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass

import asyncpg
import bcrypt
import pytest
import pytest_asyncio
import requests
from docker.errors import DockerException
from sqlalchemy import insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from testcontainers.core.config import testcontainers_config
from testcontainers.postgres import PostgresContainer

# Importing the models module registers every table on Base.metadata so
# create_all provisions the full schema (rooms, room_groups, FKs, …).
import switch_core.db.models  # noqa: F401
from switch_core import messaging_platforms
from switch_core.bridges.agent import refusals
from switch_core.bridges.agent.operations.agent_management import (
    disable_agent_management,
)
from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
from switch_core.bridges.collaboration.platforms import PLATFORMS
from switch_core.db import encrypted_json
from switch_core.db.base import Base
from switch_core.db.engine import create_session_factory
from switch_core.db.models import TENANT_ZERO_ID, Organization, Tenant
from switch_core.db.runtime_role import grant_runtime_role
from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.gateway import auth
from switch_core.gateway.cloud_controllers import set_cloud_enrollment
from switch_core.keys import Keyring
from switch_core.messages.notify import MessageListener
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store
from switch_core.tenant_context import tenant_scope
from tests.db_buffer import db_buffer_on
from tests.migration_templates import drop_templates
from tests.switch_core.pool_checkouts import PoolCheckouts
from tests.switch_core.statement_counts import StatementCounts

# Production configures this in `main.run()`; every test that touches a
# connection config needs the same, and none needs a particular key.
TEST_KEYRING = Keyring.parse(
    "test:" + "column-encryption-secret" * 2, legacy_secret=None
)
encrypted_json.configure(TEST_KEYRING)

# Production publishes these when `main.run()` registers its adapters. Tests
# that read telemetry or render cards without building a lifecycle need the
# same platforms to exist.
for _platform in PLATFORMS:
    messaging_platforms.register(_platform.adapter.describe(_platform.key))


_REAL_GENSALT = bcrypt.gensalt


@functools.wraps(_REAL_GENSALT)
def _cheap_gensalt(rounds: int = 4, prefix: bytes = b"2b") -> bytes:
    return _REAL_GENSALT(rounds, prefix)


@pytest.fixture(autouse=True)
def _cheap_bcrypt(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """bcrypt at its lowest cost unless a test names one: production's takes a
    few hundred milliseconds a hash. The stand-in hash a sign-in with no
    account compares against is made once a process at whatever cost is in
    force, so it is made again for each test. `test_password_cost.py` pins
    production's cost, through `bcrypt.gensalt.__wrapped__`."""
    monkeypatch.setattr(bcrypt, "gensalt", _cheap_gensalt)
    auth._stand_in_hash.cache_clear()
    yield
    auth._stand_in_hash.cache_clear()


@pytest.fixture(autouse=True)
def _box_cluster_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process's box cluster answer (`box_cluster.set_box_cluster`), on for
    every test, as on a server that runs hosted agents. A test of a server
    without one sets it off itself (`box_cluster_off`)."""
    from switch_core import box_cluster
    from switch_core.visibility import dependencies
    from switch_core.visibility.keyed_id import KeyedIdKey

    monkeypatch.setattr(box_cluster, "_process_on", True)
    # A box cluster needs the keyed-id key to name its boxes, so a server with
    # one always has it (`box_cluster_configured`).
    monkeypatch.setitem(dependencies._process_key, "key", KeyedIdKey(b"t" * 32, "k1"))


@pytest.fixture
def box_cluster_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server with no box cluster configured: hosted agents are off."""
    from switch_core import box_cluster

    monkeypatch.setattr(box_cluster, "_process_on", False)


@pytest.fixture(autouse=True)
def _restore_messaging_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo whatever a test registers. Many register a stub adapter under a real
    platform's key, which would otherwise rename that platform for every test
    that runs after it."""
    monkeypatch.setattr(
        messaging_platforms, "_REGISTERED", dict(messaging_platforms._REGISTERED)
    )


@pytest.fixture(autouse=True)
def _agent_management_off_afterwards() -> Iterator[None]:
    """Installing agent management (`Management.install`, which the
    management harness calls) switches its agent operations and cloud
    enrollment on process-wide, as in production. Switch them off after every
    test, wherever it lives, so a later test in the same worker does not
    reach a management port whose database has gone."""
    yield
    disable_agent_management()
    set_cloud_enrollment(None)


@pytest.fixture(autouse=True)
def _fresh_refusal_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process's controller-credential lockout (`refusals.refusal_guard`)
    counts refusals per address, and every test client is 127.0.0.1: without
    a fresh one, refusals from earlier tests in the worker lock out a later
    test's requests with a 429."""
    monkeypatch.setattr(refusals, "_DEFAULT", None)


@pytest.fixture(autouse=True)
def _controller_token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every deployment sets it, so every `SwitchConfig` a test builds has one."""
    monkeypatch.setenv("CONTROLLER_TOKEN_SECRET", "test-controller-token-secret" * 2)


async def _seed_tenant_zero(conn: AsyncConnection) -> None:
    """Insert the one tenant every scoped row's `tenant_id` default points at.

    Every scoped table's `tenant_id` FK requires a matching `tenants` row, so
    this must run right after the schema exists. It belongs to an
    organization of its own, as the migration gives every existing workspace
    one; the organization reuses the tenant's id.
    """
    await conn.execute(
        insert(Organization.__table__).values(
            id=TENANT_ZERO_ID, slug="default", name="Default"
        )
    )
    await conn.execute(
        insert(Tenant.__table__).values(
            id=TENANT_ZERO_ID,
            slug="default",
            name="Default",
            organization_id=TENANT_ZERO_ID,
        )
    )


# Every table emptied, and every sequence a column owns restarted, in one
# round trip. `DELETE` rather than `TRUNCATE`: a `TRUNCATE` gives every table
# and index a new file whether or not it held a row, about 70 ms over this
# schema, where deleting from tables a test mostly left empty takes a tenth of
# that, and the reset runs before every test. `session_replication_role =
# replica` switches off the foreign keys' triggers and every other trigger,
# so the tables can go in any order and nothing a trigger does on a delete
# runs; it needs the superuser the test container gives. Restarting the owned
# sequences is what `RESTART IDENTITY` did, so a sequence-backed column
# (`messages.seq`) starts where a test that hard-codes an expected value
# needs it to.
_EMPTY_ALL = (
    "DO $$ DECLARE sequence regclass; BEGIN "
    "SET LOCAL session_replication_role = replica; "
    + " ".join(f'DELETE FROM "{table.name}";' for table in Base.metadata.sorted_tables)
    + " FOR sequence IN SELECT s.oid::regclass FROM pg_class s "
    "JOIN pg_depend d ON d.objid = s.oid AND d.deptype IN ('a', 'i') "
    "WHERE s.relkind = 'S' LOOP "
    "EXECUTE format('ALTER SEQUENCE %s RESTART', sequence); END LOOP; END $$"
)


# How long the reset waits for a row lock before giving up.
_EMPTY_LOCK_TIMEOUT = "60s"

_LOCK_NOT_AVAILABLE = "55P03"

# Every other session on this database, for a reset that could not take its
# locks: the ones it ends, or the ones that kept it waiting.
_OTHER_SESSIONS = (
    "SELECT pid, state, now() - xact_start AS in_transaction_for, "
    "left(query, 300) AS last_query "
    "FROM pg_stat_activity "
    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
)

_END_LEFT_IN_TRANSACTION = text(
    f"SELECT *, pg_terminate_backend(pid) FROM ({_OTHER_SESSIONS}) AS other "
    "WHERE state LIKE 'idle in transaction%'"
)


async def _empty(engine: AsyncEngine) -> bool:
    """Empty the database, waiting at most `_EMPTY_LOCK_TIMEOUT` for a row
    lock. Returns whether it got them."""
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"SET LOCAL lock_timeout = '{_EMPTY_LOCK_TIMEOUT}'")
            )
            await conn.execute(text(_EMPTY_ALL))
            await _seed_tenant_zero(conn)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        return False
    return True


async def empty_the_database(engine: AsyncEngine) -> None:
    """Leave the schema in place and take every row out of it, tenant zero apart.

    The state a test wants from `create_all` is an empty database, which
    building the schema from nothing is only one way to reach. Emptying it
    instead is the same starting point for a fraction of the DDL, and it is
    what every per-test fixture here uses.

    A connection is sometimes left in a transaction: when a test's client
    loop (a `TestClient`'s thread, say) stops while a query of its stream is
    in flight, the task is abandoned rather than cancelled, and its
    transaction never ends. Rows it wrote and never committed would hold
    their keys against the next test's, and rows it locked would keep the
    reset waiting. Each test worker has a database of its own and runs one
    test at a time, so a session idle in a transaction while a test is being
    set up belongs to a test that has finished. The reset ends those first,
    with a warning naming them, and fails, naming every session still
    connected, if it then cannot take its locks.
    """
    async with engine.connect() as conn:
        ended = (await conn.execute(_END_LEFT_IN_TRANSACTION)).mappings().all()
    if ended:
        warnings.warn(
            "emptying the database ended sessions an earlier test left in a "
            "transaction:\n" + "\n".join(str(dict(session)) for session in ended),
            stacklevel=2,
        )
    if await _empty(engine):
        return
    async with engine.connect() as conn:
        sessions = (await conn.execute(text(_OTHER_SESSIONS))).mappings().all()
    raise AssertionError(
        "emptying the database could not take its locks. Still connected:\n"
        + "\n".join(str(dict(session)) for session in sessions)
    )


THROWAWAY_DATABASE = "switch_test_throwaway"


def external_test_database(url_text: str, environ: Mapping[str, str]) -> None:
    """Refuses a test database that could be someone's real one."""
    url = make_url(url_text)
    if (
        environ.get("SWITCH_TEST_POSTGRES_THROWAWAY") != "1"
        or url.get_backend_name() != "postgresql"
        or url.host not in {"127.0.0.1", "localhost"}
        or url.database != THROWAWAY_DATABASE
    ):
        raise RuntimeError(
            "SWITCH_TEST_POSTGRES_URL is used only with SWITCH_TEST_POSTGRES_THROWAWAY=1, "
            f"a localhost postgresql URL and the database {THROWAWAY_DATABASE}."
        )


# The advisory lock a run holds on the external throwaway database ("SWTEST").
SOLE_RUN_LOCK = 0x5357_5445_5354


def busy_database(url_text: str) -> str:
    """The database a refusal names: its name, host and port, never the password."""
    url = make_url(url_text)
    return f"{url.database} on {url.host}:{url.port or 5432}"


@contextlib.contextmanager
def sole_run_on(
    url_text: str, environ: Mapping[str, str], key: int = SOLE_RUN_LOCK
) -> Iterator[None]:
    """One test run at a time on the external throwaway database.

    Each test empties the database on the way in, so a second run on the same
    one (another pytest, from any folder or pod, or `-n` workers) wipes the
    first's rows mid-test and collides on its fixed emails: a row a test just
    made is gone, and later tests fail setup with duplicate keys. So a run
    holds a session-level advisory lock there, on a connection of its own,
    for as long as it uses it, and a second run is refused at once, naming
    the database. The lock goes when the run ends or dies, with its
    connection. Only for `SWITCH_TEST_POSTGRES_URL`: CI's workers each get a
    container of their own and never come here.
    """
    if environ.get("PYTEST_XDIST_WORKER"):
        raise RuntimeError(
            f"SWITCH_TEST_POSTGRES_URL is one shared database ({busy_database(url_text)}), "
            "so run without -n."
        )
    dsn = (
        make_url(url_text)
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    held = threading.Event()
    done = threading.Event()
    outcome: dict[str, object] = {}

    async def hold() -> None:
        conn = await asyncpg.connect(dsn, timeout=10)
        try:
            outcome["locked"] = await conn.fetchval(
                "SELECT pg_try_advisory_lock($1)", key
            )
            held.set()
            if outcome["locked"]:
                await asyncio.to_thread(done.wait)
        finally:
            await conn.close()

    def run() -> None:
        try:
            asyncio.run(hold())
        except BaseException as exc:  # noqa: BLE001 -- handed to the caller
            outcome["error"] = exc
            held.set()

    # Its own thread and loop: the lock has to outlive every per-test loop.
    thread = threading.Thread(target=run, name="sole-test-run", daemon=True)
    thread.start()
    held.wait()
    try:
        if "error" in outcome:
            # Only the error's kind: a driver's message could carry the URL.
            raise RuntimeError(
                f"Couldn't lock {busy_database(url_text)} for this run "
                f"({type(outcome['error']).__name__})."
            ) from None
        if not outcome.get("locked"):
            raise RuntimeError(
                f"Another test run is using {busy_database(url_text)}. Runs on "
                "SWITCH_TEST_POSTGRES_URL share one database, so run them one at a time."
            )
        yield
    finally:
        done.set()
        thread.join(timeout=10)


def pytest_configure(config: pytest.Config) -> None:
    """`-n` on the shared test database is refused before any worker starts:
    the workers would all use one database (see `sole_run_on`). CI's `-n`
    runs set no URL, and each worker there gets a container of its own."""
    external = os.environ.get("SWITCH_TEST_POSTGRES_URL")
    if external and getattr(config.option, "numprocesses", None):
        raise pytest.UsageError(
            f"SWITCH_TEST_POSTGRES_URL is one shared database ({busy_database(external)}), "
            "so run without -n."
        )


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """A throwaway PostgreSQL instance for the whole test session.

    Store tests run against real Postgres (not SQLite/mocks) so behaviours like
    `ON DELETE SET NULL` and check constraints are exercised for real.

    Durability is off. The container is deleted when the session ends, so a
    crash has nothing to recover to and every fsync it would perform is work
    thrown away — which matters here because the per-test reset is almost
    entirely write traffic. Nothing about the behaviour under test changes:
    these settings govern what survives a crash, not what a transaction sees.
    """
    # A runner with no Docker socket (the gVisor integration box) points this at
    # its own throwaway Postgres instead. Every test truncates and reseeds it, so
    # it is refused unless all three hold: the explicit throwaway flag, a local
    # host, and the fixed throwaway database name. Refused before connecting.
    external = os.environ.get("SWITCH_TEST_POSTGRES_URL")
    if external:
        external_test_database(external, os.environ)
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(sole_run_on(external, os.environ))
            except RuntimeError as refused:
                # The whole run stops here, once, with only the message: a
                # raised error would be reported per test, with the URL's
                # password among the arguments pytest prints.
                pytest.exit(str(refused), returncode=3)
            try:
                yield external
            finally:
                asyncio.run(drop_templates(external))
        return
    container = PostgresContainer("postgres:16-alpine").with_command(
        "postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off"
    )
    if parity_run := os.environ.get("SWITCH_TESTCONTAINER_RUN_ID"):
        container = container.with_kwargs(labels={"switch.parity_run": parity_run})
    # start() inside the try: a readiness wait that times out on a busy runner
    # leaves a created container behind, and Ryuk may be off (Podman).
    try:
        container.start()
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield (
            f"postgresql+asyncpg://{container.username}:{container.password}"
            f"@{host}:{port}/{container.dbname}"
        )
    finally:
        _remove(container)


def _remove(container: PostgresContainer) -> None:
    """Delete the session's container, without failing a run over it.

    Every test has run by now. Where the reaper testcontainers starts with
    the session (Ryuk) runs, it removes the container once the session ends,
    so it is left to it: with every worker removing its own at once, Docker
    has taken longer than its client's 60 s to answer, and each worker waited
    that long after its last test. Without the reaper (Podman) the container
    is removed here; after a whole shard its data is large, and a removal
    that doesn't answer in time is only a warning, not a failed run.
    """
    if not testcontainers_config.ryuk_disabled:
        return
    try:
        container.stop()
    except (DockerException, requests.exceptions.RequestException) as exc:
        warnings.warn(
            f"the test database's container {container.get_wrapped_container().short_id} "
            f"was not removed ({exc!r}); remove it with `docker rm -f`",
            stacklevel=2,
        )


@pytest.fixture(scope="session")
def postgres_schema(postgres_url: str) -> str:
    """The schema, built once for the whole session.

    Returns `postgres_url`: it is the same database, and asking for this
    fixture rather than that one is how a test says it wants the tables there.
    The tests that want a schema of their own — migration parity, the backfill
    migrations, the frozen-DDL comparison — create a separate database off
    `postgres_url` and are untouched by this.

    Synchronous, with an event loop of its own, because it has to outlive the
    per-test loop pytest-asyncio opens: the schema belongs to the container,
    not to any one test's loop, and the engine that builds it is disposed
    before the first test runs.
    """

    async def build() -> None:
        engine = create_async_engine(postgres_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await engine.dispose()

    asyncio.run(build())
    return postgres_url


@pytest_asyncio.fixture
async def session_factory(
    postgres_schema: str, request: pytest.FixtureRequest
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """An empty database per test, on a schema built once for the session.

    Emptied on the way in rather than the way out, so a test that fails leaves
    its rows in the container for a `psql` to look at, and so the guarantee
    holds for the first test as much as for the rest.

    Also binds tenant zero for the duration of the test, unless the test is
    marked `no_ambient_tenant`. In production a tenant is always bound before
    store code runs — an authenticated request, or one of the background call
    sites `db/session_scope.py` covers — so a store method is never called
    with nothing bound outside a deliberately unscoped path. Most of this
    suite constructs scoped rows directly rather than through a request,
    though, so without this default they would be calling those methods with
    nothing bound — not a scenario the design means to exercise, and not what
    any of these tests are about.

    The marker exists for the tests that *are* about exactly that: a test
    asserting what is or is not bound before, after or around a call — the
    tenant-context machinery itself, not a store — needs `current_tenant_id()`
    to start `None`, and this default would otherwise stand in its way. A test
    doing ordinary multi-tenant work instead binds its own (`tenant_scope`,
    `tenant_session`, `no_tenant`) over the part it cares about, which simply
    overrides this default for that block — only the "nothing bound at all,
    including before I do anything" assertions need the marker.
    """
    engine = create_async_engine(postgres_schema)
    await empty_the_database(engine)
    ambient_tenant = (
        contextlib.nullcontext()
        if request.node.get_closest_marker("no_ambient_tenant")
        else tenant_scope(TENANT_ZERO_ID)
    )
    try:
        with ambient_tenant:
            # Goes through the same factory constructor production wiring
            # uses, so this fixture — which backs most of the store test
            # suite — differs from production in as little as possible.
            yield create_session_factory(engine)
    finally:
        await engine.dispose()


@pytest.fixture
def pool_checkouts(
    session_factory: async_sessionmaker[AsyncSession],
) -> Iterator[PoolCheckouts]:
    """Connections borrowed from `session_factory`'s pool, counted per request.

    Wrap an app under test with `pool_checkouts.wrap(app)`, or a block with
    `pool_checkouts.scope(label)`, and assert `pool_checkouts.over() == []`:
    no request held two connections at once. See `pool_checkouts.py`.
    """
    tracker = PoolCheckouts(session_factory.kw["bind"])
    try:
        yield tracker
    finally:
        tracker.close()


@pytest.fixture
def statement_counts(
    session_factory: async_sessionmaker[AsyncSession],
) -> Iterator[StatementCounts]:
    """SQL statements run against `session_factory`'s engine, counted per
    request. Wrap an app under test with `statement_counts.wrap(app)`; see
    `statement_counts.py`."""
    counts = StatementCounts(session_factory.kw["bind"])
    try:
        yield counts
    finally:
        counts.close()


@dataclass(frozen=True)
class RLSHarness:
    """Two ways into the same database, for row-level-security tests that
    need both (CHOO-2623).

    `owner` connects the same way `session_factory` above does — as the
    container's superuser, which bypasses every policy by ownership, the same
    hatch a real system session relies on (see the design doc's "bootstrap
    problem" section). Test setup uses it to create cross-tenant fixture data
    no tenant-scoped session could ever legitimately write: a new `tenants`
    row, for one, since its own policy compares on `id` — inserting tenant B
    while bound to tenant A can never satisfy `with check`, and inserting it
    unscoped can never satisfy `using` either, because creating a tenant is
    necessarily a system operation.

    `restricted` is the role the policies actually apply to: every assertion
    about isolation is made through it, never through `owner` or the plain
    `session_factory` fixture, both of which would pass regardless of whether
    a single policy in `db/rls_ddl.py` exists.
    """

    owner: async_sessionmaker[AsyncSession]
    restricted: async_sessionmaker[AsyncSession]
    # The engines behind the two factories, for the boot self-check
    # (`db/runtime_role.verify_restricted_role`), which is asked of a
    # connection rather than of a session. Exposed rather than rebuilt in the
    # test so that what it inspects is the connection the assertions above
    # were made through.
    owner_engine: AsyncEngine
    restricted_engine: AsyncEngine


@contextlib.asynccontextmanager
async def restricted_role(postgres_schema: str) -> AsyncIterator[RLSHarness]:
    """A session factory connected as a role row-level security applies to.

    `session_factory` connects as the container's superuser — the same shape
    local Compose, the chart and the test containers all use today — and **a
    superuser ignores row-level security unconditionally**. A test built only
    on that fixture cannot tell a working policy from a schema with none, so
    `docs/old/multi-tenancy-phase1-db.md`'s "Done when" is unreachable without
    something else.

    This is that something else. Per test, it empties the session's schema
    (built by `create_all`, so it carries the same policies a migration would
    attach, exactly as `session_factory` sees), and creates a throwaway login
    role that is not the owner (so it doesn't inherit the owner's blanket
    exemption from its own tables' policies), not a superuser, and carries no
    `BYPASSRLS`.

    **It is granted by `db/runtime_role.grant_runtime_role`, the same function
    boot runs against a real deployment**, rather than by a second list of
    grants written out here. That is deliberate: a fixture that granted more
    than production does would let a test pass on a privilege the deployment
    has not got, and one that granted less would fail for a reason the
    deployment never hits. Sharing the definition makes "the restricted role
    can do its job" a property this suite actually proves.

    Only the tests that exist to prove the policies correct ask for this
    fixture — the rest of the suite keeps using `session_factory` exactly as
    it does today, connected as the owner. What this proves and what it does
    not is worth stating: it proves the *policies* and the *exemption* are
    correct against a role they apply to. Whether the deployment connects as
    such a role is a separate question, asked at boot by
    `db/runtime_role.verify_restricted_role` rather than here, because CI has
    no production connection to ask it of.
    """
    owner_engine = create_async_engine(postgres_schema)
    role = f"switch_rls_test_{uuid.uuid4().hex[:12]}"
    password = uuid.uuid4().hex

    await empty_the_database(owner_engine)
    async with owner_engine.begin() as conn:
        # CREATE ROLE does not accept a bind parameter for PASSWORD (it is not
        # a normal DML statement), so the password is interpolated directly.
        # It is a fresh, random, throwaway value scoped to this one test.
        await conn.execute(
            text(
                f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{password}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
            )
        )
        await grant_runtime_role(conn, role)

    restricted_url = make_url(postgres_schema).set(username=role, password=password)
    restricted_engine = create_async_engine(restricted_url)
    try:
        yield RLSHarness(
            owner=create_session_factory(owner_engine),
            restricted=create_session_factory(restricted_engine),
            owner_engine=owner_engine,
            restricted_engine=restricted_engine,
        )
    finally:
        await restricted_engine.dispose()
        async with owner_engine.begin() as conn:
            # The tables outlive the test, so their grants to this role would
            # too. `DROP OWNED BY` revokes every privilege still held by the
            # role — the table grants and the schema-level `GRANT USAGE` alike
            # (it owns no objects, so there is nothing for it to drop) — which
            # is both what leaves the shared schema as it was found and what
            # lets `DROP ROLE` succeed right after.
            await conn.execute(text(f'DROP OWNED BY "{role}"'))
            await conn.execute(text(f'DROP ROLE "{role}"'))
            # `grant_runtime_role` also revokes PUBLIC's default EXECUTE on
            # functions, and that one is recorded against the *owner* rather
            # than against the throwaway role — so `DROP OWNED BY` above does
            # not touch it and it outlives this test, governing every function
            # every later test in the session creates. Left in place it makes
            # the checks about it pass for the wrong reason: the second test
            # to ask whether a new function is PUBLIC-executable would be
            # answered by the first test's leftover rather than by the grants
            # under test. Granting it back restores the built-in default,
            # which Postgres records by deleting the row.
            await conn.execute(
                text("ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC")
            )
            # The same argument, for the schema itself rather than the default
            # privileges on it. The tests this fixture exists for break the
            # schema on purpose — forcing row level security, granting EXECUTE
            # back to PUBLIC — to watch the boot check refuse it, and the
            # schema now outlives them. Put it back the way `create_all`
            # leaves it: nothing forced, and PUBLIC holding the EXECUTE
            # Postgres grants on a new function. `grant_runtime_role` above
            # revokes that again for every test, so what the assertions run
            # against is unchanged.
            forced = (
                (
                    await conn.execute(
                        text(
                            "SELECT relname FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE c.relforcerowsecurity AND n.nspname = 'public'"
                        )
                    )
                )
                .scalars()
                .all()
            )
            for table in forced:
                await conn.execute(
                    text(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY')
                )
            await conn.execute(
                text("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO PUBLIC")
            )
        await owner_engine.dispose()


@pytest_asyncio.fixture
async def rls_harness(postgres_schema: str) -> AsyncIterator[RLSHarness]:
    """A session factory connected as a role row-level security applies to,
    per test (`restricted_role`)."""
    async with restricted_role(postgres_schema) as harness:
        yield harness


@pytest.fixture
def db_buffer(session_factory: async_sessionmaker[AsyncSession]) -> EventBuffer:
    """The db-buffer on this test's database. Seed the agents it queues for
    with `tests.db_buffer.seed_agent`."""
    return db_buffer_on(session_factory)


@pytest_asyncio.fixture
async def room_bells(postgres_schema: str) -> AsyncIterator[MessageListener]:
    """The room announcements of this test's database, listened to: for a
    test whose stream reads a room's conversation and has to be woken when a
    row is written there (`db_buffer_on(..., rooms=room_bells)`)."""
    listener = MessageListener(
        lambda: create_async_engine(postgres_schema, poolclass=NullPool)
    )
    await listener.start()
    try:
        await asyncio.wait_for(listener.connected.wait(), 10.0)
        yield listener
    finally:
        await listener.stop()


@pytest.fixture(params=["database", "s3"])
def skill_storage_mode(request: pytest.FixtureRequest) -> Iterator[str]:
    """Runs a test twice: skill files kept in the database, then in S3.

    S3 is the store the server uses, over an object client that keeps the
    objects in memory, and without its delete worker. For a test that stores
    a skill's files: mark it, its class or its module with
    `pytest.mark.usefixtures("skill_storage_mode")`. A test that stores none
    gains nothing from the second run.
    """
    if request.param == "s3":
        set_skill_blob_store(
            DefaultSkillBlobStore(
                write_mode="s3",
                object_client=InMemoryObjectClient(),
                key_prefix="test-skills",
                cache_max_bytes=4 * 1024 * 1024,
            )
        )
    else:
        reset_skill_blob_store()
    try:
        yield request.param
    finally:
        reset_skill_blob_store()
