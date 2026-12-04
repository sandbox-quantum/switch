"""What one stored text or JSON field may hold (`text_limits.py`): a value over
its ceiling is refused with a 422 that names the limit, by the gateway's
routes and by the agent operations alike, and a row stored before the
ceilings still reads and can be edited down. A library list does not load
any document's content."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import inspect, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations.definitions import (
    create_reference,
    create_room,
    create_room_document,
    update_room,
    update_room_document,
)
from switch_core.db.models import Document
from switch_core.db.stores.document_store import DocumentStore
from switch_core.tenant_context import tenant_scope
from switch_core.text_limits import (
    AGENT_NAME_MAX_CHARS,
    DESCRIPTION_MAX_CHARS,
    DOCUMENT_CONTENT_MAX_BYTES,
    INSTRUCTIONS_MAX_CHARS,
    REFERENCE_VALUE_MAX_BYTES,
)
from tests.switch_core.gateway.role_matrix.harness import (
    TENANT,
    Persona,
    build_gateway,
    client,
    seed_people,
)
from tests.switch_core.gateway.role_matrix.routes import Ask
from tests.switch_core.gateway.role_matrix.world import World

G = "/gateway"

LONG_DESCRIPTION = "x" * (DESCRIPTION_MAX_CHARS + 1)
LONG_INSTRUCTIONS = "x" * (INSTRUCTIONS_MAX_CHARS + 1)
LONG_CONTENT = "x" * (DOCUMENT_CONTENT_MAX_BYTES + 1)
LONG_VALUE = {"urls": ["https://example.com/" + "x" * REFERENCE_VALUE_MAX_BYTES]}
LONG_AGENT_NAME = "a" * (AGENT_NAME_MAX_CHARS + 1)

_DESCRIBED = {"description": LONG_DESCRIPTION, "instructions": LONG_INSTRUCTIONS}
_DOCUMENT = {**_DESCRIBED, "content": LONG_CONTENT}
_REFERENCE = {**_DESCRIBED, "value": LONG_VALUE}
_NEW_REFERENCE = {
    "type": "github",
    "name": "ref",
    "description": "",
    "instructions": "",
    "value": {"urls": ["https://github.com/example/project"]},
}

# Each route that stores a bounded field: who asks, the body without it, and
# the fields to try one at a time, over their ceiling.
ROUTES: dict[str, tuple[Persona, Ask, dict[str, Any]]] = {
    "create a room": (
        Persona.OWNER,
        Ask(
            "POST",
            f"{G}/rooms",
            {"name": "r", "description": "", "agent_ids": ["{agent}"]},
        ),
        _DESCRIBED,
    ),
    "update a room": (
        Persona.OWNER,
        Ask("PATCH", f"{G}/rooms/{{room}}", {}),
        _DESCRIBED,
    ),
    "create a document": (
        Persona.OWNER,
        Ask(
            "POST",
            f"{G}/documents",
            {"name": "d", "description": "", "instructions": "", "content": ""},
        ),
        _DOCUMENT,
    ),
    "update a document": (
        Persona.OWNER,
        Ask("PATCH", f"{G}/documents/{{document}}", {}),
        _DOCUMENT,
    ),
    "create a reference": (
        Persona.OWNER,
        Ask("POST", f"{G}/references", _NEW_REFERENCE),
        _REFERENCE,
    ),
    "update a reference": (
        Persona.OWNER,
        Ask("PATCH", f"{G}/references/{{reference}}", {}),
        _REFERENCE,
    ),
    "create a package": (
        Persona.OWNER,
        Ask(
            "POST",
            f"{G}/packages",
            {"name": "p", "description": "", "instructions": ""},
        ),
        _DESCRIBED,
    ),
    "update a package": (
        Persona.OWNER,
        Ask("PATCH", f"{G}/packages/{{package}}", {}),
        _DESCRIBED,
    ),
    "describe an agent": (
        Persona.OWNER,
        Ask("PUT", f"{G}/agents/{{agent}}/description", {}),
        {"description": LONG_DESCRIPTION},
    ),
    "rename an agent": (
        Persona.OWNER,
        Ask("PUT", f"{G}/agents/{{agent}}/name", {"display_name": None}),
        {"name": LONG_AGENT_NAME},
    ),
    "register an agent": (
        Persona.OWNER,
        Ask(
            "POST", f"{G}/agents/register-other", {"name": "helper", "description": "d"}
        ),
        {"name": LONG_AGENT_NAME, "description": LONG_DESCRIPTION},
    ),
}

CASES = [
    (route, field)
    for route, (_, _, fields) in sorted(ROUTES.items())
    for field in fields
]


async def _send(
    session_factory: async_sessionmaker[AsyncSession],
    persona: Persona,
    ask: Ask,
    body: dict[str, Any],
) -> tuple[int, str]:
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    async with client(gateway) as http:
        world = World(session_factory, people, persona.value, http, gateway)
        filled = await world.fill(ask)
        response = await http.request(
            filled.method,
            filled.path,
            json={**filled.json, **body},
            headers=people.headers(persona),
        )
    return response.status_code, response.text


@pytest.mark.parametrize(("route", "field"), CASES, ids=[f"{r}: {f}" for r, f in CASES])
async def test_a_field_over_its_ceiling_is_refused_naming_the_limit(
    session_factory: async_sessionmaker[AsyncSession], route: str, field: str
) -> None:
    persona, ask, fields = ROUTES[route]
    status, text = await _send(session_factory, persona, ask, {field: fields[field]})
    assert status == 422, text
    assert any(
        limit in text
        for limit in (
            f"at most {DESCRIPTION_MAX_CHARS} characters",
            f"at most {INSTRUCTIONS_MAX_CHARS} characters",
            f"at most {AGENT_NAME_MAX_CHARS} characters",
            f"{DOCUMENT_CONTENT_MAX_BYTES}-byte limit",
            f"{REFERENCE_VALUE_MAX_BYTES}-byte limit",
        )
    ), text


async def test_a_document_at_its_ceilings_is_kept(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    persona, ask, _ = ROUTES["create a document"]
    status, text = await _send(
        session_factory,
        persona,
        ask,
        {
            "description": "x" * DESCRIPTION_MAX_CHARS,
            "instructions": "x" * INSTRUCTIONS_MAX_CHARS,
            "content": "é" * (DOCUMENT_CONTENT_MAX_BYTES // 2),
        },
    )
    assert status < 300, text


async def test_a_document_stored_over_the_ceilings_reads_and_edits_down(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    gateway = build_gateway(session_factory)
    people = await seed_people(session_factory)
    async with client(gateway) as http:
        world = World(session_factory, people, Persona.OWNER.value, http, gateway)
        document_id = await world.document()
        with tenant_scope(TENANT):
            async with session_factory() as session:
                await session.execute(
                    update(Document)
                    .where(Document.id == document_id)
                    .values(description=LONG_DESCRIPTION, content=LONG_CONTENT)
                )
                await session.commit()
        headers = people.headers(Persona.OWNER)
        read = await http.get(f"{G}/documents/{document_id}", headers=headers)
        renamed = await http.patch(
            f"{G}/documents/{document_id}", json={"name": "kept"}, headers=headers
        )
        edited = await http.patch(
            f"{G}/documents/{document_id}",
            json={"description": "short", "content": "short"},
            headers=headers,
        )

    assert read.status_code == 200, read.text
    assert read.json()["content"] == LONG_CONTENT
    assert renamed.status_code == 200, renamed.text
    assert edited.status_code == 200, edited.text
    assert (edited.json()["description"], edited.json()["content"]) == (
        "short",
        "short",
    )


async def test_a_library_list_leaves_content_unloaded_and_a_get_loads_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = DocumentStore()
    people = await seed_people(session_factory)
    with tenant_scope(TENANT):
        async with session_factory() as session:
            document = Document(
                owner_id=people.ids[Persona.OWNER],
                name="big",
                description="",
                instructions="",
                content="the content",
                read_visibility="public",
                write_visibility="private",
            )
            session.add(document)
            await session.commit()
            document_id = document.id

        async with session_factory() as session:
            for listed in (
                await store.list_library(session),
                await store.list_for_user(session, people.ids[Persona.OWNER]),
            ):
                [row] = [d for d in listed if d.id == document_id]
                assert "content" in inspect(row).unloaded
            fetched = await store.get(session, document_id)
            assert fetched is not None and fetched.content == "the content"
            [many] = await store.get_many(session, [document_id])
            assert many.content == "the content"


@pytest.mark.parametrize(
    ("call", "limit"),
    [
        (
            lambda: create_room_document(
                name="d", description=LONG_DESCRIPTION, instructions="", content=""
            ),
            f"{DESCRIPTION_MAX_CHARS}-character limit",
        ),
        (
            lambda: update_room_document(
                document_id="d", instructions=LONG_INSTRUCTIONS
            ),
            f"{INSTRUCTIONS_MAX_CHARS}-character limit",
        ),
        (
            lambda: create_room_document(
                name="d", description="", instructions="", content=LONG_CONTENT
            ),
            f"{DOCUMENT_CONTENT_MAX_BYTES}-byte limit",
        ),
        (
            lambda: create_reference(
                type="github",
                name="r",
                description="",
                instructions="",
                value=LONG_VALUE,
            ),
            f"{REFERENCE_VALUE_MAX_BYTES}-byte limit",
        ),
        (
            lambda: create_room(name="r", description=LONG_DESCRIPTION, agent_names=[]),
            f"{DESCRIPTION_MAX_CHARS}-character limit",
        ),
        (
            lambda: update_room(room_id="r", instructions=LONG_INSTRUCTIONS),
            f"{INSTRUCTIONS_MAX_CHARS}-character limit",
        ),
    ],
    ids=[
        "room document description",
        "room document instructions",
        "room document content",
        "reference value",
        "room description",
        "room instructions",
    ],
)
async def test_an_agent_is_held_to_the_same_ceilings(call: Any, limit: str) -> None:
    with pytest.raises(ValueError, match=limit):
        await call()
