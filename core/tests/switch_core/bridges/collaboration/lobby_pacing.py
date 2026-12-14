"""The core's real pacing of notices to people whose message went nowhere,
for a stand-in bridge: a `SimpleNamespace`, or a core built with `__new__`.

A stand-in has only the fields its test sets, so this gives it the state and
the methods `CollaborationCore._lobby_notice_due` and its kin use, bound to
it, and its adapter the pacing a platform adapter declares (the base
adapter's, unless the test set its own).
"""

from __future__ import annotations

from collections import deque
from typing import Any

from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore

_PACING_METHODS = (
    "_lobby_notice_due",
    "_limit_notice_due",
    "_told_recently",
    "_note_told",
    "_lobby_notice_allowed_today",
    "_account_refusal_allowed",
)


async def _greets_everyone(external_user_id: str) -> bool:
    return True


def with_lobby_pacing(bridge: Any) -> Any:
    bridge._lobby_notice_sent = {}
    bridge._lobby_notices_today_in_this_process = deque()
    bridge._lobby_cap_said_at = None
    bridge._account_refusals = {}
    if not hasattr(bridge, "_bridge_id"):
        bridge._bridge_id = "bridge-1"
    adapter = bridge._adapter
    if not hasattr(adapter, "lobby_notice_every_seconds"):
        adapter.lobby_notice_every_seconds = PlatformAdapter.lobby_notice_every_seconds
    if not hasattr(adapter, "lobby_notices_per_day"):
        adapter.lobby_notices_per_day = PlatformAdapter.lobby_notices_per_day
    if not hasattr(adapter, "may_greet"):
        adapter.may_greet = _greets_everyone
    for name in _PACING_METHODS:
        setattr(bridge, name, getattr(CollaborationCore, name).__get__(bridge))
    return bridge
