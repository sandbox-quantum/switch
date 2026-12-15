"""Deleting your own account while its cloud machine is still being removed
(`DELETE /auth/me`), and what the deletion check tells the dialog about it.

The account's cloud machine goes first; while that is still under way the
deletion deletes nothing else and says it is waiting. Today's web dialog asks
with `progress=1` and gets 200 `finished: false`, asking again by itself; any
older client gets a 409 with the same words, so none reports a deletion that
hasn't happened. Against a real database, with the services
`test_account_deletion.py` fakes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.deletion import AccountDeletion, AccountDeletionWaiting
from switch_core.db.models import TENANT_ZERO_ID, CloudMachine, User
from tests.switch_core.gateway.test_account_deletion_check import (
    _app,
    _client,
    _people,
)

WAITING = (
    "Your cloud box and its files are still being removed. Ask again shortly to finish."
)
EMAIL = "leaving@example.invalid"
# What the deletion names for logs and the operator: never in the answer.
LEFT_ID = "k1-0123456789abcdef"


def _still_removing(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The deletion answering that its cloud machine is still being removed,
    as the shared teardown step does, having changed nothing of the account."""
    asked: list[str] = []
    waiting = AccountDeletionWaiting

    async def delete(
        self, session, user, workspaces, *, actor_id, delete_messages=False
    ):  # type: ignore[no-untyped-def]
        asked.append(user.id)
        raise waiting(WAITING, [f"box {LEFT_ID}: disk not yet removed"])

    monkeypatch.setattr(AccountDeletion, "delete", delete)
    return asked


async def _exists(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> bool:
    async with session_factory() as session:
        return await session.get(User, user_id) is not None


async def test_with_progress_a_waiting_deletion_answers_finished_false_and_keeps_the_account(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, member = await _people(session_factory)
    asked = _still_removing(monkeypatch)
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.request(
            "DELETE", "/auth/me", params={"progress": "1"}, json={"email": EMAIL}
        )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": False,
        "finished": False,
        "waiting": WAITING,
        "end_session_url": None,
    }
    assert LEFT_ID not in response.text
    # Still signed in: nothing was deleted, so the cookie stays.
    assert "switch_auth" not in response.headers.get("set-cookie", "")
    assert asked == [member]
    assert await _exists(session_factory, member)


async def test_without_progress_a_waiting_deletion_is_a_409_so_no_old_client_reports_it_done(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, member = await _people(session_factory)
    _still_removing(monkeypatch)
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.request("DELETE", "/auth/me", json={"email": EMAIL})
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": WAITING}
    assert LEFT_ID not in response.text
    assert "switch_auth" not in response.headers.get("set-cookie", "")
    assert await _exists(session_factory, member)


@pytest.mark.parametrize("progress", [None, "1"])
async def test_a_finished_deletion_says_so_and_signs_out_either_way(
    session_factory: async_sessionmaker[AsyncSession], progress: str | None
) -> None:
    _, member = await _people(session_factory)
    params = {"progress": progress} if progress else {}
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.request(
            "DELETE", "/auth/me", params=params, json={"email": EMAIL}
        )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True,
        "finished": True,
        "waiting": None,
        "end_session_url": None,
    }
    assert "switch_auth=" in response.headers.get("set-cookie", "")
    assert not await _exists(session_factory, member)


async def test_a_wrong_email_is_refused_before_anything_is_asked(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, member = await _people(session_factory)
    asked = _still_removing(monkeypatch)
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.request(
            "DELETE",
            "/auth/me",
            params={"progress": "1"},
            json={"email": "someone-else@example.invalid"},
        )
    assert response.status_code == 400, response.text
    assert asked == []
    assert await _exists(session_factory, member)


async def _machine(
    session_factory: async_sessionmaker[AsyncSession],
    owner_id: str,
    *,
    backend: str,
    state: str = "ready",
) -> None:
    async with session_factory() as session:
        session.add(
            CloudMachine(
                id=uuid.uuid4().hex,
                owner_id=owner_id,
                state=state,
                backend=backend,
                active_at=datetime.now(UTC),
            )
        )
        await session.commit()


@pytest.mark.parametrize(
    ("backend", "state", "named"),
    [
        ("box", "ready", "box"),
        ("vm", "ready", "cloud_machine"),
        ("box", "deleted", None),
    ],
)
async def test_the_check_names_the_machine_the_deletion_removes(
    session_factory: async_sessionmaker[AsyncSession],
    backend: str,
    state: str,
    named: str | None,
) -> None:
    _, member = await _people(session_factory)
    await _machine(session_factory, member, backend=backend, state=state)
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    assert response.json()["machine"] == named
    assert response.json()["moved_recently"] is False
    # Not refused: the deletion tears the machine down first.
    assert response.json()["refusal"] is None


async def test_the_check_names_no_machine_for_someone_without_one_or_another_persons(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    operator, member = await _people(session_factory)
    # Someone else's box says nothing about this person.
    await _machine(session_factory, operator, backend="box")
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    assert response.json()["machine"] is None
    assert TENANT_ZERO_ID  # the member's own workspace, as `_people` made it


async def test_the_check_counts_a_box_in_each_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A person has a box in each workspace they use: the dialog says all of
    them go, so the check says how many."""
    from switch_core.tenant_context import tenant_scope
    from tests.switch_core.hosted_machine_helpers import add_tenant

    _, member = await _people(session_factory)
    await _machine(session_factory, member, backend="box")
    async with session_factory() as session:
        await add_tenant(session, "tenant-b")
        await session.commit()
    with tenant_scope("tenant-b"):
        async with session_factory() as session:
            session.add(
                CloudMachine(
                    id=uuid.uuid4().hex,
                    owner_id=member,
                    tenant_id="tenant-b",
                    state="ready",
                    backend="box",
                    active_at=datetime.now(UTC),
                )
            )
            await session.commit()
    async with _client(_app(session_factory), member, EMAIL) as client:
        response = await client.get("/auth/me/deletion")
    assert response.status_code == 200, response.text
    assert (response.json()["machine"], response.json()["machines"]) == ("box", 2)
