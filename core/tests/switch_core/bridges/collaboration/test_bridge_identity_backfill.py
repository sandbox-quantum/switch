"""Agent identity provisioning must not hold up the bridge coming online.

Provisioning is one platform call per agent, and a rate-limited platform turns
that into minutes of mostly waiting. Awaiting it inside start() would delay the
bridge, every other bridge queued behind it, and any request that restarts one.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore


class _FakeAdapter:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    def set_linked_member_check(self, check: Any) -> None: ...

    def set_channel_migration_handler(self, handler: Any) -> None:
        pass

    def set_channel_type_handler(self, handler: Any) -> None:
        pass

    def set_channel_rename_handler(self, handler: Any) -> None:
        pass

    def set_user_left_handler(self, handler: Any) -> None:
        pass

    def set_member_sync_hooks(self, **hooks: Any) -> None:
        pass

    def set_agent_presentation_resolver(self, resolver: Any) -> None:
        pass

    def set_interaction_handler(self, handler: Any) -> None:
        pass

    def set_secret_answer_handler(self, handler: Any) -> None:
        pass

    def set_activity_resolver(self, resolver: Any) -> None:
        pass

    def set_takeback_handlers(self, **handlers: Any) -> None:
        return None

    def set_reaction_handler(self, handler: Any) -> None:
        return None

    def set_post_refused_handler(self, handler: Any) -> None:
        return None

    async def start(self, **kwargs: Any) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


def _core(provision: Any) -> tuple[CollaborationCore, _FakeAdapter]:
    """A CollaborationCore with everything start() touches stubbed but the task logic."""
    core = object.__new__(CollaborationCore)
    adapter = _FakeAdapter()
    core._bridge_type = "slack"  # type: ignore[attr-defined]
    core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
    core._bridge_display_name = "Test workspace"  # type: ignore[attr-defined]
    core._adapter = adapter  # type: ignore[attr-defined]
    core._identity_task = None  # type: ignore[attr-defined]
    core._identities_stale = True  # type: ignore[attr-defined]
    core._identities_owed = set()  # type: ignore[attr-defined]
    core._agent_view = None  # type: ignore[attr-defined]
    core._channel_type_refresh_task = None  # type: ignore[attr-defined]
    core._connection_notice_task = None  # type: ignore[attr-defined]
    core._member_sync_tasks = set()  # type: ignore[attr-defined]
    core._member_sync_pending = {}  # type: ignore[attr-defined]
    core._member_sync_everything = False  # type: ignore[attr-defined]
    core._member_sync_running = False  # type: ignore[attr-defined]

    async def _noop() -> None:
        return None

    core._load_channel_map = _noop  # type: ignore[assignment]
    core._load_existing_human_actors = _noop  # type: ignore[assignment]
    core._ensure_channel_captures = _noop  # type: ignore[assignment]
    core._refresh_channel_types = _noop  # type: ignore[assignment]
    core._run_connection_notices = _noop  # type: ignore[assignment]
    core._handle_channel_migrated = None  # type: ignore[attr-defined]
    core._agent_presentation = None  # type: ignore[attr-defined]
    core._handle_inbound_message = None  # type: ignore[attr-defined]
    core._handle_inbound_command = None  # type: ignore[attr-defined]
    core._handle_agent_joined_channel = None  # type: ignore[attr-defined]
    core._handle_user_joined_channel = None  # type: ignore[attr-defined]
    core._handle_app_joined_channel = None  # type: ignore[attr-defined]
    core._create_agent_identities = provision  # type: ignore[assignment]
    return core, adapter


async def test_start_returns_without_waiting_for_provisioning() -> None:
    finished = False

    async def _slow_provision() -> None:
        nonlocal finished
        await asyncio.sleep(30)
        finished = True

    core, adapter = _core(_slow_provision)

    await asyncio.wait_for(core.start(), timeout=1)

    assert adapter.started
    assert not finished
    assert core._identity_task is not None
    await core.stop()


async def test_stop_cancels_provisioning_in_flight() -> None:
    """A bridge being torn down must not leave work running against the
    platform on its behalf."""
    started = asyncio.Event()

    async def _slow_provision() -> None:
        started.set()
        await asyncio.sleep(30)

    core, _ = _core(_slow_provision)

    await core.start()
    task = core._identity_task
    await asyncio.wait_for(started.wait(), timeout=1)
    await core.stop()

    assert task is not None
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()
    assert core._identity_task is None


async def test_a_failure_is_logged_rather_than_swallowed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """create_task discards whatever the coroutine raises, so anything escaping
    the per-agent handling would otherwise vanish without trace."""

    async def _explode() -> None:
        raise RuntimeError("provisioning blew up")

    core, _ = _core(_explode)

    with caplog.at_level("ERROR"):
        await core.start()
        task = core._identity_task
        assert task is not None
        await task

    assert any(
        "identity provisioning stopped unexpectedly" in r.getMessage()
        for r in caplog.records
    )
    await core.stop()


async def test_stop_stops_the_activity_publisher() -> None:
    events: list[str] = []

    class Publisher:
        def start(self) -> None:
            events.append("started")

        async def stop(self) -> None:
            events.append("stopped")

        async def activity_shown_at(self, channel_id: str, ref: str) -> None:
            return None

    async def provision():
        pass

    core, _ = _core(provision)
    core._activity_publisher = Publisher()  # type: ignore[assignment]
    await core.start()
    await core.stop()
    assert events == ["started", "stopped"]


async def test_attach_reprovision_does_not_overwrite_a_running_task() -> None:
    """A shared bridge re-provisions when its connection attaches, but must not
    replace a start-time run still in flight: the run spends most of its life in
    the agent read before the per-agent loop, so an attach then would otherwise
    spawn a second provisioner (two concurrent create_agent_identity calls can
    double a role) and orphan the handle stop() cancels."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_provision() -> None:
        started.set()
        await release.wait()

    core, _ = _core(_slow_provision)
    core._identity_task = asyncio.create_task(core._run_agent_identities())
    await asyncio.wait_for(started.wait(), timeout=1)
    running = core._identity_task

    core._provision_identities_on_attach()

    assert core._identity_task is running  # not overwritten while live
    release.set()
    await core.stop()


async def test_attach_reprovision_runs_when_no_task_is_live() -> None:
    """The usual case: no run is going (a shared bridge skips the start-time
    run while unattached), so attaching spawns a fresh provisioning run."""
    runs = 0
    done = asyncio.Event()

    async def _provision() -> None:
        nonlocal runs
        runs += 1
        done.set()

    core, _ = _core(_provision)
    core._identity_task = None

    core._provision_identities_on_attach()
    await asyncio.wait_for(done.wait(), timeout=1)

    assert runs == 1
    assert core._identity_task is not None
    await core.stop()


class _SharedAdapter(_FakeAdapter):
    """A bridge on its platform's shared connection, attached after it starts."""

    def __init__(self) -> None:
        super().__init__()
        self.connection: object | None = None
        self._on_attached: Any = None

    def set_on_attached(self, callback: Any) -> None:
        self._on_attached = callback

    def attach_shared_connection(self, connection: object) -> None:
        self.connection = connection
        if self._on_attached is not None:
            self._on_attached()

    def awaiting_shared_connection(self) -> bool:
        return self.connection is None


async def test_a_shared_bridge_provisions_once_attached_rather_than_at_start() -> None:
    """Started before the shared connection is up, every agent's call would
    fail, each logged, and attaching provisions them all anyway."""
    runs = 0
    done = asyncio.Event()

    async def _provision() -> None:
        nonlocal runs
        runs += 1
        done.set()

    core, _ = _core(_provision)
    adapter = _SharedAdapter()
    core._adapter = adapter  # type: ignore[assignment]

    await core.start()
    await asyncio.sleep(0)
    assert core._identity_task is None
    assert runs == 0

    adapter.attach_shared_connection(object())
    await asyncio.wait_for(done.wait(), timeout=1)
    assert runs == 1
    await core.stop()


class _NoticeAdapter(_SharedAdapter):
    """A shared bridge whose posts fail until it is attached, as Discord's do."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[str] = []

    async def admin_message(self, channel_id: str, content: str) -> str:
        if self.connection is None:
            raise RuntimeError("not attached to the shared connection yet")
        self.posts.append(channel_id)
        return f"ts-{channel_id}"


class _NoticeSession:
    def __init__(self, store: _NoticeStore) -> None:
        self._store = store
        self.claimed: list[str] = []

    async def __aenter__(self) -> _NoticeSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        self._store.told.update(self.claimed)

    async def rollback(self) -> None:
        self.claimed.clear()


class _NoticeStore:
    def __init__(self, owed: list[str]) -> None:
        self.owed = owed
        self.told: set[str] = set()

    async def unannounced_channels(self, session: Any, bridge_id: str) -> list[str]:
        return [c for c in self.owed if c not in self.told]

    async def claim(
        self, session: _NoticeSession, bridge_id: str, channel: str
    ) -> bool:
        if channel in self.told:
            return False
        session.claimed.append(channel)
        return True


async def test_a_shared_bridge_tells_owed_channels_once_attached_rather_than_at_start(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started before the shared connection is up, every owed channel's notice
    would fail to post, each logged, and stay owed until the next start."""
    from switch_core.bridges.collaboration import collaboration_core

    monkeypatch.setattr(collaboration_core, "CONNECTION_NOTICE_SPACING_SECONDS", 0)

    async def _provision() -> None:
        return None

    core, _ = _core(_provision)
    adapter = _NoticeAdapter()
    store = _NoticeStore(["C1", "C2"])
    core._adapter = adapter  # type: ignore[assignment]
    core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
    core._bridge_tenant_id = "tenant-1"  # type: ignore[attr-defined]
    core._channel_connection_notice_store = store  # type: ignore[attr-defined]
    core._session_factory = lambda: _NoticeSession(store)  # type: ignore[attr-defined]
    del core._run_connection_notices  # the real one, not `_core`'s stub
    member_passes = 0

    async def _live_channel_ids() -> list[str]:
        nonlocal member_passes
        member_passes += 1
        return []

    core._live_channel_ids = _live_channel_ids  # type: ignore[method-assign]

    with caplog.at_level("INFO"):
        await core.start()
        for _ in range(5):
            await asyncio.sleep(0)
    assert "Could not tell" not in caplog.text
    assert adapter.posts == []
    assert member_passes == 0
    assert core._connection_notice_task is None

    adapter.attach_shared_connection(object())
    task = core._connection_notice_task
    assert task is not None
    await asyncio.wait_for(task, timeout=1)
    assert adapter.posts == ["C1", "C2"]
    assert store.told == {"C1", "C2"}
    assert member_passes == 1
    assert "Could not tell" not in caplog.text
    await core.stop()


async def test_failed_identity_sync_retries_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from switch_core.bridges.collaboration import collaboration_core

    monkeypatch.setattr(collaboration_core, "_IDENTITY_RETRY_DELAYS", (0.01, 0.02))
    attempts = 0

    async def _provision() -> bool:
        nonlocal attempts
        attempts += 1
        return attempts < 2

    core, _ = _core(_provision)
    await core.start()
    task = core._identity_task
    assert task is not None
    await asyncio.wait_for(task, timeout=1)

    assert attempts == 2
    await core.stop()


async def test_failed_identity_sync_stops_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from switch_core.bridges.collaboration import collaboration_core

    monkeypatch.setattr(collaboration_core, "_IDENTITY_RETRY_DELAYS", (0.01, 0.01))
    attempts = 0

    async def _always_fail() -> bool:
        nonlocal attempts
        attempts += 1
        return True

    core, _ = _core(_always_fail)
    await core.start()
    task = core._identity_task
    assert task is not None
    await asyncio.wait_for(task, timeout=1)

    assert attempts == 3
    await core.stop()


async def test_attach_wakes_a_sleeping_identity_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from switch_core.bridges.collaboration import collaboration_core

    monkeypatch.setattr(collaboration_core, "_IDENTITY_RETRY_DELAYS", (30.0,))
    attempts = 0
    first_done = asyncio.Event()

    async def _provision() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            first_done.set()
            return True
        return False

    core, _ = _core(_provision)
    await core.start()
    await asyncio.wait_for(first_done.wait(), timeout=1)
    await asyncio.sleep(0)

    core._provision_identities_on_attach()
    task = core._identity_task
    assert task is not None
    await asyncio.wait_for(task, timeout=1)

    assert attempts == 2
    await core.stop()


async def test_read_back_unblocks_after_first_pass_during_retry_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from switch_core.bridges.collaboration import collaboration_core

    monkeypatch.setattr(collaboration_core, "_IDENTITY_RETRY_DELAYS", (30.0,))
    first_pass_ran = False
    read_back_done = asyncio.Event()

    class _ReadBackAdapter(_FakeAdapter):
        listens_through_agent_identities = True
        listening_settles_seconds = 0.0
        sends_missed_events_again = False

        def listening(self) -> bool:
            return True

        async def read_back(self, since: datetime, channel_ids: Any) -> int:
            return 0

    async def _fail_once() -> bool:
        nonlocal first_pass_ran
        first_pass_ran = True
        return True

    async def _until_listening(_adapter: Any) -> bool:
        return True

    async def _read_back_now(_since: datetime, *, margin: Any = None) -> None:
        read_back_done.set()

    core, _ = _core(_fail_once)
    core._adapter = _ReadBackAdapter()  # type: ignore[assignment]
    core._active = True  # type: ignore[attr-defined]
    core._sync_members_soon = lambda _: None  # type: ignore[method-assign]
    core._until_listening = _until_listening  # type: ignore[method-assign]
    core._read_back_now = _read_back_now  # type: ignore[method-assign]
    core._let_held_go = lambda: None  # type: ignore[method-assign]
    core.read_back_from(datetime.now(UTC))

    await core.start()
    await asyncio.wait_for(read_back_done.wait(), timeout=1)

    assert first_pass_ran
    assert core._identity_task is not None
    assert not core._identity_task.done()
    await core.stop()
