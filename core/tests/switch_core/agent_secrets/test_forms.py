"""`infer_delivery` chooses as Console's `inferDelivery` does: the same cases
as its test in agent-secrets-tab.test.tsx."""

from __future__ import annotations

import pytest

from switch_core.agent_secrets.forms import infer_delivery


@pytest.mark.parametrize(
    ("value", "delivery"),
    [
        ("placeholder-not-a-real-key", "env"),
        ("placeholder-not-a-real-key\n", "env"),
        ("line one\nline two", "file"),
        ("-----BEGIN PRIVATE KEY-----", "file"),
        ('{"type": "service_account"}', "file"),
        ('["a"]', "file"),
        ("{not json", "env"),
        ("[NaN]", "env"),
    ],
)
def test_infer_delivery(value: str, delivery: str) -> None:
    assert infer_delivery(value) == delivery
