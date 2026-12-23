"""Saves through the gateway that once stored a SKILL.md header create would
refuse, or refused a skill the name rule allows. Each is a regression pin for
a bug `skills.saved-skill-renders` found; the property holds the rule itself.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.switch_core.gateway.agent_route_harness import add_user
from tests.switch_core.gateway.skills_route_harness import (
    gateway_client as _gateway_client,
)


@pytest.mark.parametrize("name", ["2001-02-30", "0x_"])
async def test_a_name_yaml_would_misread_is_saved_quoted_and_delivers(
    session_factory: async_sessionmaker[AsyncSession], name: str
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-names")
        await session.commit()

    async with _gateway_client(session_factory, user_ref=[alice]) as client:
        created = await client.post(
            "/gateway/skills", json={"slug": name, "content": "# Steps\n"}
        )
        assert created.status_code == 201, created.text
        detail = (await client.get(f"/gateway/skills/{created.json()['id']}")).json()

    assert detail["content"].startswith(f'---\nname: "{name}"\n')
    assert detail["delivery_warning"] is None


async def test_clearing_a_description_written_as_a_list_saves_a_header_that_delivers(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    listed = "---\nname: listed\ndescription:\n- a\n- b\n---\n# Steps\n"
    async with session_factory() as session:
        alice = await add_user(session, name="alice-listed")
        await session.commit()

    async with _gateway_client(session_factory, user_ref=[alice]) as client:
        created = await client.post(
            "/gateway/skills", json={"slug": "listed", "content": "# Steps\n"}
        )
        assert created.status_code == 201, created.text
        cleared = await client.patch(
            f"/gateway/skills/{created.json()['id']}",
            json={"description": "", "content": listed},
        )
        # Create takes the same header: save and create agree.
        again = await client.post(
            "/gateway/skills", json={"slug": "listed-too", "content": listed}
        )

    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["delivery_warning"] is None
    assert cleared.json()["content"] == (
        '---\nname: listed\ndescription: ""\n---\n\n# Steps\n'
    )
    assert again.status_code == 201, again.text
    assert again.json()["delivery_warning"] is None
    assert "- a" not in again.json()["content"]


async def test_a_save_leaves_another_keys_value_that_reads_like_the_description(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    header = 'name: spans\nnote: "carried over\ndescription: inside the note"'
    async with session_factory() as session:
        alice = await add_user(session, name="alice-spans")
        await session.commit()

    async with _gateway_client(session_factory, user_ref=[alice]) as client:
        created = await client.post(
            "/gateway/skills",
            json={
                "slug": "spans",
                "description": "Its own.",
                "content": f"---\n{header}\n---\n# Steps\n",
            },
        )

    assert created.status_code == 201, created.text
    assert created.json()["content"] == (
        '---\nname: spans\ndescription: Its own.\nnote: "carried over\n'
        'description: inside the note"\n---\n\n# Steps\n'
    )


@pytest.mark.parametrize(
    "header",
    [
        pytest.param("--- # c\ndescription: d", id="a-document-marker"),
        pytest.param("\ufeffdescription: d", id="a-byte-order-mark-inside"),
    ],
)
async def test_a_header_the_name_cannot_go_above_is_refused_not_a_crash(
    session_factory: async_sessionmaker[AsyncSession], header: str
) -> None:
    async with session_factory() as session:
        alice = await add_user(session, name="alice-nameless")
        await session.commit()

    async with _gateway_client(session_factory, user_ref=[alice]) as client:
        created = await client.post(
            "/gateway/skills",
            json={"slug": "nameless", "content": f"---\n{header}\n---\n# Steps\n"},
        )

    assert created.status_code == 422, created.text
    assert "Invalid YAML frontmatter" in created.text


@pytest.mark.parametrize(
    ("sent", "what"),
    [
        pytest.param(
            '{"slug": "half", "description": "half \\ud800 pair", "content": "# Hi\\n"}',
            "description",
            id="description",
        ),
        pytest.param(
            '{"slug": "half", "content": "# Hi \\udfff\\n"}', "content", id="content"
        ),
        pytest.param(
            '{"slug": "half", "content": "# Hi\\n", "files": {"a.md": "x \\ud800"}}',
            "file 'a.md'",
            id="a-file",
        ),
    ],
)
async def test_half_a_surrogate_pair_is_refused_in_plain_words(
    session_factory: async_sessionmaker[AsyncSession], sent: str, what: str
) -> None:
    """JSON can carry half of a surrogate pair, which is not text. The save is
    refused with a sentence written for a person, not the codec's."""
    async with session_factory() as session:
        alice = await add_user(session, name="alice-half")
        await session.commit()

    async with _gateway_client(session_factory, user_ref=[alice]) as client:
        refused = await client.post(
            "/gateway/skills",
            content=sent,
            headers={"content-type": "application/json"},
        )

    assert refused.status_code == 422, refused.text
    (problem,) = refused.json()["detail"]
    assert problem["msg"] == (
        f"Value error, skill {what} contains a character that isn't valid text "
        "(half of a surrogate pair); remove it and try again"
    )
