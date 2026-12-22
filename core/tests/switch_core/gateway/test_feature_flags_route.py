"""`GET /gateway/feature-flags`: the deployment's flags, read-only."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switch_core.config import SwitchConfig
from switch_core.feature_flags import (
    ECOSYSTEM_SHOW_OWNERS,
    HOSTED_AWAKE_BUDGETS,
    PRIVATE_CLUSTER,
)
from switch_core.gateway.auth import get_authenticated_user_id
from switch_core.gateway.dependencies import get_config
from switch_core.gateway.feature_flags import router


class _Config:
    def __init__(self, flags: dict[str, bool]) -> None:
        self.feature_flags = flags


def _client(flags: dict[str, bool]) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_authenticated_user_id] = lambda: "user-1"
    app.dependency_overrides[get_config] = lambda: _Config(flags)
    return TestClient(app)


def test_lists_every_flag_with_its_deployment_state() -> None:
    response = _client({ECOSYSTEM_SHOW_OWNERS: True}).get("/feature-flags")
    assert response.status_code == 200
    assert response.json() == {
        "flags": [{"key": ECOSYSTEM_SHOW_OWNERS, "enabled": True}]
    }


def test_the_awake_budgets_flag_is_listed_and_no_hosted_version_flag_is() -> None:
    """There's no hosted version switch to report: `hosted_v2` is never a flag."""
    response = _client({ECOSYSTEM_SHOW_OWNERS: False, HOSTED_AWAKE_BUDGETS: True}).get(
        "/feature-flags"
    )
    assert response.json() == {
        "flags": [
            {"key": ECOSYSTEM_SHOW_OWNERS, "enabled": False},
            {"key": HOSTED_AWAKE_BUDGETS, "enabled": True},
        ]
    }


def test_there_is_no_way_to_change_a_flag() -> None:
    client = _client({ECOSYSTEM_SHOW_OWNERS: False})
    assert client.put(
        f"/feature-flags/{ECOSYSTEM_SHOW_OWNERS}", json={"enabled": True}
    ).status_code in (404, 405)
    assert client.delete(f"/feature-flags/{ECOSYSTEM_SHOW_OWNERS}").status_code in (
        404,
        405,
    )


def test_c3_1_private_cluster_is_sent_on_and_off_from_config() -> None:
    """The dashboard reads `private_cluster` here: on where the deployment's
    `FEATURE_FLAGS_ENABLED` names it, off (and still listed) otherwise."""
    for enabled in (True, False):
        flags = SwitchConfig.model_construct(
            feature_flags_enabled=PRIVATE_CLUSTER if enabled else ""
        ).feature_flags
        response = _client(flags).get("/feature-flags")
        assert {"key": PRIVATE_CLUSTER, "enabled": enabled} in response.json()["flags"]
