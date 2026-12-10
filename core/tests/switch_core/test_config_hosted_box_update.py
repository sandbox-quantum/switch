"""`HOSTED_BOX_UPDATE`: the box image update Core enforces deadlines for.

A setting that would misread the update fails Core at start, never quietly:
an image named by a tag (whose content can change under it) or an urgency
Core doesn't know.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from tests.switch_core.test_config_gateway_admission import _config

DIGEST = "sha256:" + "c" * 64


def _setting(**over: object) -> str:
    return json.dumps(
        {
            "image": f"registry.example/box@{DIGEST}",
            "urgency": "high",
            "published_at": "2026-12-01T12:00:00Z",
            **over,
        }
    )


def test_a_pinned_update_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTED_BOX_UPDATE", _setting())
    update = _config().hosted_box_update
    assert update is not None
    assert (update.image, update.urgency) == (f"registry.example/box@{DIGEST}", "high")


def test_none_set_means_no_update(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOSTED_BOX_UPDATE", raising=False)
    assert _config().hosted_box_update is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("image", "registry.example/box:1.4.2", id="image-by-version-tag"),
        pytest.param("image", "registry.example/box:latest", id="image-by-latest-tag"),
        pytest.param("image", "registry.example/box", id="image-with-no-digest"),
        pytest.param("urgency", "urgent", id="unknown-urgency"),
        pytest.param("urgency", "CRITICAL", id="upper-case-urgency"),
        pytest.param("urgency", "medium", id="retired-medium-urgency"),
        pytest.param("urgency", "now", id="urgency-now"),
        pytest.param("urgency", "", id="empty-urgency"),
        pytest.param(
            "published_at", "2026-12-01T12:00:00", id="published-time-without-a-zone"
        ),
    ],
)
def test_a_setting_that_would_misread_the_update_fails_at_start(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    monkeypatch.setenv("HOSTED_BOX_UPDATE", _setting(**{field: value}))
    with pytest.raises(ValidationError, match="hosted_box_update"):
        _config()
