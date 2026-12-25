"""A managed agent whose controller is connected but gave up on its agent
host. The controller counts as live, so no "offline" notice was ever posted,
and the message reached nobody (22-23 Oct: "Agent host failed too
often; it stays down until restarted", messages unanswered for 240 s and
counting while the machine showed online). Driven through `decide_message`
and `_after_message`, the path a mention takes."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, AgentController, TenantMember, User
from switch_core.delivery import recipient as recipient_module
from switch_core.delivery.recipient import AgentRecipient
from tests.switch_core.delivery.test_no_session_reply_threading import (
    _deliver,
    _event,
    _fake_self,
    _Recorder,
)

GAVE_UP = (
    "I can't reply right now. I stopped after failing to start several times. "
    "My owner (@owner) can restart me from Your Agents in Switch Console. "
    "I've kept your message, so there's no need to send it again. I'll answer "
    "when I'm back."
)


def _connected_managed_agent(
    send_message: _Recorder,
    *,
    bound: bool = True,
    failure: str | None = "internal",
    failures: list[str | None] | None = None,
) -> tuple[SimpleNamespace, list[str]]:
    """`failures`, when given, is what the controller reports at each
    message in turn; otherwise it reports `failure` every time."""
    fake = _fake_self(send_message)
    reads: list[str] = []

    async def _is_available(_session: object, _agent: object, _room_id: str) -> bool:
        return True  # its controller is connected

    async def _agent_host_failure(controller_id: str) -> str | None:
        reads.append(controller_id)
        return failures.pop(0) if failures is not None else failure

    async def owner_handle_in(*_args: object) -> str | None:
        return "owner"

    binding = SimpleNamespace(
        controller_id="controller-1", controller_name="laptop", running=True
    )
    fake._is_available = _is_available
    fake._agent_host_failure = _agent_host_failure
    fake.owner_handle_in = owner_handle_in
    fake._connections = SimpleNamespace(
        controllers=SimpleNamespace(
            is_bound=lambda _agent_id: bound,
            binding=lambda _agent_id: binding if bound else None,
        )
    )
    fake._controller_host_failed_reply = (
        AgentRecipient._controller_host_failed_reply.__get__(fake)
    )
    return fake, reads


@pytest.mark.asyncio
async def test_a_connected_agent_whose_host_gave_up_tells_the_room() -> None:
    send_message = _Recorder()
    fake, reads = _connected_managed_agent(send_message)
    await _deliver(fake, _event(thread_id=None))

    assert reads == ["controller-1"]
    assert len(send_message.calls) == 1
    assert send_message.calls[0]["body"] == f"@louisa {GAVE_UP}"


@pytest.mark.asyncio
async def test_any_other_failure_names_no_cure_but_says_the_message_is_kept() -> None:
    send_message = _Recorder()
    fake, _reads = _connected_managed_agent(
        send_message, failure="provider_login_expired"
    )
    await _deliver(fake, _event(thread_id=None))

    assert send_message.calls[0]["body"] == (
        "@louisa I can't reply right now. I'm not running on my machine. "
        "My owner (@owner) can see why on "
        f"[my page](switchdash://open/agent/{fake.agent.id}?tab=settings). I've kept "
        "your message, so there's no need to send it again. I'll answer when I'm back."
    )


@pytest.mark.asyncio
async def test_a_connected_agent_whose_host_is_running_gets_no_notice() -> None:
    send_message = _Recorder()
    fake, reads = _connected_managed_agent(send_message, failure=None)
    await _deliver(fake, _event(thread_id=None))

    assert reads == ["controller-1"]
    assert send_message.calls == []


@pytest.mark.usefixtures("box_cluster_off")
@pytest.mark.asyncio
async def test_without_a_box_cluster_a_host_failure_still_tells_the_room() -> None:
    """A server with no box cluster, whose agents run on controllers people
    installed themselves: a host that gave up is told to the room all the
    same, or the message reaches nobody and nobody hears why."""
    send_message = _Recorder()
    fake, reads = _connected_managed_agent(send_message)
    await _deliver(fake, _event(thread_id=None))

    assert reads == ["controller-1"]
    assert len(send_message.calls) == 1
    assert send_message.calls[0]["body"] == f"@louisa {GAVE_UP}"


@pytest.mark.usefixtures("box_cluster_off")
@pytest.mark.asyncio
async def test_without_a_box_cluster_a_running_host_gets_no_notice() -> None:
    send_message = _Recorder()
    fake, reads = _connected_managed_agent(send_message, failure=None)
    await _deliver(fake, _event(thread_id=None))

    assert reads == ["controller-1"]
    assert send_message.calls == []


@pytest.mark.asyncio
async def test_an_agent_no_controller_runs_is_not_read_for_a_failure() -> None:
    send_message = _Recorder()
    fake, reads = _connected_managed_agent(send_message, bound=False)
    await _deliver(fake, _event(thread_id=None))

    assert reads == []
    assert send_message.calls == []


async def test_the_failure_is_read_from_the_agents_own_entry_in_its_controllers_report(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Against real Postgres: the stored report the controller sent, with the
    That failure for one agent and a healthy entry for another."""
    async with session_factory() as session:
        owner = User(
            name="ada", email=f"ada-{uuid.uuid4().hex[:6]}@example.invalid", role="user"
        )
        session.add(owner)
        await session.flush()
        session.add(
            TenantMember(tenant_id=TENANT_ZERO_ID, user_id=owner.id, role="member")
        )
        controller = AgentController(owner_id=owner.id, name="laptop", kind="console")
        session.add(controller)
        await session.flush()
        controller.status = {
            "agents": [
                {
                    "agent_id": "gave-up",
                    "process": "failed",
                    "attached": False,
                    "reason": "internal",
                    "detail": "The shared SDK watcher is already running.",
                },
                {"agent_id": "healthy", "process": "running", "attached": True},
            ]
        }
        controller_id = controller.id
        await session.commit()

    def recipient(agent_id: str) -> SimpleNamespace:
        ns = SimpleNamespace(
            agent=SimpleNamespace(id=agent_id),
            session_factory=session_factory,
            tenant_id=TENANT_ZERO_ID,
        )
        ns._agent_host_failure = AgentRecipient._agent_host_failure.__get__(ns)
        return ns

    assert await recipient("gave-up")._agent_host_failure(controller_id) == "internal"
    assert await recipient("healthy")._agent_host_failure(controller_id) is None
    assert await recipient("unreported")._agent_host_failure(controller_id) is None
    assert await recipient("gave-up")._agent_host_failure(str(uuid.uuid4())) is None


WAITING = (
    "I'm waiting for my owner (@owner) to allow me on **laptop**, so I can't "
    "reply yet. They can see what to allow on "
    "[my page](switchdash://open/agent/{agent_id}?tab=settings). I've kept your "
    "message, so there's no need to send it again. I'll answer once I'm allowed."
)


@pytest.fixture
def nobody_told_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recipient_module, "_waiting_to_be_allowed", set())


@pytest.mark.usefixtures("nobody_told_yet")
@pytest.mark.asyncio
async def test_an_agent_waiting_to_be_allowed_says_so_once() -> None:
    """A device that has not allowed the agent's folder yet (the controller's
    `not_allowed_on_device`): the room is told what its owner has to do, once,
    and the messages after it are kept without saying it again."""
    send_message = _Recorder()
    fake, reads = _connected_managed_agent(
        send_message, failure=recipient_module.NOT_ALLOWED_ON_DEVICE
    )
    for _ in range(3):
        await _deliver(fake, _event(thread_id=None))

    assert reads == ["controller-1"] * 3
    assert [call["body"] for call in send_message.calls] == [
        f"@louisa {WAITING.format(agent_id=fake.agent.id)}"
    ]


@pytest.mark.usefixtures("nobody_told_yet")
@pytest.mark.asyncio
async def test_it_is_told_again_once_the_agent_ran_or_failed_another_way() -> None:
    not_allowed = recipient_module.NOT_ALLOWED_ON_DEVICE
    send_message = _Recorder()
    fake, _reads = _connected_managed_agent(
        send_message,
        failures=[not_allowed, None, not_allowed, "internal", not_allowed],
    )
    for _ in range(5):
        await _deliver(fake, _event(thread_id=None))

    waiting = f"@louisa {WAITING.format(agent_id=fake.agent.id)}"
    assert [call["body"] for call in send_message.calls] == [
        waiting,
        waiting,
        f"@louisa {GAVE_UP}",
        waiting,
    ]


@pytest.mark.usefixtures("nobody_told_yet")
@pytest.mark.asyncio
async def test_an_older_controller_s_definition_invalid_is_told_as_before() -> None:
    """A controller from before `not_allowed_on_device` reports the same
    refusal as `definition_invalid`: the room hears today's reply, on every
    message."""
    send_message = _Recorder()
    fake, _reads = _connected_managed_agent(send_message, failure="definition_invalid")
    for _ in range(2):
        await _deliver(fake, _event(thread_id=None))

    not_running = (
        "@louisa I can't reply right now. I'm not running on my machine. "
        "My owner (@owner) can see why on "
        f"[my page](switchdash://open/agent/{fake.agent.id}?tab=settings). I've kept "
        "your message, so there's no need to send it again. I'll answer when I'm back."
    )
    assert [call["body"] for call in send_message.calls] == [not_running] * 2
