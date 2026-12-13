import asyncio
import json
import logging

import pytest

from switch_core import logging_config
from switch_core.config import SwitchConfig
from switch_core.db.models import TENANT_ZERO_ID, TenantNotBoundError, require_tenant_id
from switch_core.logging_config import build_handler, configure_logging
from switch_core.logging_context import (
    CONTEXT_FIELDS,
    MCP_IDENTITY_DIAGNOSTICS,
    STRUCTURED_FIELDS,
    LogContextFilter,
    bind_log_context,
    current_log_context,
    log_context,
    unbind_log_context,
)
from switch_core.security_events import LOGGER_NAME as SECURITY_LOGGER_NAME
from switch_core.tenant_context import current_tenant_id, tenant_scope

BASE_ENV = {
    "DB_HOST": "localhost",
    "DB_PORT": "5432",
    "DB_USER": "postgres",
    "DB_PASSWORD": "secret",
    "DB_NAME": "switch",
    "MATRIX_SERVER_NAME": "switch.local",
    "AGENT_REGISTRATION_TOKEN": "token",
    "SECRET_KEYS": "test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "GATEWAY_ADMIN_EMAIL": "admin@example.com",
    "GATEWAY_ADMIN_PASSWORD": "pw",
}


def _config(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> SwitchConfig:
    for key in (*BASE_ENV, *overrides, *(k.upper() for k in overrides)):
        monkeypatch.delenv(key, raising=False)
    for key, value in {**BASE_ENV, **overrides}.items():
        monkeypatch.setenv(key.upper(), value)
    return SwitchConfig()  # type: ignore[call-arg]


class _Capture(logging.Handler):
    """Collects formatted lines from the handler under test."""

    def __init__(self, inner: logging.Handler) -> None:
        super().__init__()
        self.lines: list[str] = []
        self._inner = inner
        for filt in inner.filters:
            self.addFilter(filt)
        self.setFormatter(inner.formatter)

    def emit(self, record: logging.LogRecord) -> None:
        formatter = self.formatter
        assert formatter is not None
        self.lines.append(formatter.format(record))


@pytest.fixture
def json_lines(monkeypatch: pytest.MonkeyPatch):
    config = _config(monkeypatch, LOG_FORMAT="json", ENVIRONMENT="pilot")
    capture = _Capture(build_handler(config, "1.2.3", "core-0-abcd1234"))
    logger = logging.getLogger("switch_core.test.json")
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.handlers = [capture]
    yield logger, capture.lines
    logger.handlers = []


def _one(lines: list[str]) -> dict:
    assert len(lines) == 1
    parsed: dict = json.loads(lines[0])
    return parsed


def test_json_line_carries_tenant_without_anything_binding_it(json_lines) -> None:
    logger, lines = json_lines
    logger.info("hello")

    entry = _one(lines)
    assert entry["tenant_id"] == "default"
    assert entry["status"] == "info"
    assert entry["message"] == "hello"
    assert entry["service"] == "switch-core"
    assert entry["env"] == "pilot"
    assert entry["version"] == "1.2.3"
    assert entry["process_id"] == "core-0-abcd1234"
    assert entry["logger"]["name"] == "switch_core.test.json"
    assert "timestamp" in entry


def test_configured_tenant_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(monkeypatch, LOG_FORMAT="json", TENANT_ID="acme")
    capture = _Capture(build_handler(config, None, "core-0-abcd1234"))
    logger = logging.getLogger("switch_core.test.tenant")
    logger.propagate = False
    logger.handlers = [capture]

    logger.warning("careful")

    entry = _one(capture.lines)
    assert entry["tenant_id"] == "acme"
    assert "version" not in entry


def test_bound_context_appears_and_unbinds(json_lines) -> None:
    logger, lines = json_lines

    with log_context(request_id="req-1", agent_id="agent-1"):
        logger.info("inside")
    logger.info("outside")

    inside, outside = (json.loads(line) for line in lines)
    assert inside["request_id"] == "req-1"
    assert inside["agent_id"] == "agent-1"
    assert "request_id" not in outside
    assert "agent_id" not in outside


def test_inner_bind_inherits_outer_fields(json_lines) -> None:
    logger, lines = json_lines

    with log_context(request_id="req-1"):
        with log_context(user_id="user-1"):
            logger.info("nested")

    entry = _one(lines)
    assert entry["request_id"] == "req-1"
    assert entry["user_id"] == "user-1"


def test_context_reaches_a_spawned_task(json_lines) -> None:
    logger, lines = json_lines

    async def scenario() -> None:
        with log_context(request_id="req-1"):
            await asyncio.gather(asyncio.create_task(_log_in_task(logger)))

    asyncio.run(scenario())

    assert _one(lines)["request_id"] == "req-1"


async def _log_in_task(logger: logging.Logger) -> None:
    logger.info("from a task")


def test_exception_is_rendered_as_error_fields(json_lines) -> None:
    logger, lines = json_lines

    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logger.exception("failed")

    entry = _one(lines)
    assert entry["error"]["kind"] == "RuntimeError"
    assert entry["error"]["message"] == "boom"
    assert "RuntimeError: boom" in entry["error"]["stack"]


def test_unserialisable_value_does_not_lose_the_line(json_lines) -> None:
    logger, lines = json_lines

    logger.info("value=%s", object())

    assert "value=<object object at" in _one(lines)["message"]


def test_text_format_shows_the_context(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(monkeypatch, LOG_FORMAT="text")
    capture = _Capture(build_handler(config, "1.2.3", "core-0-abcd1234"))
    logger = logging.getLogger("switch_core.test.text")
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.handlers = [capture]

    with log_context(request_id="req-1"):
        logger.info("hello")
    logger.info("plain")

    with_context, without = capture.lines
    assert (
        "[process_id=core-0-abcd1234 tenant_id=default request_id=req-1] hello"
        in with_context
    )
    assert "[process_id=core-0-abcd1234 tenant_id=default] plain" in without


def test_a_third_party_logger_gets_the_same_fields(monkeypatch: pytest.MonkeyPatch):
    """The filter is on the handler, so library records carry the fields too."""
    config = _config(monkeypatch, LOG_FORMAT="json")
    capture = _Capture(build_handler(config, None, "core-0-abcd1234"))
    logger = logging.getLogger("uvicorn.access")
    logger.propagate = False
    logger.handlers = [capture]

    with log_context(request_id="req-1"):
        logger.warning("GET /health 200")

    entry = _one(capture.lines)
    assert entry["tenant_id"] == "default"
    assert entry["request_id"] == "req-1"

    logger.handlers = []


def test_binding_an_unknown_field_is_an_error() -> None:
    with pytest.raises(ValueError, match="Unknown log context field"):
        bind_log_context(session_id="session-1")  # type: ignore[call-arg]


def test_a_room_can_be_bound_and_reaches_the_record() -> None:
    """A room is the unit almost every support question arrives in — "this room
    stopped relaying" — and it used to be rejected here, so the only way to
    follow one was to grep for an id that appeared in some messages' text and
    not others. It is a log field rather than a metric attribute on purpose:
    unbounded, and belonging to one tenant."""
    token = bind_log_context(room_id="room-1")
    try:
        assert current_log_context().room_id == "room-1"
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "m", None, None)
        LogContextFilter(default_tenant_id="default").filter(record)
        assert record.room_id == "room-1"  # type: ignore[attr-defined]
    finally:
        unbind_log_context(token)


def test_unbind_restores_the_previous_context() -> None:
    token = bind_log_context(request_id="req-1")
    assert current_log_context().request_id == "req-1"
    unbind_log_context(token)
    assert current_log_context().request_id is None


def test_a_record_that_missed_the_filter_still_formats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A formatter must not raise on a record from a handler without the filter."""
    config = _config(monkeypatch, LOG_FORMAT="json")
    handler = build_handler(config, None, "core-0-abcd1234")
    formatter = handler.formatter
    assert formatter is not None
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "bare", args=(), exc_info=None
    )

    entry = json.loads(formatter.format(record))

    assert not set(CONTEXT_FIELDS) & set(entry)


def test_filter_stamps_every_field(monkeypatch: pytest.MonkeyPatch) -> None:
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "m", args=(), exc_info=None
    )
    fields = {name: f"{name}-value" for name in CONTEXT_FIELDS if name != "tenant_id"}

    with log_context(**fields):
        LogContextFilter("acme").filter(record)

    assert record.tenant_id == "acme"
    for name, value in fields.items():
        assert getattr(record, name) == value, name


def test_the_bridge_side_reaches_a_json_line(json_lines) -> None:
    logger, lines = json_lines

    with log_context(bridge="collaboration", platform="slack"):
        logger.info("[BRIDGE-IN] message")

    entry = _one(lines)
    assert entry["bridge"] == "collaboration"
    assert entry["platform"] == "slack"


def test_the_console_rides_alongside_the_user_in_json(json_lines) -> None:
    logger, lines = json_lines

    with log_context(user_id="admin", console_id="c-1", console_name="bob@vm"):
        logger.info("stopped the stack")

    entry = _one(lines)
    assert entry["user_id"] == "admin"
    assert entry["console_id"] == "c-1"
    assert entry["console_name"] == "bob@vm"


def test_bound_tenant_beats_the_deployment_default() -> None:
    """Phase 1 binds a real tenant per request; the default is only a fallback."""
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "m", args=(), exc_info=None
    )

    with log_context(tenant_id="tenant-b"):
        LogContextFilter("default").filter(record)

    assert record.tenant_id == "tenant-b"


class TestTheLogAgreesWithTheDatabase:
    """A line must not name a tenant other than the one being written.

    Background work binds its tenant through `tenant_context`, not through
    `log_context` — and that is the binding `db/tenant_session.py` turns into
    `set_config('app.tenant_id')`, so it is where the rows go. The filter
    ignored it, so the startup seeding wrote into tenant zero's uuid and
    logged `tenant_id=default`. That is not a shorter spelling of the same
    thing: it names a different tenant, and one that appears in no table.
    """

    def test_the_tenant_the_transaction_writes_is_the_one_logged(self) -> None:
        record = logging.LogRecord(
            "x", logging.INFO, __file__, 1, "m", args=(), exc_info=None
        )

        with tenant_scope(TENANT_ZERO_ID):
            # The value a scoped column's default would stamp on a row written
            # right here — read from the same place, so the two cannot drift.
            written = require_tenant_id()
            LogContextFilter("default").filter(record)

        assert record.tenant_id == written

    def test_a_request_binding_still_wins_over_it(self) -> None:
        """`gateway/auth.py` binds both and they agree. If they ever did not,
        the one the request resolved is the caller's own and is the more
        specific answer."""
        record = logging.LogRecord(
            "x", logging.INFO, __file__, 1, "m", args=(), exc_info=None
        )

        with tenant_scope(TENANT_ZERO_ID), log_context(tenant_id="tenant-b"):
            LogContextFilter("default").filter(record)

        assert record.tenant_id == "tenant-b"

    def test_with_nothing_bound_the_placeholder_stands(self) -> None:
        """And it is safe for it to, because nothing scoped can be written
        from here: `require_tenant_id` raises rather than choosing a tenant.
        So the placeholder contradicts no row."""
        record = logging.LogRecord(
            "x", logging.INFO, __file__, 1, "m", args=(), exc_info=None
        )

        assert current_tenant_id() is None
        LogContextFilter("default").filter(record)

        assert record.tenant_id == "default"
        with pytest.raises(TenantNotBoundError):
            require_tenant_id()

    def test_the_placeholder_is_not_a_real_tenant_id(self) -> None:
        """Naming tenant zero here would file every unattributed line under a
        real customer's id, which is worse than saying nothing at all."""
        assert SwitchConfig.model_fields["tenant_id"].default != TENANT_ZERO_ID


@pytest.mark.parametrize("format", ["text", "json"])
def test_access_logs_remove_authorization_query_parameters(monkeypatch, format):
    config = _config(monkeypatch, LOG_FORMAT=format)
    capture = _Capture(build_handler(config, None, "core-0-abcd1234"))
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1",
            "GET",
            "/gateway/provider-connections/github/callback?code=SYNTHETIC-CODE&state=SYNTHETIC-STATE",
            "1.1",
            200,
        ),
        None,
    )
    capture.handle(record)
    assert len(capture.lines) == 1
    assert "/gateway/provider-connections/github/callback" in capture.lines[0]
    assert "SYNTHETIC" not in capture.lines[0]


def test_root_handler_redacts_identity_diagnostics(monkeypatch) -> None:
    """The MCP SDK logs raw vendor messages on the root logger."""
    config = _config(monkeypatch, LOG_FORMAT="json")
    capture = _Capture(build_handler(config, None, "core-0-abcd1234"))
    logger = logging.getLogger("example.sdk")
    logger.propagate = False
    logger.handlers = [capture]
    active = MCP_IDENTITY_DIAGNOSTICS.set(True)
    try:
        logger.warning("vendor-marker %s", "example-bearer-value")
    finally:
        MCP_IDENTITY_DIAGNOSTICS.reset(active)
    logger.warning("vendor-marker outside")
    logger.handlers = []
    assert len(capture.lines) == 2
    assert "vendor-marker" not in capture.lines[0]
    assert "example-bearer-value" not in capture.lines[0]
    assert "vendor-marker outside" in capture.lines[1]


def test_a_structured_group_is_rendered_as_an_object(json_lines) -> None:
    logger, lines = json_lines

    with log_context(room_id="room-1", decision_id="d-1"):
        logger.info(
            "Decision routing: outcome=delivered",
            extra={
                STRUCTURED_FIELDS: {
                    "decision": {"outcome": "delivered", "candidates": 2}
                }
            },
        )

    line = _one(lines)
    assert line["decision"] == {"outcome": "delivered", "candidates": 2}
    assert line["room_id"] == "room-1"
    assert line["decision_id"] == "d-1"


def test_a_structured_group_never_replaces_a_standard_field(json_lines) -> None:
    logger, lines = json_lines

    logger.info("hello", extra={STRUCTURED_FIELDS: {"message": {"forged": True}}})

    assert _one(lines)["message"] == "hello"


def test_a_line_without_a_structured_group_is_unchanged(json_lines) -> None:
    logger, lines = json_lines

    logger.info("plain")

    assert "decision" not in _one(lines)


def test_turning_switch_core_down_does_not_silence_the_security_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(monkeypatch, switch_log_level="WARNING")
    monkeypatch.setattr(logging_config, "_configured", False)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        configure_logging(config, None, "p")
        assert logging.getLogger(SECURITY_LOGGER_NAME).isEnabledFor(logging.INFO)
        assert not logging.getLogger("switch_core.other").isEnabledFor(logging.INFO)
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        logging.getLogger("switch_core").setLevel(logging.NOTSET)
        logging.getLogger(SECURITY_LOGGER_NAME).setLevel(logging.NOTSET)


def test_raw_platform_events_stay_out_of_a_debug_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """At LOG_LEVEL=DEBUG, the Slack and Discord SDKs' raw-event DEBUG lines
    (which would carry a submitted secret form) are not written, even when a
    level is set on those loggers after logging was configured."""
    config = _config(monkeypatch, log_level="DEBUG", switch_log_level="DEBUG")
    monkeypatch.setattr(logging_config, "_configured", False)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        configure_logging(config, None, "p")
        slack = logging.getLogger("slack_sdk.socket_mode.aiohttp")
        gateway = logging.getLogger("discord.gateway")
        slack.debug("Received message (type: TEXT, data: example-raw-slack)")
        gateway.debug("WebSocket Event: %s", "example-raw-discord")
        gateway.setLevel(logging.DEBUG)
        gateway.debug("WebSocket Event: %s", "example-raw-discord-again")
        gateway.info("connected")
        logging.getLogger("switch_core.example").debug("switch debug")
        written = capsys.readouterr().err
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        logging.getLogger("switch_core").setLevel(logging.NOTSET)
        logging.getLogger(SECURITY_LOGGER_NAME).setLevel(logging.NOTSET)
        for name in logging_config.RAW_EVENT_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)

    assert "example-raw" not in written
    assert "connected" in written and "switch debug" in written
