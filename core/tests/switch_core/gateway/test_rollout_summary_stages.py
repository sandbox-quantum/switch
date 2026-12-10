"""The operator's rollout summary words, old and new (no database)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from switch_core.gateway.hosted_provisioner import ClaimRequest, RolloutSummary


def test_an_older_operators_ten_percent_batch_counts_as_rest() -> None:
    summary = RolloutSummary.model_validate(
        {
            "image": "a" * 12,
            "stage": "ten_percent",
            "boxes": {
                "rest": {"moved": 1, "waiting_to_wake": 1, "ready": 0},
                "ten_percent": {"moved": 2, "waiting_to_wake": 1, "ready": 1},
            },
        }
    )
    assert summary.stage == "rest"
    assert set(summary.boxes) == {"rest"}
    rest = summary.boxes["rest"]
    assert (rest.moved, rest.waiting_to_wake, rest.ready) == (3, 2, 1)


def test_the_critical_stage_is_taken() -> None:
    summary = RolloutSummary.model_validate(
        {"stage": "critical", "boxes": {"critical": {"moved": 4}}}
    )
    assert summary.stage == "critical" and summary.boxes["critical"].moved == 4


def test_movable_is_optional_and_bounded() -> None:
    assert ClaimRequest.model_validate({}).rollout_movable is None
    with pytest.raises(ValidationError):
        ClaimRequest.model_validate({"rollout_movable": ["x" * 64]})
    with pytest.raises(ValidationError):
        RolloutSummary.model_validate({"stage": "tenth"})
