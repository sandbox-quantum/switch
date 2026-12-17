"""Unit tests for the in-repo Fake Slack HTTP server (`console/tooling-e2e/fake-slack/server.py`):
- Slack Web API (`auth.test`, channel lifecycle, `chat.postMessage` preserving
  `username`/`icon_url`/`blocks`/`thread_ts`, `conversations.replies`,
  `chat.update` in-place edits).
- Real outbound webhook delivery (`/_control/messages` -> HMAC-SHA256 sign ->
  POST) verified by Switch's real `SlackAppInstaller.verify_webhook`, including
  `thread_ts` and loud `502` failure on upstream rejection.
- Controllable `429 Retry-After` fault injection.
- Golden Slack status-card fixture freshness against real `render_activity`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx

from switch_core.bridges.collaboration.slack.install import SlackAppInstaller

REPO_ROOT = Path(__file__).resolve().parents[5]


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_fake_slack() -> Any:
    return _load_module(
        "_fake_slack_server",
        REPO_ROOT / "console" / "tooling-e2e" / "fake-slack" / "server.py",
    )


async def test_fake_slack_web_api_blocks_threading_updates_and_429_injection() -> None:
    mod = _load_fake_slack()
    state = mod.FakeSlackState(team_id="T_TEST", signing_secret="test-secret")
    app = mod.create_app(state)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8066"
    ) as client:
        # 1. auth.test
        auth = (await client.post("/api/auth.test")).json()
        assert auth["ok"] is True
        assert auth["team_id"] == "T_TEST"

        # 2. conversations.create + invite + members
        created = (
            await client.post("/api/conversations.create", json={"name": "ops-chan"})
        ).json()
        assert created["ok"] is True
        cid = created["channel"]["id"]
        user = (
            await client.post("/_control/users", json={"username": "alice"})
        ).json()["user"]
        assert (
            await client.post(
                "/api/conversations.invite",
                json={"channel": cid, "users": user["id"]},
            )
        ).json()["ok"] is True
        members = (
            await client.post("/api/conversations.members", json={"channel": cid})
        ).json()["members"]
        assert user["id"] in members

        # 3. chat.postMessage preserves username, icon_url, blocks, and thread_ts
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Working…"}}]
        posted = (
            await client.post(
                "/api/chat.postMessage",
                json={
                    "channel": cid,
                    "text": "Working…",
                    "blocks": blocks,
                    "username": "claude",
                    "icon_url": "https://example.test/icon.png",
                },
            )
        ).json()
        assert posted["ok"] is True
        root_ts = posted["ts"]
        assert posted["message"]["username"] == "claude"
        assert posted["message"]["icon_url"] == "https://example.test/icon.png"
        assert posted["message"]["blocks"] == blocks

        reply = (
            await client.post(
                "/api/chat.postMessage",
                json={
                    "channel": cid,
                    "text": "Threaded follow-up",
                    "thread_ts": root_ts,
                    "username": "claude",
                },
            )
        ).json()
        assert reply["ok"] is True
        assert reply["message"]["thread_ts"] == root_ts

        replies = (
            await client.post(
                "/api/conversations.replies", json={"channel": cid, "ts": root_ts}
            )
        ).json()
        assert replies["ok"] is True
        assert [m["ts"] for m in replies["messages"]] == [root_ts, reply["ts"]]

        # 4. chat.update edits status-card text and blocks in place
        done_blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Done"}}]
        updated = (
            await client.post(
                "/api/chat.update",
                json={
                    "channel": cid,
                    "ts": root_ts,
                    "text": "Done",
                    "blocks": done_blocks,
                },
            )
        ).json()
        assert updated["ok"] is True
        assert updated["message"]["blocks"] == done_blocks

        # 5. Fault injection returns 429 + Retry-After once, then recovers
        await client.post(
            "/_control/fault",
            json={
                "method": "chat.postMessage",
                "status": 429,
                "retry_after": 2,
                "count": 1,
            },
        )
        throttled = await client.post(
            "/api/chat.postMessage", json={"channel": cid, "text": "retry me"}
        )
        assert throttled.status_code == 429
        assert throttled.headers["Retry-After"] == "2"

        recovered = await client.post(
            "/api/chat.postMessage", json={"channel": cid, "text": "retry me"}
        )
        assert recovered.status_code == 200
        assert recovered.json()["ok"] is True


async def test_fake_slack_outbound_webhook_verifies_with_real_slack_installer(
    monkeypatch: Any,
) -> None:
    """Capture the real outbound webhook POST from `/_control/messages` (with
    `thread_ts`), verify its HMAC signature through Switch's real
    `SlackAppInstaller.verify_webhook`, and check the event payload shape."""
    mod = _load_fake_slack()
    signing_key = "test-key"
    state = mod.FakeSlackState(
        team_id="T_FAKE",
        events_url="http://127.0.0.1:8000/messaging/slack/events",
        signing_secret=signing_key,
    )
    app = mod.create_app(state)
    captured: list[tuple[dict[str, str], bytes]] = []

    class _CapturingClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _CapturingClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(
            self, url: str, *, content: bytes, headers: dict[str, str]
        ) -> httpx.Response:
            captured.append((dict(headers), content))
            return httpx.Response(
                200, json={"ok": True}, request=httpx.Request("POST", url)
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8066"
    ) as client:
        monkeypatch.setattr(mod.httpx, "AsyncClient", _CapturingClient)
        cid = (
            await client.post("/api/conversations.create", json={"name": "ops"})
        ).json()["channel"]["id"]
        uid = (await client.post("/_control/users", json={"username": "alice"})).json()[
            "user"
        ]["id"]
        resp = await client.post(
            "/_control/messages",
            json={
                "channel_id": cid,
                "user_id": uid,
                "text": "hello in thread",
                "thread_ts": "1700000000.000001",
            },
        )
        assert resp.status_code == 200
        posted_ts = resp.json()["ts"]

    assert len(captured) == 1
    headers, raw_body = captured[0]
    installer = SlackAppInstaller(
        client_id="cid", client_secret="csec", signing_secret=signing_key
    )
    await installer.verify_webhook(
        endpoint="events",
        headers={k.lower(): v for k, v in headers.items()},
        query={},
        body=raw_body,
    )
    envelope = json.loads(raw_body)
    assert envelope["team_id"] == "T_FAKE"
    assert envelope["event"]["channel"] == cid
    assert envelope["event"]["user"] == uid
    assert envelope["event"]["ts"] == posted_ts
    assert envelope["event"]["thread_ts"] == "1700000000.000001"


async def test_fake_slack_control_post_message_fails_loudly_on_webhook_rejection(
    monkeypatch: Any,
) -> None:
    mod = _load_fake_slack()
    state = mod.FakeSlackState(
        team_id="T_TEST",
        events_url="http://127.0.0.1:1/messaging/slack/events",
        signing_secret="test-secret",
    )
    app = mod.create_app(state)

    class _RejectingClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _RejectingClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **_kw: Any) -> httpx.Response:
            return httpx.Response(
                401,
                text="bad signature",
                request=httpx.Request("POST", url),
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8066"
    ) as client:
        monkeypatch.setattr(mod.httpx, "AsyncClient", _RejectingClient)
        cid = (
            await client.post("/api/conversations.create", json={"name": "ops"})
        ).json()["channel"]["id"]
        uid = (await client.post("/_control/users", json={"username": "alice"})).json()[
            "user"
        ]["id"]
        resp = await client.post(
            "/_control/messages",
            json={"channel_id": cid, "user_id": uid, "text": "hello"},
        )
        assert resp.status_code == 502
        assert resp.json()["ok"] is False
        assert "401" in resp.json()["error"]


def test_slack_status_card_golden_fixtures_match_real_renderer() -> None:
    """Keep `console/tooling-e2e/src/agentic/fixtures/slack-status-cards.json`
    in sync with `session/renderers/slack.py`'s `render_activity`."""
    gen = _load_module(
        "_gen_slack_card_fixtures",
        REPO_ROOT
        / "console"
        / "tooling-e2e"
        / "scripts"
        / "gen-slack-card-fixtures.py",
    )
    committed = json.loads(gen.OUT_PATH.read_text(encoding="utf-8"))
    assert committed == gen.build_fixtures()
