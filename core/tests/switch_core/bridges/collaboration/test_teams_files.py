"""Files on Teams: an agent's files reach Teams as one notice naming them,
since a bot cannot post a document into a channel or group chat; images a
person pastes reach the room; and every file that does not come through is
told, with why."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from switch_core.bridges.collaboration.models import OutboundAttachment
from switch_core.bridges.collaboration.teams.adapter import (
    TeamsAdapter,
    TeamsConnectionConfig,
)

from .agent_senders import every_sender_an_agent

_CHAT = "a:1chat"


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _adapter() -> TeamsAdapter:
    adapter = TeamsAdapter(
        config=TeamsConnectionConfig(
            app_id="app-123",
            app_password="secret",
            tenant_id="tenant-1",
            team_id="team-1",
            public_base_url="https://switch.example",
            client_state="s3cr3t",
        )
    )
    every_sender_an_agent(adapter)
    return adapter


class _Connector:
    def __init__(self) -> None:
        self.sends: list[dict[str, Any]] = []

    async def send_to_conversation(
        self, *, service_url: str, conversation_id: str, activity: dict[str, Any]
    ) -> str:
        self.sends.append({"conversation_id": conversation_id, "activity": activity})
        return f"MSG{len(self.sends)}"


def _wired() -> tuple[TeamsAdapter, _Connector]:
    adapter = _adapter()
    connector = _Connector()
    adapter._connector = connector  # type: ignore[assignment]
    adapter._default_service_url = "https://smba.example/amer/"
    adapter._channel_type[_CHAT] = "direct"
    return adapter, connector


def _card_text(activity: dict[str, Any]) -> str:
    """Every word the card's body draws, below the agent's header."""
    card = activity["attachments"][0]["content"]
    return json.dumps(card["body"][1:], ensure_ascii=False)


def _plain_text(activity: dict[str, Any]) -> str:
    """What a surface that cannot draw the card shows: no markup engine reads
    it, so anything in it shows as typed."""
    return str(activity["attachments"][0]["content"]["fallbackText"])


# ── An agent's files ─────────────────────────────────────────────────────────


def test_several_files_are_one_notice_naming_each_with_its_size() -> None:
    adapter, connector = _wired()

    ref = _run(
        adapter.send_attachments(
            _CHAT,
            "worker",
            [
                OutboundAttachment(
                    filename="sample_data.csv", mimetype="text/csv", data=b"x" * 2048
                ),
                OutboundAttachment(
                    filename="chart.png", mimetype="image/png", data=b"x" * 300
                ),
                OutboundAttachment(
                    filename="notes.md", mimetype="text/markdown", data=b"x" * 5
                ),
            ],
            caption="Here are the results",
        )
    )

    assert ref == "MSG1"
    [send] = connector.sends
    activity = send["activity"]
    line = (
        "📎 3 files weren't sent to Microsoft Teams: sample_data.csv (2 KB), "
        "chart.png (300 bytes), notes.md (5 bytes). They're in the Switch room."
    )
    assert _plain_text(activity).endswith(f": Here are the results\n\n{line}")
    assert "Here are the results" in _card_text(activity)
    assert line in _card_text(activity)


def test_the_notice_carries_no_emphasis_to_show_as_typed() -> None:
    adapter, connector = _wired()

    _run(
        adapter.send_attachment(
            _CHAT, "worker", "my_report_final.pdf", "application/pdf", b"%PDF"
        )
    )

    activity = connector.sends[0]["activity"]
    assert _plain_text(activity).endswith(
        ": 📎 my_report_final.pdf (4 bytes) wasn't sent to Microsoft Teams. "
        "It's in the Switch room."
    )
    assert "_" not in _plain_text(activity).replace("my_report_final", "")
    assert "_" not in activity["summary"].replace("my_report_final", "")


def test_a_filename_cannot_mention_or_link() -> None:
    adapter, connector = _wired()
    adapter.prime_mention_targets({"alice": "aad-alice"})

    _run(
        adapter.send_attachment(
            _CHAT, "worker", "@alice [x](https:)evil.txt", "text/plain", b"hi"
        )
    )

    activity = connector.sends[0]["activity"]
    assert "<at>" not in _plain_text(activity)
    assert "@\u200balice" in _plain_text(activity)
    assert "]\u200b(" in _plain_text(activity)
    assert "msteams" not in activity["attachments"][0]["content"]


def test_a_file_the_bridge_could_not_fetch_is_named_without_a_size() -> None:
    adapter, connector = _wired()

    _run(
        adapter.send_unrelayed_attachment(
            _CHAT, "worker", "lost.bin", None, caption=None, thread_root_id=None
        )
    )

    assert _plain_text(connector.sends[0]["activity"]).endswith(
        ": 📎 lost.bin wasn't sent to Microsoft Teams. It's in the Switch room."
    )


def test_a_file_over_the_relay_cap_is_named_with_its_size() -> None:
    adapter, connector = _wired()

    _run(
        adapter.send_unrelayed_attachment(
            _CHAT,
            "worker",
            "big.zip",
            30 * 1024 * 1024,
            caption="the archive",
            thread_root_id=None,
        )
    )

    assert _plain_text(connector.sends[0]["activity"]).endswith(
        ": the archive\n\n📎 big.zip (30 MB) wasn't sent to Microsoft Teams. "
        "It's in the Switch room."
    )
