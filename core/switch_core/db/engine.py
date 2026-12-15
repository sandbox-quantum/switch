import logging
import socket
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from switch_core.config import SwitchConfig

# Imported both for its side effect and for what it holds. The side effect is
# the `after_begin` hook that stamps the bound tenant onto every session's
# transaction, registered here rather than at a factory call site so that a
# process building an `async_sessionmaker` by hand is covered too — it still
# needs an engine, and an engine comes from here. What it holds is the session
# class `create_session_factory` binds below.
from switch_core.db import tenant_session

logger = logging.getLogger(__name__)


def dead_peer_socket_options(
    config: SwitchConfig,
) -> tuple[list[tuple[int, int, int]], list[str]]:
    """Socket options bounding how long a vanished server looks alive.

    Returns the `(level, option, value)` triples to set, and the names of the
    options this platform does not have. Linux has all of them. macOS spells
    the keepalive idle option differently and has no user timeout at all, so a
    developer's laptop applies what it can and says what it could not — the
    deployed system is the one that has to survive a failover.
    """
    options: list[tuple[int, int, int]] = []
    unavailable: list[str] = []

    def add(name: str, value: int) -> None:
        option = getattr(socket, name, None)
        if option is None:
            unavailable.append(name)
            return
        options.append((socket.IPPROTO_TCP, option, value))

    if config.db_tcp_keepalive_idle > 0:
        options.append((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1))
        add("TCP_KEEPIDLE", config.db_tcp_keepalive_idle)
        add("TCP_KEEPINTVL", config.db_tcp_keepalive_interval)
        add("TCP_KEEPCNT", config.db_tcp_keepalive_count)
    if config.db_tcp_user_timeout > 0:
        add("TCP_USER_TIMEOUT", config.db_tcp_user_timeout * 1000)
    return options, unavailable


def _socket_behind(dbapi_connection: Any) -> Any:
    """The socket asyncpg is talking over, or None if it cannot be reached.

    Duck-typed on `setsockopt` rather than checked against `socket.socket`:
    asyncio hands out an `asyncio.trsock.TransportSocket`, which wraps a real
    socket and forwards the call but is not an instance of one.
    """
    driver_connection = getattr(dbapi_connection, "driver_connection", None)
    transport = getattr(driver_connection, "_transport", None)
    if transport is None:
        return None
    sock = transport.get_extra_info("socket")
    return sock if hasattr(sock, "setsockopt") else None


def _with_dead_peer_detection(engine: AsyncEngine, config: SwitchConfig) -> AsyncEngine:
    options, unavailable = dead_peer_socket_options(config)
    if unavailable:
        logger.warning(
            "This platform has no %s, so a Postgres server that stops "
            "answering without closing the connection will take the kernel's "
            "own timeout to be noticed rather than about %ds.",
            ", ".join(unavailable),
            max(
                config.db_tcp_user_timeout,
                config.db_tcp_keepalive_idle
                + config.db_tcp_keepalive_interval * config.db_tcp_keepalive_count,
            ),
        )
    if not options:
        return engine

    @event.listens_for(engine.sync_engine, "connect")
    def _set_socket_options(dbapi_connection: Any, _record: Any) -> None:
        sock = _socket_behind(dbapi_connection)
        if sock is None:
            logger.warning(
                "No socket behind this Postgres connection, so dead-peer "
                "detection is not in force on it: a failover will leave it "
                "looking healthy until the kernel's own timeout expires."
            )
            return
        for level, option, value in options:
            sock.setsockopt(level, option, value)

    return engine


# Postgres keeps the first 63 bytes of an application name (NAMEDATALEN - 1).
APPLICATION_NAME_BYTES = 63


def connection_name(process_id: str, role: str) -> str:
    """The name a connection carries in `pg_stat_activity`: the process it
    belongs to, then what it is for (`pool`, or `signals` for the signal bus's
    listening connection), so an operator can tell which replica holds which
    connection and a test can cut one replica's listener and nothing else.

    The process id ends in a suffix of its own (`new_process_id`), and the
    role is kept whole too: a name too long gives up the end of the pod or
    host name instead, so two processes from one pod stay told apart."""
    name = f"{process_id} {role}"
    if len(name.encode()) <= APPLICATION_NAME_BYTES:
        return name
    head, _, suffix = process_id.rpartition("-")
    tail = f"-{suffix} {role}"
    room = APPLICATION_NAME_BYTES - len(tail.encode())
    if room < 1:
        raise ValueError(f"No room for the process in a connection named {name!r}")
    return f"{head.encode()[:room].decode(errors='ignore')}{tail}"


def app_connect_args(config: SwitchConfig, application_name: str) -> dict[str, object]:
    """asyncpg connect args for the application engine.

    A superset of `config.db_connect_args`, which is also what Alembic builds
    its engine from (`migrations/env.py`). Anything added here therefore
    governs the running server and never a migration — which is the point for
    `idle_in_transaction_session_timeout`, since a migration can legitimately
    sit between two statements and being killed there is far worse than a
    request that hangs.

    Every connection is named for the process it belongs to and what it is
    for (`connection_name`).
    """
    connect_args = dict(config.db_connect_args)
    server_settings = {"application_name": application_name}
    timeout = config.db_idle_in_transaction_session_timeout
    if timeout is not None:
        server_settings["idle_in_transaction_session_timeout"] = timeout
    connect_args["server_settings"] = server_settings
    return connect_args


def migration_connect_args(config: SwitchConfig) -> dict[str, object]:
    """asyncpg connect args for the engine Alembic runs migrations on.

    The counterpart to `app_connect_args`: both start from
    `config.db_connect_args` and each adds the one server setting that is right
    for its side only. `lock_timeout` bounds how long a DDL statement waits for
    the lock it needs, which the application engine must not have — a request
    that waits a little for a busy row is normal there, and a query killed
    because it did is a user-visible error for no gain.

    Set on the connection rather than issued as a statement inside the
    migration because `migrations/env.py` runs the whole upgrade in one
    transaction: a `SET` there would be scoped to that transaction, which is
    fine, but it would also have to be re-issued by every other path that opens
    a migration connection. The connection is the one place all of them share.
    """
    connect_args = dict(config.db_connect_args)
    connect_args["server_settings"] = {"lock_timeout": config.db_migration_lock_timeout}
    return connect_args


def create_engine_from_config(
    config: SwitchConfig, application_name: str, **engine_kwargs: object
) -> AsyncEngine:
    connect_args = app_connect_args(config, application_name)
    override_connect_args = engine_kwargs.pop("connect_args", {})
    if isinstance(override_connect_args, dict):
        connect_args.update(override_connect_args)
    defaults: dict[str, object] = {
        "pool_size": config.db_pool_size,
        "max_overflow": config.db_max_overflow,
        "pool_recycle": config.db_pool_recycle,
        "pool_pre_ping": config.db_pool_pre_ping,
        "pool_timeout": config.db_pool_timeout,
        "connect_args": connect_args,
    }
    defaults.update(engine_kwargs)
    # A database error's text is what lands in the logs, so it must not carry
    # the bound values (emails, message text, tokens). They are still on the
    # exception as `.params` for anyone debugging in a shell. Every engine in
    # the service passes it (`test_hidden_parameters.py` checks).
    engine = create_async_engine(config.database_url, **defaults, hide_parameters=True)
    event.listen(engine.sync_engine, "checkout", _refuse_closed_connection)
    return _with_dead_peer_detection(engine, config)


def _refuse_closed_connection(dbapi_connection: Any, _record: Any, _proxy: Any) -> None:
    """Swap a pooled connection that is already closed for a fresh one.

    An anyio cancel scope re-delivers its cancellation at every await, so a
    request cancelled mid-query (its client went away) is cancelled again
    inside SQLAlchemy's invalidation of the connection. That unwinds before the
    pool record lets go of the connection, and the record is returned to the
    pool still holding it, closed. Raising `DisconnectionError` here makes the
    pool discard it and connect afresh rather than fail the next borrower.
    Free: `is_closed` reads local state, unlike the pre-ping's round trip.
    """
    if dbapi_connection.driver_connection.is_closed():
        raise DisconnectionError("pooled connection was already closed")


def create_unpooled_engine(config: SwitchConfig, application_name: str) -> AsyncEngine:
    """An engine for a connection that is held rather than borrowed.

    A `LISTEN` lives on one connection for the process's life. Every pool
    setting is either meaningless for that or actively harmful — recycling
    would drop the subscription, and the silence afterwards is indistinguishable
    from a quiet room — so it takes the connection arguments and none of the
    pooling.

    It does take the dead-peer socket options, and needs them more than the
    pool does. A pooled connection is checked out, used and pre-pinged, so a
    dead one is found the next time someone wants it; this one is only ever
    read from, and a server that vanishes without saying so leaves it silent
    and indistinguishable from a room where nobody is talking.
    """
    return _with_dead_peer_detection(
        create_async_engine(
            config.database_url,
            poolclass=NullPool,
            connect_args=app_connect_args(config, application_name),
            hide_parameters=True,
        ),
        config,
    )


def create_lease_engine(config: SwitchConfig, application_name: str) -> AsyncEngine:
    """An engine of one connection, for the writes that keep this process's
    lease (`process_lease.py`).

    Everything else in the process borrows from the shared pool, and when that
    pool is full a borrower waits out `DB_POOL_TIMEOUT` and fails. A lease
    renewal that fails that way a few times in a row lets the lease lapse, and
    a lapsed lease stops every piece of work this process owns and puts every
    agent and controller it holds offline: one overloaded part of the process
    takes the rest down with it. Seen on staging when agents reconnected after
    a pod loss (#1139) and on dev-abel under open Consoles (#1987). On a
    connection of its own, a renewal waits for nothing but the database.

    Pooled rather than opened per renewal, so a renewal costs one round trip,
    not a connection's handshake every few seconds. The same dead-peer options
    and closed-connection check as the shared pool, so after a failover the
    first renewal fails, the connection is replaced, and the retry goes
    through.
    """
    return create_engine_from_config(
        config, application_name, pool_size=1, max_overflow=0
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """The factory every session in the process comes from.

    `sync_session_class` is what puts the tenant checks on `Session.get`:
    `AsyncSession` does no ORM work of its own, it drives a synchronous
    `Session` underneath, and `get` answered from that session's identity map
    is the one read that reaches neither the row-level-security policy nor the
    `do_orm_execute` hook. See `db/tenant_session.TenantCheckedSession`.
    """
    return async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        sync_session_class=tenant_session.TenantCheckedSession,
    )
