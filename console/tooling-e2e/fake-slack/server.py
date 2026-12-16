"""Lightweight in-repo Fake Slack HTTP server for E2E testing against Switch's
real `SlackAdapter` (`event_delivery="webhook"` + `SLACK_API_BASE_URL`).

Implements the Slack Web API surface Switch calls (`auth.test`,
`conversations.*`, `users.*`, `chat.postMessage` preserving `username`,
`icon_url`, `thread_ts` and Block Kit `blocks`, `chat.update`, `chat.delete`,
`chat.postEphemeral`, `reactions.add`/`remove`, `files.*UploadExternal`,
`views.publish`), dispatches HMAC-SHA256 signed Events API callbacks to
Switch's `/messaging/slack/events`, and exposes `/_control/*` endpoints for the
E2E harness (simulated humans, message polling, and `429 Retry-After` fault
injection).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse


def sign_slack_webhook(signing_secret: str, timestamp: str, body: bytes) -> str:
    """Compute Slack's `X-Slack-Signature` (`v0=<hmac_sha256>`)."""
    basestring = f"v0:{timestamp}:".encode() + body
    digest = hmac.new(
        signing_secret.encode("utf-8"), basestring, hashlib.sha256
    ).hexdigest()
    return f"v0={digest}"


@dataclass
class FakeFault:
    status: int = 429
    retry_after: int = 1
    error: str = "ratelimited"


@dataclass
class FakeSlackState:
    team_id: str = "T_FAKE"
    team_name: str = "FakeSlack"
    bot_user_id: str = "U_SWITCH_BOT"
    bot_id: str = "B_SWITCH_BOT"
    bot_username: str = "switch-bot"
    events_url: str | None = None
    signing_secret: str = ""
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)
    channel_members: dict[str, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    messages: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: defaultdict(list)
    )
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    faults: dict[str, list[FakeFault]] = field(
        default_factory=lambda: defaultdict(list)
    )
    method_calls: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    faults_injected: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _ts_seq: int = 0

    def __post_init__(self) -> None:
        self.users[self.bot_user_id] = {
            "id": self.bot_user_id,
            "name": self.bot_username,
            "real_name": "Switch Bot",
            "is_bot": True,
            "deleted": False,
            "profile": {
                "display_name": "Switch Bot",
                "real_name": "Switch Bot",
                "bot_id": self.bot_id,
            },
        }

    def next_ts(self) -> str:
        self._ts_seq += 1
        return f"{int(time.time())}.{self._ts_seq:06d}"

    def add_user(self, username: str, real_name: str | None = None) -> dict[str, Any]:
        for existing in self.users.values():
            if existing["name"] == username:
                return existing
        uid = f"U_{uuid.uuid4().hex[:8].upper()}"
        label = real_name or username
        user = {
            "id": uid,
            "name": username,
            "real_name": label,
            "is_bot": False,
            "deleted": False,
            "profile": {
                "display_name": label,
                "real_name": label,
                "email": f"{username}@e2e.invalid",
            },
        }
        self.users[uid] = user
        return user

    def create_channel(self, name: str, *, is_private: bool = False) -> dict[str, Any]:
        for ch in self.channels.values():
            if ch["name"] == name and not ch["is_archived"]:
                return ch
        cid = f"C_{uuid.uuid4().hex[:8].upper()}"
        channel = {
            "id": cid,
            "name": name,
            "is_channel": not is_private,
            "is_group": is_private,
            "is_private": is_private,
            "is_im": False,
            "is_mpim": False,
            "is_archived": False,
            "topic": {"value": ""},
            "purpose": {"value": ""},
        }
        self.channels[cid] = channel
        self.channel_members[cid].add(self.bot_user_id)
        return channel


async def _read_params(request: Request) -> dict[str, Any]:
    params: dict[str, Any] = dict(request.query_params)
    if request.method == "POST":
        ct = request.headers.get("content-type", "")
        raw = await request.body()
        if raw:
            if "application/json" in ct:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    params.update(parsed)
            else:
                form = await request.form()
                for k, v in form.items():
                    params[k] = v
    # Parse JSON-encoded blocks when sent as a form field string.
    if isinstance(params.get("blocks"), str):
        try:
            params["blocks"] = json.loads(params["blocks"])
        except ValueError:
            pass
    return params


def create_app(state: FakeSlackState | None = None) -> FastAPI:
    st = state or FakeSlackState()
    app = FastAPI(title="Switch Fake Slack Server")

    def _ok(payload: dict[str, Any] | None = None) -> JSONResponse:
        body = {"ok": True, **(payload or {})}
        return JSONResponse(
            body,
            headers={
                "x-oauth-scopes": (
                    "channels:history,channels:manage,channels:read,chat:write,"
                    "chat:write.customize,files:read,files:write,groups:history,"
                    "groups:read,groups:write,im:history,im:read,im:write,"
                    "reactions:read,reactions:write,users:read,users:read.email"
                )
            },
        )

    def _err(code: str, status: int = 200) -> JSONResponse:
        return JSONResponse({"ok": False, "error": code}, status_code=status)

    async def _dispatch_event(event: dict[str, Any]) -> None:
        if not st.events_url:
            return
        envelope = {
            "token": "",
            "team_id": st.team_id,
            "api_app_id": "A_FAKE",
            "type": "event_callback",
            "event_id": f"Ev_{uuid.uuid4().hex[:10]}",
            "event_time": int(time.time()),
            "event": event,
        }
        raw = json.dumps(envelope).encode("utf-8")
        ts = str(int(time.time()))
        sig = sign_slack_webhook(st.signing_secret, ts, raw)
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                st.events_url,
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-Slack-Request-Timestamp": ts,
                    "X-Slack-Signature": sig,
                },
            )
            resp.raise_for_status()

    @app.api_route("/api/{method}", methods=["GET", "POST"])
    async def slack_api(method: str, request: Request) -> Response:
        st.method_calls[method] += 1
        queued = st.faults.get(method)
        if queued:
            fault = queued.pop(0)
            st.faults_injected[method] += 1
            headers = (
                {"Retry-After": str(fault.retry_after)} if fault.status == 429 else {}
            )
            return JSONResponse(
                {"ok": False, "error": fault.error},
                status_code=fault.status,
                headers=headers,
            )

        p = await _read_params(request)

        if method == "api.test":
            return _ok()

        if method == "auth.test":
            return _ok(
                {
                    "url": "https://fakeslack.local/",
                    "team": st.team_name,
                    "user": st.bot_username,
                    "team_id": st.team_id,
                    "user_id": st.bot_user_id,
                    "bot_id": st.bot_id,
                }
            )

        if method == "oauth.v2.access":
            return _ok(
                {
                    "access_token": "xoxb-fake-slack",
                    "token_type": "bot",
                    "scope": (
                        "channels:history,channels:manage,channels:read,chat:write,"
                        "chat:write.customize,files:read,files:write,groups:history,"
                        "groups:read,groups:write,im:history,im:read,im:write,"
                        "reactions:read,reactions:write,users:read,users:read.email"
                    ),
                    "bot_user_id": st.bot_user_id,
                    "app_id": "A_FAKE",
                    "team": {"id": st.team_id, "name": st.team_name},
                    "is_enterprise_install": False,
                }
            )

        if method == "users.list":
            return _ok(
                {
                    "members": list(st.users.values()),
                    "response_metadata": {"next_cursor": ""},
                }
            )

        if method == "usergroups.list":
            # Free Slack workspaces return paid_teams_only, which tells
            # SlackAdapter to cleanly disable agent usergroups without error.
            return _err("paid_teams_only")

        if method == "users.info":
            user = st.users.get(str(p.get("user", "")))
            return _ok({"user": user}) if user else _err("user_not_found")

        if method == "conversations.create":
            name = str(p.get("name", "")).strip()
            if not name:
                return _err("invalid_name")
            is_private = str(p.get("is_private", "")).lower() in ("true", "1")
            ch = st.create_channel(name, is_private=is_private)
            return _ok({"channel": ch})

        if method == "conversations.list":
            return _ok(
                {
                    "channels": list(st.channels.values()),
                    "response_metadata": {"next_cursor": ""},
                }
            )

        if method == "conversations.info":
            ch = st.channels.get(str(p.get("channel", "")))
            return _ok({"channel": ch}) if ch else _err("channel_not_found")

        if method == "conversations.archive":
            ch = st.channels.get(str(p.get("channel", "")))
            if not ch:
                return _err("channel_not_found")
            ch["is_archived"] = True
            return _ok()

        if method == "conversations.invite":
            cid = str(p.get("channel", ""))
            if cid not in st.channels:
                return _err("channel_not_found")
            raw_users = p.get("users", "")
            uids = (
                [u.strip() for u in raw_users.split(",") if u.strip()]
                if isinstance(raw_users, str)
                else list(raw_users)
            )
            for uid in uids:
                st.channel_members[cid].add(uid)
            return _ok({"channel": st.channels[cid]})

        if method == "conversations.kick":
            cid = str(p.get("channel", ""))
            st.channel_members[cid].discard(str(p.get("user", "")))
            return _ok()

        if method == "conversations.members":
            cid = str(p.get("channel", ""))
            if cid not in st.channels:
                return _err("channel_not_found")
            return _ok(
                {
                    "members": sorted(st.channel_members[cid]),
                    "response_metadata": {"next_cursor": ""},
                }
            )

        if method == "conversations.setTopic":
            ch = st.channels.get(str(p.get("channel", "")))
            if not ch:
                return _err("channel_not_found")
            ch["topic"] = {"value": str(p.get("topic", ""))}
            return _ok({"topic": ch["topic"]["value"]})

        if method == "conversations.open":
            ch = st.create_channel(f"dm-{uuid.uuid4().hex[:6]}", is_private=True)
            return _ok({"channel": ch})

        if method == "conversations.history":
            cid = str(p.get("channel", ""))
            if cid not in st.channels:
                return _err("channel_not_found")
            oldest = float(p["oldest"]) if p.get("oldest") else 0.0
            msgs = [m for m in st.messages[cid] if float(m["ts"]) >= oldest]
            return _ok({"messages": list(reversed(msgs)), "has_more": False})

        if method == "conversations.replies":
            cid = str(p.get("channel", ""))
            root_ts = str(p.get("ts", ""))
            msgs = [
                m
                for m in st.messages[cid]
                if m["ts"] == root_ts or m.get("thread_ts") == root_ts
            ]
            return _ok({"messages": msgs, "has_more": False})

        if method == "chat.postMessage":
            cid = str(p.get("channel", ""))
            if cid not in st.channels:
                return _err("channel_not_found")
            ts = st.next_ts()
            now_ms = int(time.time() * 1000)
            msg: dict[str, Any] = {
                "type": "message",
                "ts": ts,
                "channel": cid,
                "user": st.bot_user_id,
                "bot_id": st.bot_id,
                "text": str(p.get("text") or ""),
                "blocks": p.get("blocks") or [],
                "username": p.get("username"),
                "icon_url": p.get("icon_url"),
                "thread_ts": p.get("thread_ts") or None,
                "reactions": [],
                "created_at_ms": now_ms,
                "updated_at_ms": now_ms,
            }
            st.messages[cid].append(msg)
            return _ok({"channel": cid, "ts": ts, "message": msg})

        if method == "chat.update":
            cid = str(p.get("channel", ""))
            ts = str(p.get("ts", ""))
            for msg in st.messages[cid]:
                if msg["ts"] == ts:
                    if "text" in p and p["text"] is not None:
                        msg["text"] = str(p["text"])
                    if "blocks" in p and p["blocks"] is not None:
                        msg["blocks"] = p["blocks"]
                    msg["updated_at_ms"] = int(time.time() * 1000)
                    return _ok(
                        {"channel": cid, "ts": ts, "text": msg["text"], "message": msg}
                    )
            return _err("message_not_found")

        if method == "chat.delete":
            cid = str(p.get("channel", ""))
            ts = str(p.get("ts", ""))
            before = len(st.messages[cid])
            st.messages[cid] = [m for m in st.messages[cid] if m["ts"] != ts]
            if len(st.messages[cid]) == before:
                return _err("message_not_found")
            return _ok({"channel": cid, "ts": ts})

        if method == "chat.postEphemeral":
            return _ok({"message_ts": st.next_ts()})

        if method == "reactions.add":
            cid = str(p.get("channel", ""))
            ts = str(p.get("timestamp", ""))
            name = str(p.get("name", ""))
            for msg in st.messages[cid]:
                if msg["ts"] == ts:
                    msg.setdefault("reactions", []).append(name)
                    return _ok()
            return _err("message_not_found")

        if method == "reactions.remove":
            cid = str(p.get("channel", ""))
            ts = str(p.get("timestamp", ""))
            name = str(p.get("name", ""))
            for msg in st.messages[cid]:
                if msg["ts"] == ts:
                    rx = msg.get("reactions", [])
                    if name in rx:
                        rx.remove(name)
                    return _ok()
            return _ok()

        if method == "files.getUploadURLExternal":
            fid = f"F_{uuid.uuid4().hex[:8].upper()}"
            st.files[fid] = {
                "id": fid,
                "filename": p.get("filename", "file"),
                "data": b"",
            }
            base = str(request.base_url).rstrip("/")
            return _ok({"upload_url": f"{base}/_upload/{fid}", "file_id": fid})

        if method == "files.completeUploadExternal":
            return _ok({"files": []})

        if method == "views.publish":
            return _ok({"view": p.get("view", {})})

        return _err(f"unknown_method_{method}")

    @app.post("/_upload/{file_id}")
    async def upload_file(file_id: str, request: Request) -> JSONResponse:
        if file_id in st.files:
            st.files[file_id]["data"] = await request.body()
        return JSONResponse({"ok": True})

    # ── Harness control API ──────────────────────────────────────────────────

    @app.get("/_control/health")
    async def control_health() -> dict[str, Any]:
        return {"ok": True, "team_id": st.team_id, "bot_user_id": st.bot_user_id}

    @app.post("/_control/users")
    async def control_create_user(request: Request) -> dict[str, Any]:
        body = await request.json()
        user = st.add_user(str(body["username"]), body.get("real_name"))
        return {"user": user}

    @app.get("/_control/channels")
    async def control_list_channels() -> dict[str, Any]:
        return {"channels": list(st.channels.values())}

    @app.get("/_control/channels/{channel_id}/messages")
    async def control_list_messages(
        channel_id: str, since_ms: int = 0
    ) -> dict[str, Any]:
        msgs = [
            m
            for m in st.messages.get(channel_id, [])
            if m.get("updated_at_ms", 0) >= since_ms
            or m.get("created_at_ms", 0) >= since_ms
        ]
        return {"messages": msgs}

    @app.post("/_control/messages")
    async def control_post_message(request: Request) -> JSONResponse:
        body = await request.json()
        cid = str(body["channel_id"])
        uid = str(body["user_id"])
        text = str(body["text"])
        thread_ts = body.get("thread_ts") or None
        if cid not in st.channels:
            return JSONResponse({"error": "channel_not_found"}, status_code=404)
        st.channel_members[cid].add(uid)
        ts = st.next_ts()
        now_ms = int(time.time() * 1000)
        msg = {
            "type": "message",
            "ts": ts,
            "channel": cid,
            "user": uid,
            "text": text,
            "blocks": [],
            "thread_ts": thread_ts,
            "created_at_ms": now_ms,
            "updated_at_ms": now_ms,
        }
        st.messages[cid].append(msg)
        event: dict[str, Any] = {
            "type": "message",
            "channel": cid,
            "channel_type": "group" if st.channels[cid]["is_private"] else "channel",
            "user": uid,
            "text": text,
            "ts": ts,
        }
        if thread_ts:
            event["thread_ts"] = thread_ts
        try:
            await _dispatch_event(event)
        except httpx.HTTPError as exc:
            detail = (
                f"{exc.response.status_code} {exc.response.text[:200]}"
                if isinstance(exc, httpx.HTTPStatusError)
                else str(exc)
            )
            return JSONResponse(
                {"ok": False, "error": f"webhook_delivery_failed: {detail}"},
                status_code=502,
            )
        return JSONResponse({"ok": True, "ts": ts, "message": msg})

    @app.post("/_control/fault")
    async def control_inject_fault(request: Request) -> dict[str, Any]:
        body = await request.json()
        method = str(body["method"])
        count = int(body.get("count", 1))
        fault = FakeFault(
            status=int(body.get("status", 429)),
            retry_after=int(body.get("retry_after", 1)),
            error=str(body.get("error", "ratelimited")),
        )
        for _ in range(count):
            st.faults[method].append(fault)
        return {"ok": True, "queued": len(st.faults[method])}

    @app.get("/_control/stats")
    async def control_stats() -> dict[str, Any]:
        return {
            "method_calls": dict(st.method_calls),
            "faults_injected": dict(st.faults_injected),
        }

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Switch Fake Slack server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8066)
    parser.add_argument("--events-url", default=None)
    parser.add_argument("--signing-secret", default="")
    parser.add_argument("--team-id", default="T_FAKE")
    args = parser.parse_args()
    if args.events_url and not args.signing_secret:
        parser.error("--signing-secret is required when --events-url is set")
    state = FakeSlackState(
        team_id=args.team_id,
        events_url=args.events_url,
        signing_secret=args.signing_secret,
    )
    uvicorn.run(create_app(state), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
