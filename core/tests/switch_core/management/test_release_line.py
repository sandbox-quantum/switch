"""Version order and the release line rule against the shared vectors
(`properties/contracts/controller-release-vectors.json`), which the
controller's own check reads too."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from switch_core.config import ControllerRelease, compare_release_versions, release_line
from switch_core.db.models import AgentController
from switch_core.management.schemas import release_for, release_withheld_view

_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[4]
        / "properties"
        / "contracts"
        / "controller-release-vectors.json"
    ).read_text(encoding="utf-8")
)


def _controller(version: str | None) -> AgentController:
    return cast(
        AgentController,
        SimpleNamespace(
            kind="daemon",
            version=version,
            status={"controller": {"version": version, "updated_by": "self"}},
        ),
    )


def _release(version: str) -> ControllerRelease:
    return ControllerRelease(
        version=version, url=f"https://example.com/c-{version}.tgz", sha256="a" * 64
    )


@pytest.mark.parametrize(
    "vector", _VECTORS["order"], ids=lambda v: f"{v['a']} vs {v['b']}"
)
def test_version_order(vector: dict[str, Any]) -> None:
    order = compare_release_versions(vector["a"], vector["b"])
    assert (None if order is None else (order > 0) - (order < 0)) == vector["order"]


@pytest.mark.parametrize("vector", _VECTORS["lines"], ids=lambda v: repr(v["version"]))
def test_release_line(vector: dict[str, Any]) -> None:
    assert release_line(vector["version"]) == vector["line"]


@pytest.mark.parametrize(
    "vector", _VECTORS["named"], ids=lambda v: f"{v['running']}<-{v['named']}"
)
def test_a_release_is_named_only_on_the_controllers_line(
    vector: dict[str, Any],
) -> None:
    release = _release(vector["named"])
    controller = _controller(vector["running"])
    named = release_for(controller, release)
    assert (named is release) is vector["named_to_it"]
    withheld = release_withheld_view(controller, release)
    across = release_line(vector["running"]) is not None and release_line(
        vector["running"]
    ) != release_line(vector["named"])
    assert withheld == (
        {
            "reason": "different_line",
            "named": vector["named"],
            "running": vector["running"],
        }
        if across
        else None
    )
