"""End-to-end proof for "follow the conversation" on a local Switch + Mattermost.

  setup       enroll an agent controller, place the test agents on it, add a
              second Mattermost person, and create the rooms
  playground  add a fresh room with all three agents, for trying it by hand
  agents      run the controller and its scripted agents (they reply "I got
              ..." when addressed)
  decider     run a stub decision service that picks an agent by keyword
  run         play every scenario as people in Mattermost and write a report

`run.sh` beside this file drives the whole thing against a fresh local stack;
see README.md. Output goes to build/e2e/follow-the-conversation (or $E2E_OUT).

Agents run only through an agent controller, so the scripted agents are
managed agents placed on one the harness enrolls itself. The controller's
stream carries every event of each of its agents, unfiltered, with Switch's own
`addressed` flag on each message. That flag, per agent, is what the report
checks, alongside the server's log line for the same message id. The agents
act through the controller too: its access token on the agent routes, the room
named in `X-Switch-Room-Id`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiohttp
from aiohttp import web

REPO = Path(__file__).resolve().parents[4]
HERE = Path(
    os.environ.get("E2E_OUT", REPO / "build" / "e2e" / "follow-the-conversation")
)
STATE = HERE / "state.json"
RECEIVED = HERE / "received.jsonl"
SERVER_LOG = HERE / "switch-core.log"
SWITCH = "http://localhost:8000"
MM = "http://localhost:8065"
DECIDER_PORT = int(os.environ.get("E2E_DECIDER_PORT", "8091"))
AGENTS = {
    "helper": "Answers questions about the Switch repo and its local setup.",
    "reviewer": "Reviews code changes and pull requests.",
    "private-bot": "A personal assistant that only takes instructions from its owner.",
}


def find_chrome() -> str:
    """Chrome or Chromium, for screenshots and the video: $CHROME, else the
    usual install locations."""
    candidates = [
        os.environ.get("CHROME", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise SystemExit("Chrome or Chromium not found; set CHROME to its path.")


def env() -> dict[str, str]:
    values = {}
    for line in (REPO / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, _, v = line.partition("=")
            values[k.strip()] = v.strip()
    return values


def load_state() -> dict:
    return json.loads(STATE.read_text())


# ── Mattermost ──────────────────────────────────────────────────────────────


async def mm_login(http: aiohttp.ClientSession, login: str, password: str) -> str:
    async with http.post(
        f"{MM}/api/v4/users/login", json={"login_id": login, "password": password}
    ) as r:
        r.raise_for_status()
        return r.headers["Token"]


def mm_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def mm_post(
    http: aiohttp.ClientSession,
    token: str,
    channel_id: str,
    message: str,
    root_id: str = "",
) -> str:
    async with http.post(
        f"{MM}/api/v4/posts",
        headers=mm_headers(token),
        json={"channel_id": channel_id, "message": message, "root_id": root_id},
    ) as r:
        r.raise_for_status()
        return (await r.json())["id"]


async def mm_posts(
    http: aiohttp.ClientSession, token: str, channel_id: str
) -> list[dict]:
    async with http.get(
        f"{MM}/api/v4/channels/{channel_id}/posts?per_page=200",
        headers=mm_headers(token),
    ) as r:
        r.raise_for_status()
        data = await r.json()
    posts = [data["posts"][pid] for pid in data["order"]]
    return sorted(posts, key=lambda p: p["create_at"])


# ── Switch: the agent controller and the agents on it ───────────────────────

# What the controller says about where it runs; Switch only records it.
PLATFORM = {"os": "linux", "arch": "x64", "os_version": "6.1.0"}
CONTROLLER_VERSION = "0.1.0"

# Access tokens by controller id: exchanged from the controller's credential
# when first needed, and again once Switch refuses one as expired.
_TOKENS: dict[str, str] = {}


async def gateway_login(http: aiohttp.ClientSession, e: dict[str, str]) -> str:
    """Sign in to the gateway as its admin, who owns the test agents. Returns
    the `Cookie` header to send: the cookie is carried by hand, for the reason
    `deploy/shared_resources/setup.py` gives."""
    async with http.post(
        f"{SWITCH}/gateway/auth/login",
        json={
            "email": e["GATEWAY_ADMIN_EMAIL"],
            "password": e["GATEWAY_ADMIN_PASSWORD"],
        },
    ) as r:
        if r.status != 200:
            raise RuntimeError(f"gateway sign-in: {r.status} {await r.text()}")
        cookie = r.cookies.get("switch_auth")
    if cookie is None:
        raise RuntimeError("the gateway sign-in issued no switch_auth cookie")
    return f"switch_auth={cookie.value}"


async def gateway(
    http: aiohttp.ClientSession, cookie: str, method: str, path: str, body: dict
) -> dict:
    async with http.request(
        method, f"{SWITCH}/gateway{path}", headers={"Cookie": cookie}, json=body
    ) as r:
        if r.status not in (200, 201):
            raise RuntimeError(f"{method} /gateway{path}: {r.status} {await r.text()}")
        return await r.json()


async def controller_token(
    http: aiohttp.ClientSession, controller: dict, *, fresh: bool = False
) -> str:
    if fresh or controller["id"] not in _TOKENS:
        async with http.post(
            f"{SWITCH}/v1/management/controllers/{controller['id']}/token",
            json={"credential": controller["credential"]},
        ) as r:
            body = await r.json()
            if r.status != 200:
                raise RuntimeError(f"controller token: {r.status} {body}")
        _TOKENS[controller["id"]] = body["access_token"]
    return _TOKENS[controller["id"]]


async def op(
    http: aiohttp.ClientSession,
    agent: dict,
    name: str,
    args: dict,
    room_id: str | None = None,
) -> dict:
    """Run one of the agent's operations as its controller does: with the
    controller's access token, for the agent `X-Switch-Agent-Id` names, in
    `room_id` when the operation works in a room."""
    for attempt in range(2):
        token = await controller_token(http, agent["controller"], fresh=attempt > 0)
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Switch-Agent-Id": agent["id"],
        }
        if room_id:
            headers["X-Switch-Room-Id"] = room_id
        async with http.post(
            f"{SWITCH}/agents/{agent['id']}/ops/{name}", headers=headers, json=args
        ) as r:
            body = await r.json()
            if r.status == 401 and attempt == 0:
                continue
            if r.status != 200:
                raise RuntimeError(f"{name} failed {r.status}: {body}")
            return body["result"]
    raise AssertionError("unreachable: the second attempt returns or raises")


async def run_controller(
    http: aiohttp.ClientSession,
    controller: dict,
    on_frame: Callable[[str, dict], Awaitable[None]],
) -> None:
    """Connect the controller as a running one is: open its connection, then
    attach the connection's WebSocket. Pings are answered with how far each
    agent's events have been read; every other frame goes to `on_frame`."""
    token = await controller_token(http, controller, fresh=True)
    headers = {"Authorization": f"Bearer {token}"}
    async with http.post(
        f"{SWITCH}/v1/controllers/{controller['id']}/connection",
        headers=headers,
        json={"cursors": {}, "client": "ftc-e2e"},
    ) as r:
        opened = await r.json()
        if r.status != 201:
            raise RuntimeError(f"open the controller connection: {r.status} {opened}")
    url = (
        f"{SWITCH.replace('http', 'ws', 1)}/v1/controllers/{controller['id']}"
        f"/connection/ws?connection_id={opened['connection_id']}"
        f"&generation={opened['generation']}"
    )
    cursors: dict[str, int] = {}
    async with http.ws_connect(url, headers=headers) as socket:
        async for raw in socket:
            if raw.type != aiohttp.WSMsgType.TEXT:
                continue
            frame = json.loads(raw.data)
            event, data = frame.get("event"), frame.get("data") or {}
            if event in ("refused", "evicted"):
                raise RuntimeError(f"controller socket {event}: {data}")
            if event == "ping":
                await socket.send_json({"type": "pong", "cursors": cursors})
                continue
            if event == "agent.event":
                cursors[data["agent_id"]] = data["seq"]
            await on_frame(event, data)


def status_report(seq: int) -> dict:
    """The controller's status: running, with Claude Code installed and signed
    in, which is what lets Switch place the agents on it."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "seq": seq,
        "observed_at": now,
        "controller": {
            "version": CONTROLLER_VERSION,
            "protocol": 2,
            "assignment_revision": 0,
            "updated_by": "self",
            "started_at": now,
            "features": [],
        },
        "machine": {
            "platform": PLATFORM,
            "disk_free_bytes": 53687091200,
            "disk_total_bytes": 107374182400,
            "mem_free_bytes": 8589934592,
            "mem_total_bytes": 17179869184,
            "sessions_running": 0,
            "sessions_max": 4,
            "workspaces_dir": str(HERE / "workspaces"),
        },
        "providers": [
            {
                "provider": "claude",
                "installed": True,
                "version": "2.0.0",
                "auth": "ok",
                "auth_source": "local",
                "checked_at": now,
            }
        ],
        "tools": [],
        "agents": [],
    }


async def place_agents(
    http: aiohttp.ClientSession, cookie: str
) -> tuple[dict, dict[str, dict]]:
    """Enroll a controller for the signed-in admin and place every test agent
    on it. Returns the controller and the agents by name."""
    enrolled = await gateway(
        http,
        cookie,
        "POST",
        "/management/controllers",
        {
            "name": "ftc-e2e",
            "kind": "console",
            "platform": PLATFORM,
            "version": CONTROLLER_VERSION,
        },
    )
    controller = {"id": enrolled["controller_id"], "credential": enrolled["credential"]}

    attached = asyncio.Event()

    async def on_frame(event: str, _data: dict) -> None:
        if event == "connection_state":
            attached.set()

    # Switch places an agent only on a controller that is connected (its
    # socket attached, which the stream's first frame says) and that has said
    # it can run the agent's provider.
    connected = asyncio.create_task(run_controller(http, controller, on_frame))
    try:
        waiting = asyncio.create_task(attached.wait())
        await asyncio.wait(
            [connected, waiting], timeout=20, return_when=asyncio.FIRST_COMPLETED
        )
        waiting.cancel()
        if connected.done():
            connected.result()
        if not attached.is_set():
            raise RuntimeError("the controller's socket did not attach within 20s")
        token = await controller_token(http, controller)
        async with http.put(
            f"{SWITCH}/v1/management/controllers/{controller['id']}/status",
            headers={"Authorization": f"Bearer {token}"},
            json=status_report(1),
        ) as r:
            if r.status != 200:
                raise RuntimeError(f"controller status: {r.status} {await r.text()}")
        agents: dict[str, dict] = {}
        for name, description in AGENTS.items():
            created = await gateway(
                http,
                cookie,
                "POST",
                "/management/agents",
                {
                    "name": name,
                    "description": description,
                    "controller_id": controller["id"],
                    "desired_state": "running",
                    "definition": {"provider": "claude"},
                },
            )
            agents[name] = {"id": created["agent_id"], "controller": controller}
    finally:
        connected.cancel()
        await asyncio.gather(connected, return_exceptions=True)
    return controller, agents


async def setup() -> None:
    e = env()
    state: dict = {"agents": {}, "rooms": {}}
    async with aiohttp.ClientSession() as http:
        cookie = await gateway_login(http, e)
        state["controller"], state["agents"] = await place_agents(http, cookie)
        helper = state["agents"]["helper"]
        # The Mattermost person `user` is linked to the admin who owns all
        # three agents, so an owner-only policy would let `user` instruct
        # private-bot. Only the helper agent may, which leaves no person in
        # these rooms able to instruct it.
        await gateway(
            http,
            cookie,
            "PUT",
            f"/agents/{state['agents']['private-bot']['id']}/addressing-policy",
            {
                "policy": {
                    "rules": [
                        {
                            "rooms": "*",
                            "room_groups": "*",
                            "users": [],
                            "agents": [helper["id"]],
                        }
                    ]
                }
            },
        )
        for name in ("helper", "reviewer"):
            await gateway(
                http,
                cookie,
                "PUT",
                f"/agents/{state['agents'][name]['id']}/addressing-policy",
                {"policy": None},
            )

        admin_token = await mm_login(
            http, e["MATTERMOST_ADMIN_USER"], e["MATTERMOST_ADMIN_PASSWORD"]
        )
        async with http.get(
            f"{MM}/api/v4/teams/name/{e['MATTERMOST_TEAM_NAME']}",
            headers=mm_headers(admin_token),
        ) as r:
            team_id = (await r.json())["id"]
        previous = json.loads(STATE.read_text()) if STATE.exists() else {}
        bob_password = previous.get("bob_password") or "Bob-" + uuid.uuid4().hex[:12]
        async with http.post(
            f"{MM}/api/v4/users",
            headers=mm_headers(admin_token),
            json={
                "username": "bob",
                "email": "bob@example.test",
                "password": bob_password,
            },
        ) as r:
            if r.status not in (200, 201):
                raise RuntimeError(f"create bob: {r.status} {await r.text()}")
            bob_id = (await r.json())["id"]
        async with http.post(
            f"{MM}/api/v4/teams/{team_id}/members",
            headers=mm_headers(admin_token),
            json={"team_id": team_id, "user_id": bob_id},
        ) as r:
            r.raise_for_status()
        state["bob_password"] = bob_password
        async with http.get(
            f"{MM}/api/v4/users/username/{e['MATTERMOST_USER']}",
            headers=mm_headers(admin_token),
        ) as r:
            user_id = (await r.json())["id"]

        bridges = await op(http, helper, "list_bridges", {})
        bridge_list = (
            bridges if isinstance(bridges, list) else bridges.get("bridges", [])
        )
        bridge_id = next(b["id"] for b in bridge_list if b["type"] == "mattermost")
        rooms = {
            "follow-ups": ["helper", "reviewer", "private-bot"],
            "main-agent": ["helper", "reviewer", "private-bot"],
            "auto-route": ["helper", "reviewer", "private-bot"],
        }
        for key, members in rooms.items():
            created = await op(
                http,
                helper,
                "create_room",
                {
                    "name": f"ftc-{key}",
                    "description": f"Follow-the-conversation proof: {key}",
                    "agent_names": members,
                    "bridge_id": bridge_id,
                    "channel_type": "channel_public",
                },
            )
            channel = None
            for _ in range(20):
                async with http.get(
                    f"{MM}/api/v4/teams/{team_id}/channels/name/ftc-{key}",
                    headers=mm_headers(admin_token),
                ) as r:
                    if r.status == 200:
                        channel = (await r.json())["id"]
                        break
                await asyncio.sleep(1)
            if channel is None:
                raise RuntimeError(f"no Mattermost channel for ftc-{key}")
            for uid in (user_id, bob_id):
                async with http.post(
                    f"{MM}/api/v4/channels/{channel}/members",
                    headers=mm_headers(admin_token),
                    json={"user_id": uid},
                ) as r:
                    r.raise_for_status()
            state["rooms"][key] = {"id": created["id"], "channel_id": channel}
    STATE.write_text(json.dumps(state, indent=2))
    print(json.dumps({k: v["id"] for k, v in state["rooms"].items()}, indent=2))


async def playground() -> None:
    """A fresh room with all three agents, for trying the rules by hand."""
    e = env()
    state = load_state()
    async with aiohttp.ClientSession() as http:
        helper = state["agents"]["helper"]
        admin_token = await mm_login(
            http, e["MATTERMOST_ADMIN_USER"], e["MATTERMOST_ADMIN_PASSWORD"]
        )
        async with http.get(
            f"{MM}/api/v4/teams/name/{e['MATTERMOST_TEAM_NAME']}",
            headers=mm_headers(admin_token),
        ) as r:
            team_id = (await r.json())["id"]
        bridges = await op(http, helper, "list_bridges", {})
        bridge_list = (
            bridges if isinstance(bridges, list) else bridges.get("bridges", [])
        )
        bridge_id = next(b["id"] for b in bridge_list if b["type"] == "mattermost")
        created = await op(
            http,
            helper,
            "create_room",
            {
                "name": "playground",
                "description": "Try follow-the-conversation by hand",
                "agent_names": list(AGENTS),
                "bridge_id": bridge_id,
                "channel_type": "channel_public",
            },
        )
        channel = None
        for _ in range(20):
            async with http.get(
                f"{MM}/api/v4/teams/{team_id}/channels/name/playground",
                headers=mm_headers(admin_token),
            ) as r:
                if r.status == 200:
                    channel = (await r.json())["id"]
                    break
            await asyncio.sleep(1)
        for username in (e["MATTERMOST_USER"], "bob"):
            async with http.get(
                f"{MM}/api/v4/users/username/{username}",
                headers=mm_headers(admin_token),
            ) as r:
                uid = (await r.json())["id"]
            async with http.post(
                f"{MM}/api/v4/channels/{channel}/members",
                headers=mm_headers(admin_token),
                json={"user_id": uid},
            ) as r:
                r.raise_for_status()
        state["rooms"]["playground"] = {"id": created["id"], "channel_id": channel}
    STATE.write_text(json.dumps(state, indent=2))
    print(created["id"])


# ── Scripted agents ─────────────────────────────────────────────────────────


async def run_agents(state: dict) -> None:
    """Run the controller, and the scripted agents on it: record every message
    each agent is sent, and reply to the ones addressed to it by a person."""
    names = {agent["id"]: name for name, agent in state["agents"].items()}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as http:

        async def on_frame(event_name: str, data: dict) -> None:
            if event_name == "connection_state":
                print(
                    f"controller connected: {', '.join(sorted(names.values()))}",
                    flush=True,
                )
                return
            if event_name != "agent.event" or data["agent_id"] not in names:
                return
            name = names[data["agent_id"]]
            event = data["event"]
            if event.get("type") != "message":
                return
            p = event["payload"]
            record = {
                "agent": name,
                "room_id": event["room_id"],
                "message_id": p["message_id"],
                "sender_name": p.get("sender_name"),
                "body": p.get("body"),
                "thread_id": p.get("thread_id"),
                "addressed": p.get("addressed"),
                "at": time.time(),
            }
            with RECEIVED.open("a") as f:
                f.write(json.dumps(record) + "\n")
            if p.get("addressed") and p.get("sender_name") not in AGENTS:
                asyncio.create_task(reply(http, name, state["agents"][name], event))

        await run_controller(http, state["controller"], on_frame)


def why(message_id: str, name: str) -> str:
    """The server's own reason this agent got the message, read from its log."""
    pattern = f"message={message_id} agent={name} "
    for line in reversed(SERVER_LOG.read_text().splitlines()[-4000:]):
        if "Decision routing:" in line and f"{pattern}outcome=delivered" in line:
            return "via the decision service (nobody was tagged)"
        if "Follow the conversation:" in line and pattern in line:
            route = re.search(r"route=(\S+)", line).group(1)
            reason = line.split("reason=", 1)[1]
            label = {
                "thread_follow_up": "a thread follow-up",
                "channel_follow_up": "a channel follow-up",
                "main_agent": "this room's main agent rule",
            }.get(route, route)
            return f"via {label} ({reason})"
    return "because I was mentioned"


async def reply(
    http: aiohttp.ClientSession, name: str, agent: dict, event: dict
) -> None:
    p = event["payload"]
    await asyncio.sleep(0.3)
    reason = why(p["message_id"], name)
    try:
        await op(
            http,
            agent,
            "post_message",
            {
                "body": f"[{name}] I got: “{(p.get('body') or '')[:80].replace('@', '(at)')}” — {reason}",
                "thread_id": p.get("thread_id"),
            },
            event["room_id"],
        )
    except Exception as exc:  # noqa: BLE001 — a test agent reports and carries on
        print(f"{name} could not reply: {exc}", flush=True)


async def agents() -> None:
    await run_agents(load_state())


# ── Stub decision service ───────────────────────────────────────────────────

# Keywords to the agent the stub picks, first match wins. A real decision
# service reads the room's context; the stub only needs to be predictable.
DECIDER_RULES = [
    (("review", "pull request", " pr "), "reviewer"),
    (("setup", "set up", "run ", "tests", "just "), "helper"),
]


def stub_pick(text: str, candidates: list[str]) -> str | None:
    lowered = f" {text.lower()} "
    for words, agent in DECIDER_RULES:
        if agent in candidates and any(word in lowered for word in words):
            return agent
    return None


async def decider() -> None:
    """Answer Switch's decision requests the way the real service does, by
    keyword, and log each request so the report can show what Switch sent."""
    log = HERE / "decider.jsonl"

    async def decide(request: web.Request) -> web.Response:
        body = await request.json()
        candidates = [a["name"] for a in body["agents"]]
        pick = stub_pick(body["message"]["text"], candidates)
        with log.open("a") as f:
            f.write(json.dumps({"request": body, "pick": pick}) + "\n")
        return web.json_response(
            {
                "agent": pick,
                "model_choice": pick or "none",
                "confidence": 0.99 if pick else 0.9,
                "threshold": 0.6,
                "reason": "stub: keyword match" if pick else "stub: no keyword",
                "model": "stub",
                "latency_ms": 1.0,
            }
        )

    app = web.Application()
    app.router.add_post("/decide", decide)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", DECIDER_PORT).start()
    print(
        f"stub decision service on http://127.0.0.1:{DECIDER_PORT}/decide", flush=True
    )
    await asyncio.Event().wait()


# ── Scenarios ───────────────────────────────────────────────────────────────

# Each step: (who, text, where, expected agents that receive it as addressed).
# where: "top" for a channel message, or "thread:<label>" to reply under the
# Mattermost post an earlier step labelled. A step may label its own post with
# "label=<name>"; "answer:<agent>" labels the agent's reply to that step.
SCENARIOS = [
    {
        "id": "S1",
        "room": "follow-ups",
        "title": "A mention works exactly as today",
        "steps": [
            (
                "user",
                "@helper what does just up do?",
                "top",
                {"helper"},
                "answer:helper=a1",
            )
        ],
    },
    {
        "id": "S2",
        "room": "follow-ups",
        "title": "Rule 1: a reply in the agent's thread reaches it, no @ needed",
        "steps": [
            (
                "user",
                "why does it need two database roles?",
                "thread:a1",
                {"helper"},
                None,
            )
        ],
    },
    {
        "id": "S3",
        "room": "follow-ups",
        "title": "In a thread, a mention still wins",
        "steps": [
            (
                "user",
                "@reviewer what do you think of that?",
                "thread:a1",
                {"reviewer"},
                None,
            )
        ],
    },
    {
        "id": "S4",
        "room": "follow-ups",
        "title": "Rule 1: the agent that spoke last owns the thread",
        "steps": [
            (
                "user",
                "can you double-check the tests?",
                "thread:a1",
                {"reviewer"},
                None,
            )
        ],
    },
    {
        "id": "S5",
        "room": "follow-ups",
        "title": '"thanks" in a thread wakes nobody',
        "steps": [("user", "thanks!", "thread:a1", set(), None)],
    },
    {
        "id": "S6",
        "room": "follow-ups",
        "title": "Rule 2: the next channel message after an answer reaches that agent",
        "steps": [
            (
                "user",
                "@helper what does just migrate do?",
                "top",
                {"helper"},
                "answer:helper",
            ),
            ("user", "and what does just down do?", "top", {"helper"}, "answer:helper"),
            ("user", "and just reset?", "top", {"helper"}, "answer:helper"),
        ],
    },
    {
        "id": "S7",
        "room": "follow-ups",
        "title": "Rule 2 stops when someone else speaks",
        "steps": [
            (
                "user",
                "@helper where is addressing decided?",
                "top",
                {"helper"},
                "answer:helper",
            ),
            ("bob", "lunch at 1 anyone?", "top", set(), None),
            ("user", "and which file has the tests?", "top", set(), None),
        ],
    },
    {
        "id": "S8",
        "room": "follow-ups",
        "title": "Rule 2 stops after the window (20 seconds in this run)",
        "steps": [
            (
                "user",
                "@helper what port does the gateway use?",
                "top",
                {"helper"},
                "answer:helper",
            ),
            ("wait", 25),
            ("user", "and the Mattermost port?", "top", set(), None),
        ],
    },
    {
        "id": "S9",
        "room": "follow-ups",
        "title": "A question to the room with no exchange reaches nobody",
        "steps": [("bob", "anyone know why the deploy failed?", "top", set(), None)],
    },
    {
        "id": "S10",
        "room": "follow-ups",
        "title": "A follow-up the sender isn't allowed to send is dropped quietly",
        "steps": [
            ("user", "@private-bot can you help me?", "top", set(), "label=p1"),
            ("user", "hello? are you there?", "thread:p1", set(), None),
        ],
    },
    {
        "id": "S11",
        "room": "main-agent",
        "title": "Rule 3: after !assign-agent, every message reaches the main agent",
        "steps": [
            (
                "cmd",
                "user",
                "!assign-agent @helper",
                "Routing here is now **One agent",
            ),
            ("bob", "anyone know why the deploy failed?", "top", {"helper"}, None),
            ("user", "morning all", "top", {"helper"}, None),
        ],
    },
    {
        "id": "S12",
        "room": "main-agent",
        "title": "In a main-agent room, a mention still wins",
        "steps": [
            ("user", "@reviewer can you look at my PR?", "top", {"reviewer"}, None)
        ],
    },
    {
        "id": "S14",
        "room": "main-agent",
        "title": "!unassign-agent ends it, and you can't assign an agent that won't take your instructions",
        "steps": [
            ("cmd", "user", "!unassign-agent", "Routing here is now **Follow-ups**"),
            ("bob", "has anyone seen the build logs?", "top", set(), None),
            (
                "cmd",
                "user",
                "!assign-agent @reviewer",
                "Routing here is now **One agent",
            ),
            ("bob", "can someone check the release notes?", "top", {"reviewer"}, None),
            ("cmd", "user", "!unassign-agent", "Routing here is now **Follow-ups**"),
            (
                "cmd",
                "user",
                "!assign-agent @private-bot",
                "You can't send every message to",
            ),
        ],
    },
    {
        "id": "S13",
        "room": "follow-ups",
        "title": "!follow-ups off stops follow-ups in a room; !follow-ups on brings them back",
        "steps": [
            (
                "user",
                "@helper what does just test do?",
                "top",
                {"helper"},
                "answer:helper=f1",
            ),
            ("cmd", "user", "!follow-ups off", "Routing here is now **Mentions only**"),
            ("user", "and how long does it take?", "thread:f1", set(), None),
            ("cmd", "user", "!follow-ups on", "Routing here is now **Follow-ups**"),
            ("user", "and which tests are slow?", "thread:f1", {"helper"}, None),
        ],
    },
    {
        "id": "S15",
        "room": "follow-ups",
        "title": "Without !auto-route, an untagged question still reaches nobody",
        "steps": [("bob", "how do I run the local setup?", "top", set(), None)],
    },
    {
        "id": "S16",
        "room": "auto-route",
        "title": "!auto-route on, then an untagged question reaches the agent the decision service picks",
        "steps": [
            ("cmd", "user", "!auto-route on", "Routing here is now **Auto-route**"),
            (
                "user",
                "how do I run the local setup?",
                "top",
                {"helper"},
                "answer:helper=r1",
            ),
        ],
    },
    {
        "id": "S17",
        "room": "auto-route",
        "title": '"thanks" and people talking to each other reach nobody',
        "steps": [
            ("user", "thanks!", "top", set(), None),
            ("bob", "lunch at 1 anyone?", "top", set(), None),
        ],
    },
    {
        "id": "S18",
        "room": "auto-route",
        "title": "In an auto-route room, the decision service decides thread replies, not the last agent to speak",
        "steps": [
            (
                "user",
                "can you review my change to the readme?",
                "thread:r1",
                {"reviewer"},
                "answer:reviewer",
            ),
            ("user", "and how do I run the tests?", "thread:r1", {"helper"}, None),
        ],
    },
    {
        "id": "S19",
        "room": "auto-route",
        "title": "!auto-route off: untagged questions reach nobody again",
        "steps": [
            ("cmd", "user", "!auto-route off", "Routing here is now **Follow-ups**"),
            ("bob", "how do I set up the database?", "top", set(), None),
        ],
    },
]


UNTAGGED = {"thanks!"}


def received() -> list[dict]:
    if not RECEIVED.exists():
        return []
    return [
        json.loads(line) for line in RECEIVED.read_text().splitlines() if line.strip()
    ]


async def wait_for_agent_reply(
    http, token, channel_id, agent, after_ms, timeout=20
) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for post in await mm_posts(http, token, channel_id):
            if post["create_at"] > after_ms and post["message"].startswith(
                f"[{agent}] I got"
            ):
                return post
        await asyncio.sleep(0.5)
    raise RuntimeError(f"no reply from {agent}")


async def run() -> None:
    e = env()
    state = load_state()
    log_offset = SERVER_LOG.stat().st_size
    RECEIVED.write_text("")
    start_ms = int(time.time() * 1000)
    results = []
    async with aiohttp.ClientSession() as http:
        tokens = {
            "user": await mm_login(
                http, e["MATTERMOST_USER"], e["MATTERMOST_USER_PASSWORD"]
            ),
            "bob": await mm_login(http, "bob", state["bob_password"]),
        }
        labels: dict[str, str] = {}
        for scenario in SCENARIOS:
            room = state["rooms"][scenario["room"]]
            channel = room["channel_id"]
            step_results = []
            for step in scenario["steps"]:
                if step[0] == "wait":
                    await asyncio.sleep(step[1])
                    step_results.append({"wait": step[1]})
                    continue
                if step[0] == "cmd":
                    _, who, command, expect_reply = step
                    before_ms = int(time.time() * 1000)
                    await mm_post(http, tokens[who], channel, command)
                    reply_text = None
                    for _ in range(40):
                        for post in await mm_posts(http, tokens[who], channel):
                            if (
                                post["create_at"] > before_ms
                                and expect_reply in post["message"]
                            ):
                                reply_text = post["message"]
                        if reply_text:
                            break
                        await asyncio.sleep(0.5)
                    step_results.append(
                        {
                            "cmd": command,
                            "who": who,
                            "reply": reply_text,
                            "ok": reply_text is not None,
                        }
                    )
                    continue
                who, text, where, expected, label = step
                # Small talk is sent exactly as a person would type it: a tag
                # would make it more than "thanks".
                untagged = text in UNTAGGED
                tagged = text if untagged else f"{text} [{scenario['id']}]"
                root = (
                    labels[where.split(":", 1)[1]]
                    if where.startswith("thread:")
                    else ""
                )
                before_ms = int(time.time() * 1000)
                post_id = await mm_post(http, tokens[who], channel, tagged, root)
                if label and label.startswith("label="):
                    labels[label[6:]] = post_id
                if label and label.startswith("answer:"):
                    agent_part = label[7:]
                    agent_name, _, answer_label = agent_part.partition("=")
                    answer = await wait_for_agent_reply(
                        http, tokens["user"], channel, agent_name, before_ms
                    )
                    if answer_label:
                        labels[answer_label] = answer["id"]
                else:
                    await asyncio.sleep(5)
                step_results.append(
                    {
                        "who": who,
                        "text": tagged,
                        "key": text
                        if untagged
                        else " ".join(text.split()[-3:]) + f" [{scenario['id']}]",
                        "where": where,
                        "expected": sorted(expected),
                    }
                )
            results.append({**scenario, "step_results": step_results})
        await asyncio.sleep(3)
        transcripts = {
            key: [
                p
                for p in await mm_posts(http, tokens["user"], room["channel_id"])
                if p["create_at"] >= start_ms
            ]
            for key, room in state["rooms"].items()
        }
        user_ids = sorted(
            {p["user_id"] for posts in transcripts.values() for p in posts}
        )
        async with http.post(
            f"{MM}/api/v4/users/ids", headers=mm_headers(tokens["user"]), json=user_ids
        ) as r:
            names = {u["id"]: u["username"] for u in await r.json()}
        for posts in transcripts.values():
            for p in posts:
                p["_who"] = names.get(p["user_id"], p["user_id"][:6])
    log_text = SERVER_LOG.read_text()[log_offset:]
    failed = write_report(results, received(), log_text, transcripts, state)
    if failed:
        raise SystemExit(f"{failed} scenario(s) failed; see {HERE / 'report.md'}")


def write_report(results, events, log_text, transcripts, state) -> int:
    """Write report.md and return how many scenarios failed."""
    ftc_lines = [
        line
        for line in log_text.splitlines()
        if "Follow the conversation:" in line or "Decision routing:" in line
    ]
    out = ["# Follow the conversation: end-to-end proof", ""]
    out.append(
        f"Run at {time.strftime('%Y-%m-%d %H:%M:%S')} against a local Switch built from the branch, with Mattermost."
    )
    out.append("")
    passed = failed = 0
    summary = []
    body = []
    for sc in results:
        sc_ok = True
        body.append(f"## {sc['id']}: {sc['title']}")
        body.append(f"Room: `ftc-{sc['room']}`")
        body.append("")
        body.append(
            "| Step | Sent by | Message | Expected to reach | Actually reached | Result |"
        )
        body.append("|---|---|---|---|---|---|")
        logs_for_sc = []
        for i, st in enumerate(sc["step_results"], 1):
            if "wait" in st:
                body.append(f"| {i} | — | *waited {st['wait']} seconds* | | | |")
                continue
            if "cmd" in st:
                sc_ok &= st["ok"]
                answer = (st["reply"] or "no reply").split(".")[0]
                body.append(
                    f"| {i} | {st['who']} | `{st['cmd']}` (command) | Switch confirms | {answer} | {'✅ pass' if st['ok'] else '❌ FAIL'} |"
                )
                continue
            mine = [
                ev
                for ev in events
                if ev["body"]
                and ev["body"].strip().endswith(st["key"])
                and ev["sender_name"] not in AGENTS
            ]
            reached = sorted({ev["agent"] for ev in mine if ev["addressed"]})
            seen_by = sorted({ev["agent"] for ev in mine})
            ok = reached == st["expected"] and bool(seen_by)
            sc_ok &= ok
            where = "thread reply" if st["where"].startswith("thread") else "channel"
            body.append(
                f"| {i} | {st['who']} | {st['text']} ({where}) | {', '.join(st['expected']) or 'nobody'} | "
                f"{', '.join(reached) or 'nobody'} | {'✅ pass' if ok else '❌ FAIL'} |"
            )
            ids = {ev["message_id"] for ev in mine}
            for line in ftc_lines:
                if any(f"message={mid} " in line for mid in ids):
                    logs_for_sc.append(
                        f"step {i}: "
                        + re.split(
                            r"(?:Follow the conversation|Decision routing): ",
                            line,
                            maxsplit=1,
                        )[1]
                    )
        body.append("")
        body.append("Server log lines for these messages:")
        body.append("")
        body.append("```")
        body.extend(logs_for_sc or ["(none: the rules did not run for these messages)"])
        body.append("```")
        body.append("")
        summary.append(
            f"| {sc['id']} | {sc['title']} | {'✅ pass' if sc_ok else '❌ FAIL'} |"
        )
        passed += sc_ok
        failed += not sc_ok
    out.append(f"**{passed} of {passed + failed} scenarios passed.**")
    out.append("")
    out.append("| Scenario | What it shows | Result |")
    out.append("|---|---|---|")
    out.extend(summary)
    out.append("")
    out.extend(body)
    out.append("## Mattermost transcripts")
    out.append("")
    for key, posts in transcripts.items():
        out.append(f"### ftc-{key}")
        out.append("")
        out.append("```")
        for p in posts:
            if p.get("type"):
                continue
            who = p["_who"]
            indent = "    ↳ " if p.get("root_id") else ""
            out.append(f"{indent}{who}: {p['message']}")
        out.append("```")
        out.append("")
    report = HERE / "report.md"
    report.write_text("\n".join(out))
    print("\n".join(out[: 8 + len(summary)]))
    print(f"\nreport: {report}")
    return failed


if __name__ == "__main__":
    asyncio.run(
        {
            "setup": setup,
            "agents": agents,
            "decider": decider,
            "run": run,
            "playground": playground,
        }[sys.argv[1]]()
    )
