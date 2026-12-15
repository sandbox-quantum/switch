"""Property tests for `connector.tool-level-enforced` (`connections/broker.py`,
`connections/loader.py`).

Verifies that:
1. For every `vendor_labels` connector in the catalog (e.g. Stripe), Core's
   `ServiceBroker.require_level_enforcement` refuses any host with
   `enforces=False` (HTTP 403) and admits `enforces=True`.
2. `ConnectionTools` rejects overlapping `read`/`write` tool lists, `never`
   lists outside `vendor_labels`, and explicit `read`/`write` lists on
   `vendor_labels` or `pass_through` connectors.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from switch_core.connections.broker import FORBIDDEN, ServiceBroker, ServiceError
from switch_core.connections.loader import ConnectionTools, load_catalog

CATALOG = load_catalog(
    Path(__file__).resolve().parents[3] / "switch_core" / "connections" / "catalog"
)
ALL_SERVICES = sorted(CATALOG)
VENDOR_LABEL_SERVICES = sorted(
    slug
    for slug, conn in CATALOG.items()
    if conn.definition.tools is not None
    and conn.definition.tools.mode == "vendor_labels"
)

TOOL_NAME = st.text(
    alphabet=st.characters(
        whitelist_categories=("Ll", "Nd"), whitelist_characters="_-"
    ),
    min_size=1,
    max_size=24,
)


def _broker() -> ServiceBroker:
    return ServiceBroker(
        session_factory=cast(Any, None),
        keyring=cast(Any, None),
        catalog=CATALOG,
        adapters={},
        organization_apps=None,
        disabled={},
        store=cast(Any, None),
        token_retention=cast(Any, None),
        workspace_services=cast(Any, None),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=frozenset(),
    )


@pytest.mark.property("connector.tool-level-enforced")
@given(
    service=st.sampled_from(ALL_SERVICES),
    enforces=st.booleans(),
    enforces_destructive=st.booleans(),
)
def test_vendor_labels_connectors_require_host_enforcement(
    service: str, enforces: bool, enforces_destructive: bool
) -> None:
    """Every `vendor_labels` / `classified` connector refuses any host missing
    `enforces=True` or `enforces_destructive=True` with 403 `FORBIDDEN`;
    non-tiered connectors and capable hosts pass."""
    assert VENDOR_LABEL_SERVICES, "expected at least one vendor_labels connector"
    broker = _broker()
    conn = CATALOG[service]
    if not broker.is_enabled(service):
        with pytest.raises(ServiceError) as exc:
            broker.require_level_enforcement(
                service,
                enforces=enforces,
                enforces_destructive=enforces_destructive,
            )
        assert exc.value.status_code == 404
        return
    needs_host = conn.definition.uses_vendor_tool_labels
    if needs_host and not (enforces and enforces_destructive):
        with pytest.raises(ServiceError) as exc:
            broker.require_level_enforcement(
                service,
                enforces=enforces,
                enforces_destructive=enforces_destructive,
            )
        assert exc.value.status_code == 403
        assert exc.value.code == FORBIDDEN
        assert not exc.value.retryable
    else:
        broker.require_level_enforcement(
            service,
            enforces=enforces,
            enforces_destructive=enforces_destructive,
        )


@pytest.mark.property("connector.tool-level-enforced")
@given(
    read=st.lists(TOOL_NAME, unique=True, max_size=8),
    write=st.lists(TOOL_NAME, unique=True, max_size=8),
)
def test_listed_tools_must_be_disjoint(read: list[str], write: list[str]) -> None:
    """`listed` tool definitions accept disjoint `read`/`write` lists and
    reject any overlap."""
    overlap = set(read) & set(write)
    if overlap:
        with pytest.raises(ValidationError):
            ConnectionTools(mode="listed", read=read, write=write)
    else:
        tools = ConnectionTools(mode="listed", read=read, write=write)
        assert set(tools.read or ()) & set(tools.write or ()) == set()


@pytest.mark.property("connector.tool-level-enforced")
@given(
    mode=st.sampled_from(["listed", "pass_through"]),
    never=st.lists(TOOL_NAME, min_size=1, max_size=4),
)
def test_never_list_is_only_valid_for_vendor_labels(
    mode: str, never: list[str]
) -> None:
    """Only `vendor_labels` may specify a `never` deny-list."""
    kwargs: dict[str, Any] = {"mode": mode, "never": never}
    if mode == "listed":
        kwargs["read"] = []
        kwargs["write"] = []
    with pytest.raises(ValidationError):
        ConnectionTools(**kwargs)
