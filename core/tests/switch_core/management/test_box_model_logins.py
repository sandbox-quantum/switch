"""Box model logins, end to end against Postgres.

A person gives their Switch Cloud box one model provider's login, under the
id `model:<model provider>`, through the provider-logins API: stored, sealed
and revised as any provider login, and fetched by the box's controller the
same way. Taken only for a model provider a box can use, on a box whose
controller says it takes one, while `additional_agent_providers` is on, and
only from the box's owner. Giving, removing and fetching it are reported to
telemetry by model provider, with nothing of the key.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.management import gateway_routes
from tests.switch_core.management.harness import (
    EnrolledController,
    Harness,
    add_member,
    build_harness,
    cookies_for,
    create_managed_agent,
    definition,
    enroll_console,
    status_report,
)
from tests.switch_core.management.test_sealed_logins import (
    _b64,
    _credentials_path,
    _logins_path,
    _on_box,
    _register_key,
    _sealed,
)
from tests.telemetry_records import RecordingSink, recording_telemetry

MODEL_LOGINS = "provider.model_logins"
ANTIGRAVITY_VERTEX = "provider.antigravity_vertex"


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


async def _report_features(
    client, controller: EnrolledController, features: list[str] | None
) -> None:
    """Report status saying the controller can do `features`, or, for None,
    as a controller older than the field does."""
    report = status_report(1)
    if features is None:
        del report["controller"]["features"]
    else:
        report["controller"]["features"] = features
    reported = await client.put(
        f"/v1/management/controllers/{controller.controller_id}/status",
        json=report,
        headers=controller.headers,
    )
    assert reported.status_code == 200, reported.text


async def _box(
    harness: Harness,
    client,
    owner,
    *,
    on_box: bool = True,
    features: list[str] | None = [MODEL_LOGINS],  # noqa: B006
    report: bool = True,
) -> tuple[EnrolledController, str]:
    """An owner's machine with a key registered: a box reporting
    `features` unless told otherwise."""
    controller = await enroll_console(harness, client, owner, name="box")
    key = _b64(32)
    registered = await _register_key(client, controller, key)
    assert registered.status_code == 200, registered.text
    if on_box:
        await _on_box(harness, controller)
    if report:
        await _report_features(client, controller, features)
    return controller, key


def _error(response) -> dict[str, Any]:
    return response.json()["error"]


class TestGivingABoxModelLogin:
    async def test_the_owner_gives_lists_replaces_and_the_box_fetches_it(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            sealed = _sealed(key)
            given = await client.put(
                _logins_path(box, "model:amazon-bedrock"),
                json={"sealed": sealed},
                cookies=cookies_for(owner),
            )
            fetched = await client.get(
                _credentials_path(box, "model:amazon-bedrock"), headers=box.headers
            )
            again = await client.put(
                _logins_path(box, "model:amazon-bedrock"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            await client.put(
                _logins_path(box, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            listed = await client.get(_logins_path(box), cookies=cookies_for(owner))
            pending = await client.get(
                f"/v1/management/controllers/{box.controller_id}/operations",
                params={"state": "pending"},
                headers=box.headers,
            )
        assert given.status_code == 200, given.text
        assert given.json()["login"]["provider"] == "model:amazon-bedrock"
        assert given.json()["login"]["revision"] == 1
        assert "ciphertext" not in given.json()["login"]
        assert given.json()["operation"]["params"] == {
            "provider": "model:amazon-bedrock",
            "method": "sealed",
            "revision": 1,
        }
        assert fetched.status_code == 200, fetched.text
        assert fetched.headers["cache-control"] == "no-store"
        assert fetched.json() == {
            "provider": "model:amazon-bedrock",
            "revision": 1,
            "sealed": sealed,
            "sealed_by": owner.id,
        }
        assert again.json()["login"]["revision"] == 2
        assert [(login["provider"], login["revision"]) for login in listed.json()] == [
            ("claude", 1),
            ("model:amazon-bedrock", 2),
        ]
        assert [
            (op["kind"], op["params"]["provider"])
            for op in pending.json()["operations"]
        ] == [
            ("provider.login", "model:amazon-bedrock"),
            ("provider.login", "model:amazon-bedrock"),
            ("provider.login", "claude"),
        ]

    @pytest.mark.parametrize(
        "model_provider",
        [
            "anthropic",
            "openai",
            "google",
            "vertex",
            "amazon-bedrock",
            "xai",
            "openrouter",
            "groq",
        ],
    )
    async def test_every_model_provider_a_box_can_use_is_taken(
        self, harness: Harness, model_provider: str
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            given = await client.put(
                _logins_path(box, f"model:{model_provider}"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert given.status_code == 200, given.text

    async def test_a_box_can_check_one_before_it_is_given(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            checked = await client.post(
                f"{_logins_path(box, 'model:anthropic')}/check",
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            listed = await client.get(_logins_path(box), cookies=cookies_for(owner))
        assert checked.status_code == 200, checked.text
        assert checked.json()["operation"]["kind"] == "provider.check_login"
        assert checked.json()["operation"]["params"]["provider"] == "model:anthropic"
        assert listed.json() == []


class TestRefusingABoxModelLogin:
    async def test_a_machine_that_is_not_a_cloud_box_is_refused(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            laptop, key = await _box(harness, client, owner, on_box=False)
            given = await client.put(
                _logins_path(laptop, "model:anthropic"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            removed = await client.delete(
                _logins_path(laptop, "model:anthropic"), cookies=cookies_for(owner)
            )
        assert given.status_code == 422, given.text
        assert _error(given)["code"] == "validation_error"
        assert "Only a Switch Cloud box" in _error(given)["message"]
        assert removed.status_code == 422, removed.text
        assert "Only a Switch Cloud box" in _error(removed)["message"]

    @pytest.mark.parametrize(
        "login_id", ["model:mistral", "model:", "model:claude", "model:ANTHROPIC"]
    )
    async def test_an_unknown_model_provider_is_refused(
        self, harness: Harness, login_id: str
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            given = await client.put(
                _logins_path(box, login_id),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            removed = await client.delete(
                _logins_path(box, login_id), cookies=cookies_for(owner)
            )
            fetched = await client.get(
                _credentials_path(box, login_id), headers=box.headers
            )
        assert given.status_code == 422, given.text
        assert _error(given)["code"] == "validation_error"
        assert "Unknown model provider" in _error(given)["message"]
        assert "amazon-bedrock" in _error(given)["message"]
        assert removed.status_code == 422, removed.text
        assert fetched.status_code == 404, fetched.text
        assert _error(fetched)["code"] == "provider_login_missing"

    @pytest.mark.parametrize("features", [[], ["provider.login.browser"], None])
    async def test_a_box_not_reporting_the_feature_is_refused(
        self, harness: Harness, features: list[str] | None
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner, features=features)
            given = await client.put(
                _logins_path(box, "model:anthropic"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            checked = await client.post(
                f"{_logins_path(box, 'model:anthropic')}/check",
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert given.status_code == 409, given.text
        assert _error(given)["code"] == "validation_error"
        assert "too old to take a model login" in _error(given)["message"]
        assert checked.status_code == 409, checked.text

    async def test_a_box_that_has_not_reported_yet_is_asked_to_wait(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner, report=False)
            given = await client.put(
                _logins_path(box, "model:anthropic"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert given.status_code == 409, given.text
        assert "still starting" in _error(given)["message"]

    async def test_with_the_flag_off_none_is_given_or_fetched(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        flagged = build_harness(session_factory)
        owner = await add_member(session_factory, "ada")
        async with flagged.client() as client:
            box, key = await _box(flagged, client, owner)
            given_before = await client.put(
                _logins_path(box, "model:anthropic"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert given_before.status_code == 200, given_before.text

        unflagged = build_harness(session_factory, additional_agent_providers=False)
        async with unflagged.client() as client:
            given = await client.put(
                _logins_path(box, "model:openai"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            checked = await client.post(
                f"{_logins_path(box, 'model:openai')}/check",
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            fetched = await client.get(
                _credentials_path(box, "model:anthropic"), headers=box.headers
            )
            # Still the owner's to take back, and still listed until then.
            listed = await client.get(_logins_path(box), cookies=cookies_for(owner))
            removed = await client.delete(
                _logins_path(box, "model:anthropic"), cookies=cookies_for(owner)
            )
        assert given.status_code == 422, given.text
        assert _error(given)["code"] == "validation_error"
        assert "additional_agent_providers" in _error(given)["message"]
        assert checked.status_code == 422, checked.text
        # Missing, so the box stops using the one it holds.
        assert fetched.status_code == 404, fetched.text
        assert _error(fetched)["code"] == "provider_login_missing"
        assert [login["provider"] for login in listed.json()] == ["model:anthropic"]
        assert removed.status_code == 200, removed.text

    async def test_with_the_flag_off_no_agent_is_newly_given_one_to_use(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await add_member(session_factory, "ada")
        on_bedrock = definition(advanced_config={"modelLogin": "amazon-bedrock"})
        flagged = build_harness(session_factory)
        async with flagged.client() as client:
            kept = await create_managed_agent(
                client,
                owner,
                name="kept",
                controller_id=None,
                definition_body=on_bedrock,
            )
        assert kept.status_code == 201, kept.text

        unflagged = build_harness(session_factory, additional_agent_providers=False)
        async with unflagged.client() as client:
            # Claude Code is offered without the flag; its box model login isn't.
            created = await create_managed_agent(
                client,
                owner,
                name="new",
                controller_id=None,
                definition_body=on_bedrock,
            )
            plain = await create_managed_agent(
                client, owner, name="plain", controller_id=None
            )
            assert plain.status_code == 201, plain.text
            picked = await client.patch(
                f"/gateway/management/agents/{plain.json()['agent_id']}",
                json={"definition": on_bedrock},
                cookies=cookies_for(owner),
            )
            # One an agent already names stays, so its other settings still change.
            changed = await client.patch(
                f"/gateway/management/agents/{kept.json()['agent_id']}",
                json={
                    "definition": {
                        **on_bedrock,
                        "instructions": "Answer in French.",
                    }
                },
                cookies=cookies_for(owner),
            )
        for refused in (created, picked):
            assert refused.status_code == 422, refused.text
            assert _error(refused)["code"] == "validation_error"
            assert "additional_agent_providers" in _error(refused)["message"]
        assert changed.status_code == 200, changed.text

    async def test_only_the_owner_gives_sees_or_removes_one(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        other = await add_member(harness.session_factory, "bob")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            await client.put(
                _logins_path(box, "model:anthropic"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            given = await client.put(
                _logins_path(box, "model:openai"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(other),
            )
            listed = await client.get(_logins_path(box), cookies=cookies_for(other))
            removed = await client.delete(
                _logins_path(box, "model:anthropic"), cookies=cookies_for(other)
            )
            still = await client.get(_logins_path(box), cookies=cookies_for(owner))
        # Answered as for a machine that does not exist.
        assert given.status_code == 404, given.text
        assert listed.status_code == 404, listed.text
        assert removed.status_code == 404, removed.text
        assert [login["provider"] for login in still.json()] == ["model:anthropic"]

    async def test_it_has_no_browser_sign_in(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, _key = await _box(
                harness,
                client,
                owner,
                features=[MODEL_LOGINS, "provider.login.browser"],
            )
            started = await client.post(
                f"{_logins_path(box, 'model:anthropic')}/browser",
                cookies=cookies_for(owner),
            )
        assert started.status_code == 422, started.text
        assert _error(started)["code"] == "validation_error"


class TestRemovingABoxModelLogin:
    async def test_removing_it_has_the_box_recheck_and_it_is_gone(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            await client.put(
                _logins_path(box, "model:groq"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            removed = await client.delete(
                _logins_path(box, "model:groq"), cookies=cookies_for(owner)
            )
            twice = await client.delete(
                _logins_path(box, "model:groq"), cookies=cookies_for(owner)
            )
            fetched = await client.get(
                _credentials_path(box, "model:groq"), headers=box.headers
            )
            pending = await client.get(
                f"/v1/management/controllers/{box.controller_id}/operations",
                params={"state": "pending"},
                headers=box.headers,
            )
        assert removed.status_code == 200, removed.text
        assert twice.status_code == 404, twice.text
        assert fetched.status_code == 404, fetched.text
        assert _error(fetched)["code"] == "provider_login_missing"
        assert [(op["kind"], op["params"]) for op in pending.json()["operations"]] == [
            (
                "provider.login",
                {"provider": "model:groq", "method": "sealed", "revision": 1},
            ),
            ("provider.recheck", {"provider": "model:groq"}),
        ]

    async def test_it_goes_with_the_box(self, harness: Harness) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            await client.put(
                _logins_path(box, "model:openai"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            revoked = await client.delete(
                f"/gateway/management/controllers/{box.controller_id}",
                cookies=cookies_for(owner),
            )
            listed = await client.get(_logins_path(box), cookies=cookies_for(owner))
        assert revoked.status_code == 200, revoked.text
        assert listed.json() == []


class TestBoxModelLoginTelemetry:
    @pytest.fixture
    def recorded(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[Harness, RecordingSink]:
        telemetry, sink = recording_telemetry()
        monkeypatch.setattr(gateway_routes, "current_telemetry", lambda: telemetry)
        return build_harness(session_factory, telemetry=telemetry), sink

    async def test_giving_fetching_and_removing_are_counted_without_the_key(
        self, recorded: tuple[Harness, RecordingSink]
    ) -> None:
        harness, sink = recorded
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, key = await _box(harness, client, owner)
            sealed = _sealed(key)
            for _ in range(2):
                given = await client.put(
                    _logins_path(box, "model:xai"),
                    json={"sealed": sealed},
                    cookies=cookies_for(owner),
                )
                assert given.status_code == 200, given.text
            fetched = await client.get(
                _credentials_path(box, "model:xai"), headers=box.headers
            )
            assert fetched.status_code == 200, fetched.text
            removed = await client.delete(
                _logins_path(box, "model:xai"), cookies=cookies_for(owner)
            )
            assert removed.status_code == 200, removed.text
            await client.put(
                _logins_path(box, "claude"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
            await client.get(_credentials_path(box, "claude"), headers=box.headers)
        assert sink.events("box_model_login_given") == [
            {"model_provider": "xai", "replaced": False},
            {"model_provider": "xai", "replaced": True},
        ]
        assert sink.events("box_model_login_fetched") == [{"model_provider": "xai"}]
        assert sink.events("box_model_login_removed") == [{"model_provider": "xai"}]
        # A box model login is not counted as a provider's login.
        assert sink.events("provider_login_given") == [
            {"provider": "claude", "placement": "console"}
        ]
        sent = repr([record.properties for record in sink.sent])
        for part in sealed.values():
            assert part not in sent

    async def test_a_refused_one_is_not_counted(
        self, recorded: tuple[Harness, RecordingSink]
    ) -> None:
        harness, sink = recorded
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            laptop, key = await _box(harness, client, owner, on_box=False)
            refused = await client.put(
                _logins_path(laptop, "model:anthropic"),
                json={"sealed": _sealed(key)},
                cookies=cookies_for(owner),
            )
        assert refused.status_code == 422, refused.text
        assert sink.events("box_model_login_given") == []


class TestTheControllerViewSaysItTakesModelLogins:
    async def test_model_logins_follows_what_the_box_reports(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, _ = await _box(harness, client, owner)
            older, _ = await _box(harness, client, owner, features=None)
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert listed.status_code == 200, listed.text
        views = {view["id"]: view for view in listed.json()}
        assert views[box.controller_id]["model_logins"] is True
        assert views[older.controller_id]["model_logins"] is False


class TestTheControllerViewSaysItRunsAntigravityOnVertex:
    async def test_antigravity_vertex_follows_what_the_box_reports(
        self, harness: Harness
    ) -> None:
        owner = await add_member(harness.session_factory, "ada")
        async with harness.client() as client:
            box, _ = await _box(
                harness, client, owner, features=[MODEL_LOGINS, ANTIGRAVITY_VERTEX]
            )
            older, _ = await _box(harness, client, owner)
            listed = await client.get(
                "/gateway/management/controllers", cookies=cookies_for(owner)
            )
        assert listed.status_code == 200, listed.text
        views = {view["id"]: view for view in listed.json()}
        assert views[box.controller_id]["antigravity_vertex"] is True
        assert views[older.controller_id]["antigravity_vertex"] is False
