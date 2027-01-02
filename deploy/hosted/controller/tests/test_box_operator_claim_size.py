"""A claim whose lists are longer than Core takes (a 422 about length, from a Core with an older cap) never loses its
movable list: only the box list goes, and if that isn't enough nothing is claimed, with an ALERT. Without the movable
list Core would put every box behind the update to sleep. Only a 422 about a key Core doesn't know drops it."""

from __future__ import annotations

import io
import json
import logging
from email.message import Message
from urllib.error import HTTPError

import pytest
from test_box_operator import FakeCore, FakeKube, cfg

from switch_hosted_controller.box_operator import (
    MOVABLE_KEY,
    OLDER_CORE_LIST_CAP,
    BoxOperator,
    ClaimTooLarge,
)

ACTION = {"action_id": "a1"}


def refusal(problems: list[dict] | None) -> HTTPError:
    body = b"" if problems is None else json.dumps({"detail": problems}).encode()
    return HTTPError("https://core/claim", 422, "Unprocessable", Message(), io.BytesIO(body))


def too_long(field: str) -> dict:
    return {
        "type": "too_long",
        "loc": ["body", field],
        "msg": "List should have at most 20000 items",
    }


class CappedCore(FakeCore):
    """A Core from before the raised caps: it takes the movable list and the inventory, each list up to 20,000
    entries, and answers a longer one as FastAPI does (`too_long` on the field). `bodies` off answers with no body."""

    def __init__(self, bodies: bool = True):
        super().__init__([ACTION])
        self.bodies = bodies

    def claim(self, report=None):  # type: ignore[no-untyped-def]
        self.reports.append(report)
        long = [
            f
            for f in ("boxes", MOVABLE_KEY)
            if len((report or {}).get(f) or ()) > OLDER_CORE_LIST_CAP
        ]
        if long:
            raise refusal([too_long(f) for f in long] if self.bodies else None)
        return self.actions.pop(0) if self.actions else None


def operator(core: FakeCore, boxes: int, movable: int, clock: dict | None = None) -> BoxOperator:
    clock = clock if clock is not None else {"now": 0.0}
    op = BoxOperator(core, FakeKube(), cfg(), clock=lambda: clock["now"], sleep=lambda s: None)
    report = {
        "template_revision": "t",
        "capabilities": [],
        "boxes_live": boxes,
        "ceiling": 50_000,
        "boxes": [f"agents-box-k1-{i:016x}" for i in range(boxes)],
        "rollout": {"image": "a" * 12, "stage": "rest", "boxes": {}, "blocked": []},
        MOVABLE_KEY: [f"agents-box-k1-{i:016x}" for i in range(movable)],
    }
    op.report = lambda: dict(report)  # type: ignore[method-assign]
    return op


@pytest.mark.parametrize("bodies", [True, False])
def test_a_box_list_too_long_for_core_drops_the_box_list_and_keeps_the_movable_list(bodies, caplog):
    core = CappedCore(bodies=bodies)
    op = operator(core, boxes=OLDER_CORE_LIST_CAP + 1, movable=5)
    assert op._claim() == ACTION
    first, second = core.reports
    assert "boxes" in first and "boxes" not in second
    assert second[MOVABLE_KEY] == first[MOVABLE_KEY] and second["rollout"]["stage"] == "rest"
    assert (
        op._movable_refused_until == 0.0
    )  # the movable list is never put aside for a length refusal
    assert any(
        "ALERT: the claim with its box lists was too large (422)" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("bodies", [True, False])
def test_a_movable_list_too_long_for_core_claims_nothing_rather_than_drop_it(bodies, caplog):
    caplog.set_level(logging.ERROR)
    core = CappedCore(bodies=bodies)
    op = operator(core, boxes=OLDER_CORE_LIST_CAP + 1, movable=OLDER_CORE_LIST_CAP + 1)
    with pytest.raises(ClaimTooLarge):
        op._claim()
    assert all(MOVABLE_KEY in r for r in core.reports)  # never sent without it
    assert op._movable_refused_until == 0.0
    assert any(
        "ALERT: the claim was too large even without its box list (422)" in r.getMessage()
        for r in caplog.records
    )


def test_a_core_that_doesnt_know_the_movable_list_still_gets_the_claim_without_it():
    class Older(FakeCore):
        def claim(self, report=None):  # type: ignore[no-untyped-def]
            self.reports.append(report)
            if MOVABLE_KEY in (report or {}):
                raise refusal(
                    [
                        {
                            "type": "extra_forbidden",
                            "loc": ["body", MOVABLE_KEY],
                            "msg": "Extra inputs",
                        }
                    ]
                )
            return self.actions.pop(0) if self.actions else None

    core = Older([ACTION])
    op = operator(core, boxes=OLDER_CORE_LIST_CAP + 1, movable=OLDER_CORE_LIST_CAP + 1)
    assert op._claim() == ACTION
    assert MOVABLE_KEY not in core.reports[-1] and "boxes" in core.reports[-1]
    assert op._movable_refused_until > 0


def test_a_short_claim_refused_with_no_body_is_still_a_core_from_before():
    class Older(FakeCore):
        def claim(self, report=None):  # type: ignore[no-untyped-def]
            self.reports.append(report)
            if MOVABLE_KEY in (report or {}):
                raise refusal(None)
            return self.actions.pop(0) if self.actions else None

    core = Older([ACTION])
    assert operator(core, boxes=3, movable=1)._claim() == ACTION
    assert MOVABLE_KEY not in core.reports[-1]
