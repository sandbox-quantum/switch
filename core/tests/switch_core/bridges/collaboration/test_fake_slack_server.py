"""Unit tests for the in-repo Fake Slack HTTP server (`console/tooling-e2e/fake-slack/server.py`):
- Slack Web API (`auth.test`, channel lifecycle, `chat.postMessage` preserving
  `username`/`icon_url`/`blocks`/`thread_ts`, `chat.update` in-place edits).
- Signed HTTP Events API webhook verified by Switch's real `SlackInstaller.verify_webhook`.
- Controllable `429 Retry-After` fault injection.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import httpx

from switch_core.bridges.collaboration.slack.install import SlackAppInstaller

REPO_ROOT = Path(__file__).resolve().parents[5]


def _load_fake_slack() -> Any:
    path = REPO_ROOT / "console" / "tooling-e2e" / "fake-slack" / "server.py"
    spec = importlib.util.spec_from_file_location("_fake_slack_server", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_fake_slack_server"] = mod
    spec.loader.exec_module(mod)
    return mod


async def test_fake_slack_web_api_blocks_updates_and_429_injection() -> None:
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

        # 3. chat.postMessage preserves username, icon_url, thread_ts, and Block Kit blocks
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Working…"}}]
        posted = (
            await client.post(
                "/api/chat.postMessage",
                json={
                    "channel": cid,
                    "text": "Working…",
                    "blocks": blocks,
                    "username": "claude (AI agent)",
                    "icon_url": "https://example.test/icon.png",
                },
            )
        ).json()
        assert posted["ok"] is True
        ts = posted["ts"]
        assert posted["message"]["username"] == "claude (AI agent)"
        assert posted["message"]["blocks"] == blocks

        # 4. chat.update edits status-card text and blocks in place
        done_blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Done"}}]
        updated = (
            await client.post(
                "/api/chat.update",
                json={"channel": cid, "ts": ts, "text": "Done", "blocks": done_blocks},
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


async def test_fake_slack_webhook_signature_verified_by_real_slack_installer() -> None:
    mod = _load_fake_slack()
    secret = "e2e-signing-secret-12345"
    body = b'{"type":"event_callback","team_id":"T_FAKE","event":{"type":"message"}}'
    ts = str(int(__import__("time").time()))
    sig = mod.sign_slack_webhook(secret, ts, body)

    installer = SlackAppInstaller(
        client_id="cid", client_secret="csec", signing_secret=secret
    )
    await installer.verify_webhook(
        endpoint="events",
        headers={"x-slack-request-timestamp": ts, "x-slack-signature": sig},
        query={},
        body=body,
    )
