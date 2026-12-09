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
    "image",
    [
        "registry.example/box:1.4.2",
        "registry.example/box:latest",
        "registry.example/box",
    ],
)
def test_an_image_by_tag_fails_at_start(
    monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    monkeypatch.setenv("HOSTED_BOX_UPDATE", _setting(image=image))
    with pytest.raises(ValidationError, match="hosted_box_update"):
        _config()


@pytest.mark.parametrize("urgency", ["urgent", "CRITICAL", "medium", "now", ""])
def test_an_unknown_urgency_fails_at_start(
    monkeypatch: pytest.MonkeyPatch, urgency: str
) -> None:
    monkeypatch.setenv("HOSTED_BOX_UPDATE", _setting(urgency=urgency))
    with pytest.raises(ValidationError, match="hosted_box_update"):
        _config()


def test_a_published_time_without_a_zone_fails_at_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "HOSTED_BOX_UPDATE", _setting(published_at="2026-12-01T12:00:00")
    )
    with pytest.raises(ValidationError, match="hosted_box_update"):
        _config()
