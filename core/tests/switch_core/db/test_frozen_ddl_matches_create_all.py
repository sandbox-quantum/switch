"""The migration's frozen DDL and the live module it was copied from (CHOO-2623).

`db/rls_ddl.py` and `db/notify_ddl.py` are each attached to `Base.metadata`, so
`create_all` builds the policies and the delivery trigger for every ordinary
test. The migrations that install the same thing on a real database
(`265ed188ad6f` for row-level security, `d4e17b90c3a5` plus `e83c5a17f4d2` for
the trigger) carry their own verbatim copy of that SQL instead of importing
the module, on purpose: a migration is a record of a change that already
happened, and importing the live module would let a later edit to it silently
change what an old migration means. That is the right shape for a migration.

Nothing, however, ever ran the migration's copy and checked it still says the
same thing as the module it was copied from. Every store test builds its
schema with `create_all`, so the frozen copy sits unexercised — a migration
could have its `WITH CHECK` loosened to `true`, its empty-string guard
dropped, or its enable-RLS step turned into a no-op, and the entire suite
would stay green, because none of it ever runs that SQL. `test_migration_parity
.test_migrations_match_the_models` does not catch it either: `compare_metadata`
diffs tables, columns and constraints, not policies or `relrowsecurity`.

This replays the real Alembic chain into one database and `create_all` into a
second, then diffs what Postgres actually built in each — not the source text
of either copy, but the catalogue rows a session would actually be governed
by: `pg_policies` (name, table, `qual` and `with_check`), `pg_class
.relrowsecurity`, and the body of `require_tenant_id` from `pg_proc.prosrc`.
The same frozen-copy pattern, and the same blind spot, applies to the delivery
trigger, so its function body and trigger definition are diffed the same way.

Function bodies are compared with comment-only lines stripped (see
`_without_comments`): `db/notify_ddl.py` gained an explanatory comment inside
`switch_notify_message()` after `e83c5a17f4d2` froze its copy, which is
exactly the kind of edit the frozen-copy pattern is meant to tolerate — the
comment changed nothing the function does. A byte-for-byte comparison would
fail on that alone and teach nobody to ignore this test's next, real, failure.
Everything else — the policies, `relrowsecurity`, the trigger definition, and
any change to the code inside a function body — is compared verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

import switch_core.db.models  # noqa: F401 — registers every table, and the RLS/notify DDL, on Base.metadata
from switch_core.db.audit_history_ddl import (
    ORG_AUDIT_PURGE_FUNCTION_NAME,
    PURGE_FUNCTION_NAME,
)
from switch_core.db.base import Base
from switch_core.db.email_verification_ddl import (
    EMAIL_VERIFIED_FUNCTION_NAME,
    EMAIL_VERIFIED_TRIGGER_NAME,
)
from switch_core.db.notify_ddl import NOTIFY_FUNCTION_NAME, NOTIFY_TRIGGER_NAME
from switch_core.db.rls_ddl import (
    ORGANIZATION_POLICY_NAME,
    POLICY_NAME,
    REQUIRE_ORGANIZATION_FUNCTION_NAME,
    REQUIRE_TENANT_FUNCTION_NAME,
)
from switch_core.db.session_activity_notify_ddl import (
    SESSION_ACTIVITY_NOTIFY_FUNCTION,
)
from switch_core.db.session_version_ddl import (
    SESSION_VERSION_FUNCTION_NAME,
    SESSION_VERSION_TRIGGER_NAME,
)
from switch_core.db.tenant_lookup import TENANT_LOOKUPS

_CORE = Path(__file__).resolve().parents[3]
_MIGRATED_DB = "frozen_ddl_parity_migrated"
_CREATE_ALL_DB = "frozen_ddl_parity_create_all"


def _script_directory(config: Config) -> ScriptDirectory:
    config.set_main_option("script_location", str(_CORE / "switch_core" / "migrations"))
    return ScriptDirectory.from_config(config)


def _upgrade_to_head(connection: Connection) -> None:
    """Replay the chain on an explicit connection.

    Same approach as `test_migration_parity.py`: driven through
    `EnvironmentContext` rather than `alembic.command.upgrade`, so the repo's
    `env.py` — which builds its own engine from `SwitchConfig` and would point
    at the deployment database — is never loaded.
    """
    config = Config(str(_CORE / "alembic.ini"))
    script = _script_directory(config)

    def do_upgrade(revision: str, context: Any) -> Any:
        return script._upgrade_revs("head", revision)

    with EnvironmentContext(config, script, fn=do_upgrade) as environment:
        environment.configure(connection=connection, target_metadata=Base.metadata)
        with environment.begin_transaction():
            environment.run_migrations()


def _create_all(connection: Connection) -> None:
    Base.metadata.create_all(connection)


def _policies(
    connection: Connection, name: str = POLICY_NAME
) -> dict[str, tuple[str | None, str | None]]:
    rows = connection.execute(
        text(
            "SELECT tablename, qual, with_check FROM pg_policies "
            "WHERE schemaname = 'public' AND policyname = :name"
        ),
        {"name": name},
    )
    return {row.tablename: (row.qual, row.with_check) for row in rows}


def _rls_enabled(connection: Connection) -> dict[str, bool]:
    """`relrowsecurity` for every table the models know about.

    Filtered to `Base.metadata.tables` so `alembic_version` — a table only the
    migrated database has, and nothing this test is about — never shows up as
    a spurious mismatch.
    """
    rows = connection.execute(
        text(
            "SELECT c.relname, c.relrowsecurity FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r'"
        )
    )
    return {
        row.relname: row.relrowsecurity
        for row in rows
        if row.relname in Base.metadata.tables
    }


def _function_body(connection: Connection, name: str) -> str:
    row = connection.execute(
        text(
            "SELECT prosrc FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.proname = :name"
        ),
        {"name": name},
    ).one()
    return row.prosrc


def _without_comments(body: str) -> str:
    """A function body with its comment-only lines dropped.

    `prosrc` is Postgres's verbatim record of the text it was given, comments
    included, so a comment added to `db/notify_ddl.py` for a reader's benefit
    — with no change to what the function does — would otherwise show up as
    drift against a migration frozen before the comment existed. The module
    docstrings are explicit that a frozen copy must not change *meaning*
    because the live module later does; a comment carries no runtime meaning,
    so it is excluded here on purpose. Nothing else is: a changed guard, a
    changed predicate, a changed literal all survive this and still fail.
    """
    return "\n".join(
        line.rstrip() for line in body.splitlines() if not line.strip().startswith("--")
    ).strip()


def _tenant_lookups(connection: Connection) -> dict[str, tuple[Any, ...]]:
    """Everything about the exempt lookups, and the audit-history purge
    (`db/audit_history_ddl.py`), that decides what they can do.

    Not just the body: `prosecdef` is what makes them run as the owner and so
    outside the policies, `provolatile` is what keeps the planner from
    re-evaluating them per row, `proconfig` carries the `search_path` that
    stops a temporary table shadowing what they read, and
    `pg_get_function_arguments` catches an argument list that drifted. A
    migration whose frozen copy said `SECURITY INVOKER` would install a set
    of functions unable to resolve a tenant, and every other test in the
    suite would stay green because none of them runs that SQL.
    """
    rows = connection.execute(
        text(
            "SELECT p.proname, p.prosecdef, p.provolatile::text AS volatility, "
            "p.proconfig, pg_get_function_arguments(p.oid) AS arguments, "
            "pg_get_function_result(p.oid) AS result, p.prosrc "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.proname = ANY(:names)"
        ),
        {
            "names": sorted(
                [lookup.name for lookup in TENANT_LOOKUPS]
                + [PURGE_FUNCTION_NAME, ORG_AUDIT_PURGE_FUNCTION_NAME]
            )
        },
    )
    return {
        row.proname: (
            row.prosecdef,
            row.volatility,
            tuple(row.proconfig or ()),
            row.arguments,
            row.result,
            row.prosrc.strip(),
        )
        for row in rows
    }


def _security_definer_functions(connection: Connection) -> set[str]:
    """Every `SECURITY DEFINER` function in the schema, by name.

    The comparison above asks about the lookups the live module still
    names, so a function removed from the module and never dropped by a
    revision is in neither snapshot's dictionary and passes unseen — while a
    real deployment, whose schema Alembic built, still has it installed,
    still `SECURITY DEFINER`, and still answering. Comparing the whole set
    catches that: the migrated database must hold exactly what `create_all`
    builds, no more.
    """
    rows = connection.execute(
        text(
            "SELECT p.proname FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.prosecdef"
        )
    )
    return {row.proname for row in rows}


def _trigger_def(connection: Connection, table: str, trigger: str) -> str:
    row = connection.execute(
        text(
            "SELECT pg_get_triggerdef(t.oid) AS definition FROM pg_trigger t "
            "WHERE t.tgrelid = CAST(:table AS regclass) "
            "AND t.tgname = :trigger AND NOT t.tgisinternal"
        ),
        {"table": table, "trigger": trigger},
    ).one()
    return row.definition


_SESSION_ACTIVITY_TRIGGERS = (
    ("session_activity_items", "session_activity_items_notify"),
    ("approval_requests", "approval_requests_notify_insert"),
    ("approval_requests", "approval_requests_notify_state"),
)


@dataclass(frozen=True)
class _DDLSnapshot:
    policies: dict[str, tuple[str | None, str | None]]
    organization_policies: dict[str, tuple[str | None, str | None]]
    rls_enabled: dict[str, bool]
    require_tenant_id_body: str
    require_organization_id_body: str
    tenant_lookups: dict[str, tuple[Any, ...]]
    security_definer_functions: set[str]
    notify_function_body: str
    notify_trigger_def: str
    session_activity_function_body: str
    session_activity_trigger_defs: dict[str, str]
    session_version_function_body: str
    session_version_trigger_def: str
    email_verified_function_body: str
    email_verified_trigger_def: str


def _snapshot(connection: Connection) -> _DDLSnapshot:
    return _DDLSnapshot(
        policies=_policies(connection),
        organization_policies=_policies(connection, ORGANIZATION_POLICY_NAME),
        rls_enabled=_rls_enabled(connection),
        require_tenant_id_body=_function_body(connection, REQUIRE_TENANT_FUNCTION_NAME),
        require_organization_id_body=_function_body(
            connection, REQUIRE_ORGANIZATION_FUNCTION_NAME
        ),
        tenant_lookups=_tenant_lookups(connection),
        security_definer_functions=_security_definer_functions(connection),
        notify_function_body=_function_body(connection, NOTIFY_FUNCTION_NAME),
        notify_trigger_def=_trigger_def(connection, "messages", NOTIFY_TRIGGER_NAME),
        session_activity_function_body=_function_body(
            connection, SESSION_ACTIVITY_NOTIFY_FUNCTION
        ),
        session_activity_trigger_defs={
            name: _trigger_def(connection, table, name)
            for table, name in _SESSION_ACTIVITY_TRIGGERS
        },
        session_version_function_body=_function_body(
            connection, SESSION_VERSION_FUNCTION_NAME
        ),
        session_version_trigger_def=_trigger_def(
            connection, "users", SESSION_VERSION_TRIGGER_NAME
        ),
        email_verified_function_body=_function_body(
            connection, EMAIL_VERIFIED_FUNCTION_NAME
        ),
        email_verified_trigger_def=_trigger_def(
            connection, "users", EMAIL_VERIFIED_TRIGGER_NAME
        ),
    )


def _diff(a: dict[str, Any], b: dict[str, Any]) -> str:
    keys = sorted(set(a) | set(b))
    return "\n".join(
        f"  {k}: migration={a.get(k)!r} create_all={b.get(k)!r}"
        for k in keys
        if a.get(k) != b.get(k)
    )


@pytest.fixture
async def ddl_parity_urls(postgres_url: str) -> Any:
    """Two empty databases: one for the real Alembic chain, one for `create_all`."""
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        for name in (_MIGRATED_DB, _CREATE_ALL_DB):
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()

    base, _, _ = postgres_url.rpartition("/")
    try:
        yield f"{base}/{_MIGRATED_DB}", f"{base}/{_CREATE_ALL_DB}"
    finally:
        admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as connection:
            for name in (_MIGRATED_DB, _CREATE_ALL_DB):
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await admin.dispose()


async def test_migration_ddl_matches_the_live_copy(ddl_parity_urls: Any) -> None:
    migrated_url, create_all_url = ddl_parity_urls

    migrated_engine = create_async_engine(migrated_url)
    create_all_engine = create_async_engine(create_all_url)
    try:
        async with migrated_engine.begin() as connection:
            await connection.run_sync(_upgrade_to_head)
        async with create_all_engine.begin() as connection:
            await connection.run_sync(_create_all)

        async with migrated_engine.connect() as connection:
            migrated = await connection.run_sync(_snapshot)
        async with create_all_engine.connect() as connection:
            live = await connection.run_sync(_snapshot)
    finally:
        await migrated_engine.dispose()
        await create_all_engine.dispose()

    # A sanity floor on the live side: if this were ever empty, every
    # assertion below would pass vacuously against a schema with no policies
    # at all, which is exactly the failure this test exists to catch.
    assert _without_comments(
        migrated.session_version_function_body
    ) == _without_comments(live.session_version_function_body), (
        "the migration's frozen switch_bump_session_version() body no longer "
        "matches db/session_version_ddl.py's live copy"
    )
    assert migrated.session_version_trigger_def == live.session_version_trigger_def
    assert _without_comments(
        migrated.email_verified_function_body
    ) == _without_comments(live.email_verified_function_body), (
        "the migration's frozen switch_forget_email_verified() body no longer "
        "matches db/email_verification_ddl.py's live copy"
    )
    assert migrated.email_verified_trigger_def == live.email_verified_trigger_def

    assert len(live.policies) >= 30, (
        "create_all did not attach any tenant_isolation policies — "
        "db/rls_ddl.py is not wired into Base.metadata"
    )
    assert set(live.tenant_lookups) == {lookup.name for lookup in TENANT_LOOKUPS} | {
        PURGE_FUNCTION_NAME,
        ORG_AUDIT_PURGE_FUNCTION_NAME,
    }, (
        "create_all did not build every tenant lookup — db/tenant_lookup.py "
        "is not wired into Base.metadata, and the comparison below would "
        "pass vacuously"
    )

    assert migrated.policies == live.policies, (
        "the migration's frozen tenant_isolation policies (USING / WITH CHECK) "
        "no longer match db/rls_ddl.py's live copy:\n"
        + _diff(migrated.policies, live.policies)
    )
    assert live.organization_policies, (
        "create_all did not attach any organization_isolation policies"
    )
    assert migrated.organization_policies == live.organization_policies, (
        "the migration's frozen organization_isolation policies no longer "
        "match db/rls_ddl.py's live copy:\n"
        + _diff(migrated.organization_policies, live.organization_policies)
    )
    assert _without_comments(
        migrated.require_organization_id_body
    ) == _without_comments(live.require_organization_id_body), (
        "the migration's frozen require_organization_id() body no longer "
        "matches db/rls_ddl.py's live copy"
    )
    assert migrated.rls_enabled == live.rls_enabled, (
        "row-level security is enabled on a different set of tables in the "
        "migrated database than db/rls_ddl.py's live copy would enable it on:\n"
        + _diff(migrated.rls_enabled, live.rls_enabled)
    )
    assert _without_comments(migrated.require_tenant_id_body) == _without_comments(
        live.require_tenant_id_body
    ), (
        "the migration's frozen require_tenant_id() body no longer matches "
        "db/rls_ddl.py's live copy:\n"
        f"  migration:  {migrated.require_tenant_id_body!r}\n"
        f"  create_all: {live.require_tenant_id_body!r}"
    )
    assert migrated.security_definer_functions == live.security_definer_functions, (
        "the Alembic chain installs a different set of SECURITY DEFINER "
        "functions than db/tenant_lookup.py builds. Every one of them is "
        "exempt from row-level security, so an extra is an exemption nobody "
        "is auditing and a missing one is a credential nothing can resolve. "
        "A lookup taken out of the module needs a revision that drops it:\n"
        f"  only in the migrated database: "
        f"{sorted(migrated.security_definer_functions - live.security_definer_functions)}\n"
        f"  only in create_all's: "
        f"{sorted(live.security_definer_functions - migrated.security_definer_functions)}"
    )
    assert migrated.tenant_lookups == live.tenant_lookups, (
        "the migration's frozen tenant lookups or audit-history purge no "
        "longer match db/tenant_lookup.py's or db/audit_history_ddl.py's live copy. These are the whole exemption from "
        "row-level security, so a divergence here is a deployment whose "
        "credential resolution behaves differently from every test:\n"
        + _diff(migrated.tenant_lookups, live.tenant_lookups)
    )
    assert _without_comments(migrated.notify_function_body) == _without_comments(
        live.notify_function_body
    ), (
        "the migration's frozen switch_notify_message() body no longer "
        "matches db/notify_ddl.py's live copy:\n"
        f"  migration:  {migrated.notify_function_body!r}\n"
        f"  create_all: {live.notify_function_body!r}"
    )
    assert migrated.notify_trigger_def == live.notify_trigger_def, (
        "the migration's frozen messages_notify trigger definition no longer "
        "matches db/notify_ddl.py's live copy:\n"
        f"  migration:  {migrated.notify_trigger_def!r}\n"
        f"  create_all: {live.notify_trigger_def!r}"
    )
    assert _without_comments(
        migrated.session_activity_function_body
    ) == _without_comments(live.session_activity_function_body), (
        "the migration's frozen session-activity notify function no longer "
        "matches db/session_activity_notify_ddl.py's live copy"
    )
    assert (
        migrated.session_activity_trigger_defs == live.session_activity_trigger_defs
    ), (
        "the migration's frozen session-activity triggers no longer match "
        "db/session_activity_notify_ddl.py's live copy:\n"
        + _diff(
            migrated.session_activity_trigger_defs, live.session_activity_trigger_defs
        )
    )
