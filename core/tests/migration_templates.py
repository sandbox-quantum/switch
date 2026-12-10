"""A database at a given Alembic revision, cloned from a per-process template.

Every data-migration test seeds rows at the revision just below the one it
tests, and getting there from an empty database means replaying most of the
chain: seconds per test, the same work every time. `database_at` does that
replay once per revision and process. The first request for revision R
clones the template already built at the nearest ancestor of R (or starts
from an empty database), runs the real Alembic upgrade from there to R, and
keeps the result as R's template; every later request for R is a
`CREATE DATABASE ... TEMPLATE`, which takes well under a second. The steps a
test checks still run for real: only the climb to its starting revision
comes from a template.

A template built on top of an ancestor's template reaches R through a merge
in a different order than a straight upgrade from empty may: the branches
below a merge can be applied in any order that respects their parents. Two
tests keep the straight run from an empty database so that order is still
covered: `test_migration_parity.py` and
`test_migration_upstream_merge.py::test_a_fresh_database_upgrades_to_the_head`.

`on_version_apply` hooks are part of a template's key: a hook such as
`record_expand_only` writes rows, so a template built with it is not the
same database as one built without.

Templates live in the worker's own test Postgres, under names unique to the
process. The `postgres_url` fixture drops them as the session ends
(`drop_templates`). A run that died before that leaves them for the next run
on that server, which drops them before building its own.
"""

from __future__ import annotations

import hashlib
import itertools
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

_CORE = Path(__file__).resolve().parents[1]
_PREFIX = "migration_template_"
_PROCESS = uuid.uuid4().hex[:8]
_counter = itertools.count()

_script_directory: ScriptDirectory | None = None
# (revision, hook names) -> template database name
_templates: dict[tuple[str, tuple[str, ...]], str] = {}
# Servers already cleared of templates an earlier run left behind.
_swept: set[str] = set()


def _config() -> Config:
    config = Config(str(_CORE / "alembic.ini"))
    config.set_main_option("script_location", str(_CORE / "switch_core" / "migrations"))
    return config


def _script() -> ScriptDirectory:
    global _script_directory
    if _script_directory is None:
        _script_directory = ScriptDirectory.from_config(_config())
    return _script_directory


def _ancestors(revision: str) -> set[str]:
    return {script.revision for script in _script().iterate_revisions(revision, "base")}


def _upgrade(revision: str, hooks: Sequence[Callable[..., Any]]) -> Any:
    def move(connection: Connection) -> None:
        script = _script()

        def step(current: Any, context: Any) -> Any:
            return script._upgrade_revs(revision, current)

        with EnvironmentContext(_config(), script, fn=step) as environment:
            environment.configure(connection=connection, on_version_apply=list(hooks))
            with environment.begin_transaction():
                environment.run_migrations()

    return move


def _url(postgres_url: str, database: str) -> str:
    base, _, _ = postgres_url.rpartition("/")
    return f"{base}/{database}"


async def _admin(postgres_url: str, *statements: str) -> None:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            for statement in statements:
                await connection.execute(text(statement))
    finally:
        await admin.dispose()


async def _sweep(postgres_url: str) -> None:
    """Drop the templates a run that died early left on this server. Only one
    run uses a server at a time: a container is one worker's own, and
    `conftest.sole_run_on` refuses a second run on the external one."""
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            left = (
                await connection.execute(
                    text(
                        "SELECT datname FROM pg_database WHERE starts_with(datname, :prefix)"
                    ),
                    {"prefix": _PREFIX},
                )
            ).scalars()
            for name in list(left):
                await connection.execute(text(f'DROP DATABASE "{name}"'))
    finally:
        await admin.dispose()


def _template_name(revision: str) -> str:
    """A Postgres database name unique to this process and within the 63-byte
    identifier limit even for descriptive Alembic revision IDs."""
    suffix = (
        revision
        if len(revision) <= 24
        else f"{revision[:15]}_{hashlib.sha256(revision.encode()).hexdigest()[:8]}"
    )
    return f"{_PREFIX}{_PROCESS}_{next(_counter)}_{suffix}"


async def _template(
    postgres_url: str, revision: str, hooks: Sequence[Callable[..., Any]]
) -> str:
    hook_names = tuple(f"{hook.__module__}.{hook.__qualname__}" for hook in hooks)
    key = (revision, hook_names)
    if key in _templates:
        return _templates[key]
    wanted = _ancestors(revision)
    nearest = max(
        (
            built
            for built, built_hooks in _templates
            if built_hooks == hook_names and built in wanted
        ),
        key=lambda built: len(_ancestors(built)),
        default=None,
    )
    if postgres_url not in _swept:
        await _sweep(postgres_url)
        _swept.add(postgres_url)
    name = _template_name(revision)
    source = (
        f' TEMPLATE "{_templates[(nearest, hook_names)]}"'
        if nearest is not None
        else ""
    )
    await _admin(postgres_url, f'CREATE DATABASE "{name}"{source}')
    engine = create_async_engine(_url(postgres_url, name))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_upgrade(revision, hooks))
    except BaseException:
        await engine.dispose()
        await _admin(postgres_url, f'DROP DATABASE IF EXISTS "{name}"')
        raise
    await engine.dispose()
    _templates[key] = name
    return name


async def database_at(
    postgres_url: str,
    name: str,
    revision: str,
    hooks: Sequence[Callable[..., Any]],
) -> str:
    """Create database `name` at `revision`, as an upgrade from empty with
    `hooks` as `on_version_apply` would leave it, and return its URL."""
    template = await _template(postgres_url, revision, hooks)
    await _admin(
        postgres_url,
        f'DROP DATABASE IF EXISTS "{name}"',
        f'CREATE DATABASE "{name}" TEMPLATE "{template}"',
    )
    return _url(postgres_url, name)


async def drop_templates(postgres_url: str) -> None:
    """Drop every template this process built on `postgres_url`."""
    for key, name in list(_templates.items()):
        await _admin(postgres_url, f'DROP DATABASE IF EXISTS "{name}"')
        del _templates[key]
