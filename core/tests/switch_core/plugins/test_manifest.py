"""What a plugin may say about itself, and what an item may carry."""

from __future__ import annotations

from typing import Any

import pytest

from switch_core.plugins.manifest import (
    SUMMARY_MAX_BYTES,
    PluginError,
    item_types_of,
    require_base_url,
    require_ref,
    require_summary,
)


def _type(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "design",
        "instructions": "Open it with the pass.",
        "accesses": ["read", "write"],
        **overrides,
    }


def test_a_type_listing_read_and_write_and_more_is_taken() -> None:
    [item_type] = item_types_of(
        [_type(accesses=["read", "write", "comment"])], kept=False
    )
    assert item_type.accesses == ("read", "write", "comment")


@pytest.mark.parametrize(
    ("types", "says"),
    [
        ([], "at least one"),
        ([_type(accesses=["read"])], "write"),
        ([_type(name="Design")], "slug"),
        ([_type(), _type()], "twice"),
        ([_type(accesses=["read", "write", "read"])], "twice"),
        ([_type(instructions=None)], "instructions"),
    ],
)
def test_a_type_that_does_not_hold_is_refused(
    types: list[dict[str, Any]], says: str
) -> None:
    with pytest.raises(PluginError, match=says) as refused:
        item_types_of(types, kept=False)
    assert refused.value.code == "INVALID_PLUGIN"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.test",
        "http://",
        "https://user:pw@example.test",
        "https://example.test/?q=1",
        "https://example.test/#x",
        "example.test",
    ],
)
def test_a_base_url_must_be_plain_http(url: str) -> None:
    with pytest.raises(PluginError):
        require_base_url(url)


def test_a_base_url_with_a_path_and_port_is_taken() -> None:
    assert require_base_url("http://127.0.0.1:8100/store") == (
        "http://127.0.0.1:8100/store"
    )


@pytest.mark.parametrize("ref", ["", " a", "a b", "-a", "a/b", "x" * 201])
def test_a_ref_that_is_not_an_id_is_refused(ref: str) -> None:
    with pytest.raises(PluginError):
        require_ref(ref)


def test_a_summary_over_the_cap_is_refused() -> None:
    assert require_summary({"a": "x" * (SUMMARY_MAX_BYTES - 20)})
    with pytest.raises(PluginError) as refused:
        require_summary({"a": "x" * SUMMARY_MAX_BYTES})
    assert refused.value.code == "SUMMARY_TOO_LARGE"
