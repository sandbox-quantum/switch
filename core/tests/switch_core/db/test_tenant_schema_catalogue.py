"""Catalogue tests for the multi-tenancy Phase 1 schema (CHOO-2623).

These read the built schema back out of the database — `pg_constraint` and
friends, via SQLAlchemy's reflection `Inspector` — rather than the model
source, so a table added later without following the tenant-scoping rule
fails here even if nobody remembers to update these tests by hand. See
`docs/old/multi-tenancy-phase1-db.md` for the rule itself:

    Every table holding customer data carries a non-null `tenant_id`, and
    every foreign key between two such tables carries `tenant_id` as well.

**The invariant is stated the way round that fails closed**, which it was
not when this file was written. It used to derive "scoped" as *carries a
`tenant_id` foreign key*, and then check things about the tables in that
set — so a new table full of customer data and no tenant column was not in
the set, was checked by nothing, and passed. That is the exact regression
these tests exist to prevent, so the derivation is inverted: the small set
of tables with no tenant is hardcoded in `rls_ddl.GLOBAL_TABLES`, and every
other table in the metadata must be scoped. Adding a table with customer
data and no tenant column now fails at import — `db/models.py` attaches the
policies at the bottom and `scoped_tables` refuses. That every other table is
scoped is checked in `test_row_level_security.py`
(`TestCatalogueCoverage`); the tests below pin the escape hatch itself so it
cannot be widened quietly.
"""

from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

# Importing models registers every table (including the plain `Table()`
# junction tables) on `Base.metadata`.
import switch_core.db.models  # noqa: F401
from switch_core.db.base import Base
from switch_core.db.rls_ddl import (
    GLOBAL_TABLES,
    HISTORY_TABLES,
    ORGANIZATION_HISTORY_TABLES,
    organization_scoped_tables,
    scoped_tables,
)


def _scoped_tables() -> set[str]:
    """Every table the schema says is tenant-scoped: all but the globals.

    The same derivation `create_all` used to attach the policies
    (`rls_ddl.scoped_tables`), not a second copy of it — a private copy here
    is what let this file and the policies disagree in the first place.
    """
    return set(scoped_tables(Base.metadata))


def _get_foreign_keys(sync_conn, table_name: str) -> list[dict]:
    return inspect(sync_conn).get_foreign_keys(table_name)


def _get_unique_column_sets(sync_conn, table_name: str) -> list[frozenset[str]]:
    insp = inspect(sync_conn)
    sets = [
        frozenset(uc["column_names"]) for uc in insp.get_unique_constraints(table_name)
    ]
    pk = insp.get_pk_constraint(table_name)
    if pk.get("constrained_columns"):
        sets.append(frozenset(pk["constrained_columns"]))
    return sets


async def _foreign_keys(conn: AsyncConnection, table_name: str) -> list[dict]:
    return await conn.run_sync(_get_foreign_keys, table_name)


async def _unique_column_sets(
    conn: AsyncConnection, table_name: str
) -> list[frozenset[str]]:
    return await conn.run_sync(_get_unique_column_sets, table_name)


class TestEveryTableIsScopedUnlessItIsNamedGlobal:
    """The exemptions from the inverted invariant, pinned.

    That nothing in the metadata is unaccounted for is checked in
    `test_row_level_security.py`; here, the list of things excused is exactly
    the list someone signed off on. Without this, that check is trivially
    satisfiable by adding the new table to
    `GLOBAL_TABLES` — which is a legitimate thing to do and must simply be
    visible in a diff rather than available as a quick way to get a red suite
    green.
    """

    async def test_the_global_table_list_is_exactly_these(self) -> None:
        """Hardcoded on purpose, and hardcoded twice on purpose.

        `users` is a person rather than a tenant member, `oidc_identities`
        records how that person proves who they are. `cloud_machines` is a
        person's VM, one per person whatever workspaces it serves; what it
        runs in each is the scoped `machine_workspaces`. `alembic_version` is
        global too but is not in this metadata: Alembic owns it.
        """
        assert set(GLOBAL_TABLES) == {
            "cloud_machines",
            # What Core did about one box's pending image update: told its
            # owner, stopped it. Belongs to the box's machine row, as global.
            "box_update_records",
            # Each press of Update on a cloud device by its owner, and where
            # it has got to. Belongs to the box's machine row, as global.
            "box_update_requests",
            # The box image updates Core has seen, in order, for the whole
            # deployment: a digest, an urgency and two times.
            "box_update_targets",
            # A person's move from their v1 machine to a v2 box: one row per
            # person, of that same one machine, naming no workspace.
            "hosted_migrations",
            "users",
            "oidc_identities",
            "identity_sessions",
            # Facts about the installation, not about anything in it: which
            # deployment this is to the analytics relay and when it was
            # installed, which once-ever milestones it has reported, and when
            # its last usage snapshot went out. A deployment running three
            # tenants has one identity, not three.
            "deployment_identity",
            "telemetry_milestones",
            "telemetry_snapshot_watermark",
            # Each switch-core process's lease. A process holds controller
            # sockets for every tenant at once, and the row says only that it
            # is alive.
            "switch_core_processes",
            # Which of those processes runs each piece of work that must run
            # once: a process holds work for every tenant at once, and the row
            # names only which process runs which id.
            "ownership_leases",
            # How far the directory mirror has read a directory's events: one
            # row per directory, whose events reach every organization.
            "directory_event_cursors",
            # Switch Trust's one guardrails policy for the whole deployment.
            # A policy that varied per tenant would be a new scoped table.
            "trust_settings",
            # Where the agent inventory went and what each workspace's last
            # did there, kept by the one process that sends it for every
            # organization, and outliving the organization it was sent for.
            "trust_inventory_targets",
            "trust_inventory_sent",
            # The OAuth client Core registered for itself at a vendor: the
            # vendor sees one Switch, so one client per deployment and
            # service, holding no person's account.
            "service_oauth_clients",
            # Which schema revisions a release from before them can still
            # serve on, as Alembic applied them: a fact about the schema.
            "schema_expand_only_revisions",
            # The app the operator registered at a vendor and entered from the
            # dashboard: one per deployment and service, as above. A
            # workspace's own app would be a new scoped table.
            "service_app_credentials",
            # Changes to the server as a whole, such as setting up one of those
            # apps: no tenant owns them, so `audit_events` cannot hold them.
            "server_audit_events",
            # Password sign-ins and sign-ups counted against the email typed
            # and the client's address, before there is a workspace to file
            # them under.
            "auth_attempts",
            # Sessions signed out of: a session is a person's, across their
            # workspaces, and the row holds only its random id.
            "revoked_sessions",
            # One-time sign-ins Switch Console hands a browser: redeemed
            # before any workspace is known, and the workspace a row names is
            # only the claim its session selects.
            "browser_handoffs",
            # Which link holds each messaging daemon now: one daemon serves
            # every workspace, so its lease is no one workspace's.
            "messaging_link_leases",
            # What the shared daemon's upkeep keeps between passes, and which
            # accounts on it a link of Switch's made: every workspace's, and
            # the record has to outlive the workspace whose link made one.
            "messaging_daemon_upkeep",
            "messaging_daemon_accounts",
            # The hosted agents v2 warm pool: boxes owned by no person or
            # workspace until a claim makes one a person's `cloud_machines`
            # row, and the box operator's last report about itself.
            "hosted_pool_boxes",
            "hosted_operator_reports",
            # What the operator turns on or off for the whole server while it
            # runs (auto-route's kill switch): one row per setting, naming no
            # workspace.
            "server_settings",
        }

    async def test_the_history_tables_are_exactly_these(self) -> None:
        """Scoped, but with no foreign key to `tenants`, so their rows outlive
        a deleted workspace. Pinned for the same reason as the list above."""
        assert set(HISTORY_TABLES) == {"audit_events"}
        assert scoped_tables(Base.metadata)["audit_events"] == "tenant_id"
        assert not Base.metadata.tables["audit_events"].c.tenant_id.foreign_keys
        assert set(ORGANIZATION_HISTORY_TABLES) == {"organization_audit_events"}
        table = Base.metadata.tables["organization_audit_events"]
        assert (
            organization_scoped_tables(Base.metadata)[table.name] == "organization_id"
        )
        assert not table.c.organization_id.foreign_keys


class TestScopedTableCatalogue:
    async def test_every_cross_scoped_foreign_key_carries_tenant_id(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A foreign key from one scoped table to another must be composite
        on `tenant_id`, so a row can never reference a parent in another
        tenant. Foreign keys to a *global* table (e.g. `rooms.owner_id ->
        users.id`) are single-column by design and are not checked here, and
        neither is a table's own key to `tenants` — that key is what makes it
        scoped in the first place and is single-column by construction."""
        scoped = _scoped_tables()
        violations: list[tuple[str, str, str]] = []
        async with session_factory() as session:
            conn = await session.connection()
            for table_name in scoped:
                for fk in await _foreign_keys(conn, table_name):
                    ref_table = fk["referred_table"]
                    if ref_table not in scoped or ref_table == "tenants":
                        continue
                    local_cols = set(fk["constrained_columns"])
                    ref_cols = set(fk["referred_columns"])
                    if "tenant_id" not in local_cols or "tenant_id" not in ref_cols:
                        violations.append((table_name, fk["name"] or "?", ref_table))
        assert violations == [], (
            "foreign key(s) between scoped tables missing tenant_id "
            f"(table, constraint, referenced table): {violations}"
        )

    async def test_every_referenced_scoped_table_has_id_tenant_unique(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Any scoped table that is the target of a composite (`tenant_id`,
        `id`)-shaped foreign key must itself expose a `UNIQUE (id,
        tenant_id)` — Postgres requires a unique constraint on the referenced
        columns for a composite foreign key to exist at all, but this asserts
        it is exactly the `(id, tenant_id)` shape the design calls for,
        derived from who actually references whom rather than a hand-kept
        list of "the ~13 referenced tables".

        A key that names a table's natural composite key instead of its `id`
        is not that shape and is not checked here: `service_grants` names its
        connection by `(tenant_id, owner_id, service)`, the connection's whole
        primary key, which already carries `tenant_id` (the test above)."""
        scoped = _scoped_tables()
        async with session_factory() as session:
            conn = await session.connection()
            referenced: set[str] = set()
            for table_name in scoped:
                for fk in await _foreign_keys(conn, table_name):
                    ref_table = fk["referred_table"]
                    if ref_table not in scoped:
                        continue
                    local_cols = fk["constrained_columns"]
                    ref_cols = fk["referred_columns"]
                    if (
                        "tenant_id" in local_cols
                        and "tenant_id" in ref_cols
                        and "id" in ref_cols
                    ):
                        referenced.add(ref_table)

            missing: list[str] = []
            for table_name in referenced:
                unique_sets = await _unique_column_sets(conn, table_name)
                if not any({"id", "tenant_id"} <= s for s in unique_sets):
                    missing.append(table_name)
        assert referenced, "expected at least one table referenced by a composite key"
        assert missing == [], (
            "scoped table(s) referenced by a composite key but missing "
            f"UNIQUE (id, tenant_id): {missing}"
        )
