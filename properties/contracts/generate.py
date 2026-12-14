#!/usr/bin/env python3
"""Generate deterministic, language-agnostic contract files in `properties/contracts/`.

    uv run --project core python properties/contracts/generate.py

Every artifact is written with sorted keys and stable formatting so any
contract drift shows up as a clean diff and fails `test_contracts.py`.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from fastapi import FastAPI

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = Path(__file__).resolve().parent

from switch_core.addressing import (  # noqa: E402
    ANY,
    AddressingPolicy,
    AddressingRule,
    owner_and_owner_agents_policy,
    owner_only_policy,
)
from switch_core.bridges.agent.app import create_agent_bridge_app  # noqa: E402
from switch_core.bridges.agent.operations import declared_operations  # noqa: E402
from switch_core.bridges.collaboration.chunking import split_markdown  # noqa: E402
from switch_core.bridges.collaboration.slack.adapter import (  # noqa: E402
    SlackAdapter,
    SlackConnectionConfig,
    SlackUser,
)
from switch_core.clients.mentions import mention_regex, mentionable_text  # noqa: E402
from switch_core.db import (  # noqa: E402
    agent_event_notify_ddl,
    auth_rows_notify_ddl,
    membership_notify_ddl,
    notify_ddl,
    room_access_notify_ddl,
    session_activity_notify_ddl,
)
from switch_core.keys import Keyring, Purpose  # noqa: E402
from switch_core.signals import SIGNAL_CHANNEL  # noqa: E402
from switch_core.transport.content import (  # noqa: E402
    EDITED_AT_KEY,
    edited_content,
    media_content,
    message_content,
    thread_relation,
)


def _write(name: str, payload: Any) -> None:
    path = OUT_DIR / name
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _build_crypto_vectors() -> dict[str, Any]:
    k2_secret = "k2-contract-test-secret-0123456789abcdef"
    k1_secret = "k1-contract-test-secret-fedcba9876543210"
    legacy_secret = "legacy-jwt-secret-contract-test-value"
    secret_keys_str = f"k2:{k2_secret},k1:{k1_secret}"
    keyring = Keyring.parse(secret_keys_str, legacy_secret=legacy_secret)

    hkdf_vectors = []
    for key_id in ("k2", "k1"):
        for purpose in Purpose:
            derived = keyring.derive(purpose, key_id)
            hkdf_vectors.append(
                {
                    "key_id": key_id,
                    "purpose": purpose.value,
                    "info": f"switch:{purpose.value}",
                    "derived_hex": derived.hex(),
                }
            )

    # Deterministic Fernet ciphertexts via public encrypt_at_time + fixed IV
    # so regenerating crypto-vectors.json is byte-identical across runs.
    fixed_ts = 1700000000
    fixed_iv = bytes(range(16))
    plaintext = "switch-contract-secret-payload"
    f_k2 = Fernet(base64.urlsafe_b64encode(keyring.derive(Purpose.AT_REST, "k2")))
    f_k1 = Fernet(base64.urlsafe_b64encode(keyring.derive(Purpose.AT_REST, "k1")))
    legacy_fernet_key = base64.urlsafe_b64encode(
        hashlib.sha256(legacy_secret.encode()).digest()
    )
    f_legacy = Fernet(legacy_fernet_key)

    with patch("os.urandom", return_value=fixed_iv):
        ct_k2 = f"k1$k2${f_k2.encrypt_at_time(plaintext.encode(), fixed_ts).decode()}"
        ct_k1 = f"k1$k1${f_k1.encrypt_at_time(plaintext.encode(), fixed_ts).decode()}"
        ct_legacy = f_legacy.encrypt_at_time(plaintext.encode(), fixed_ts).decode()

    assert keyring.decrypt(ct_k2) == plaintext
    assert keyring.decrypt(ct_k1) == plaintext
    assert keyring.decrypt(ct_legacy) == plaintext

    return {
        "contract_version": 1,
        "secret_keys": secret_keys_str,
        "legacy_secret": legacy_secret,
        "encrypted_prefix": "k1$",
        "hkdf_vectors": hkdf_vectors,
        "encryption_vectors": [
            {
                "name": "primary_key_k2",
                "ciphertext": ct_k2,
                "expected_plaintext": plaintext,
                "key_id": "k2",
            },
            {
                "name": "rotated_secondary_key_k1",
                "ciphertext": ct_k1,
                "expected_plaintext": plaintext,
                "key_id": "k1",
            },
            {
                "name": "legacy_jwt_secret_fallback",
                "ciphertext": ct_legacy,
                "expected_plaintext": plaintext,
                "key_id": None,
            },
        ],
        "undecryptable_vectors": [
            {
                "name": "retired_key_id",
                "ciphertext": ct_k1,
                "secret_keys": f"k2:{k2_secret}",
                "legacy_secret": None,
            },
            {
                "name": "malformed_prefix_without_separator",
                "ciphertext": "k1$noseparator",
                "secret_keys": secret_keys_str,
                "legacy_secret": None,
            },
        ],
    }


def _build_addressing_vectors() -> dict[str, Any]:
    known = ["alpha", "alpha-bot", "beta_2", "ops.helper", "reviewer"]
    mention_cases = [
        ("direct_single", "Hey @alpha please check", known),
        ("case_insensitive", "PING @ALPHA and @Beta_2!", known),
        ("prefix_disambiguation", "Ask @alpha-bot", known),
        (
            "code_span_ignored",
            "Do not ping `@alpha` in inline code, only @beta_2",
            known,
        ),
        ("fenced_code_not_stripped", "```\n@alpha\n```\nHi @ops.helper", known),
        ("email_not_a_mention", "Mail user@alpha.example.com about @reviewer", known),
        ("punctuation_boundaries", "(@alpha), [@beta_2]: check @ops.helper!", known),
        ("no_mentions", "Just people talking about alpha without tagging", known),
    ]

    def _matched_mentions(body: str, names: list[str]) -> list[str]:
        cleaned = mentionable_text(body)
        return sorted(name for name in names if mention_regex(name).search(cleaned))

    mention_vectors = [
        {
            "name": name,
            "body": body,
            "known_names": names,
            "expected_mentions": _matched_mentions(body, names),
        }
        for name, body, names in mention_cases
    ]

    policy_cases: list[tuple[str, AddressingPolicy, dict[str, Any]]] = [
        (
            "open_policy_allows_stranger",
            AddressingPolicy(rules=[]),
            {
                "room_id": "r1",
                "group_id": None,
                "sender_kind": "user",
                "sender_id": "stranger",
                "sender_user_ids": ["stranger"],
                "sender_owner_user_id": None,
                "owner_user_id": "owner-1",
            },
        ),
        (
            "owner_only_allows_owner",
            owner_only_policy([]),
            {
                "room_id": "r1",
                "group_id": None,
                "sender_kind": "user",
                "sender_id": "owner-1",
                "sender_user_ids": ["owner-1"],
                "sender_owner_user_id": None,
                "owner_user_id": "owner-1",
            },
        ),
        (
            "owner_only_refuses_stranger",
            owner_only_policy([]),
            {
                "room_id": "r1",
                "group_id": None,
                "sender_kind": "user",
                "sender_id": "stranger",
                "sender_user_ids": ["stranger"],
                "sender_owner_user_id": None,
                "owner_user_id": "owner-1",
            },
        ),
        (
            "owner_and_agents_allows_owners_agent",
            owner_and_owner_agents_policy(),
            {
                "room_id": "r1",
                "group_id": None,
                "sender_kind": "agent",
                "sender_id": "a-own",
                "sender_user_ids": [],
                "sender_owner_user_id": "owner-1",
                "owner_user_id": "owner-1",
            },
        ),
        (
            "owner_and_agents_refuses_other_agent",
            owner_and_owner_agents_policy(),
            {
                "room_id": "r1",
                "group_id": None,
                "sender_kind": "agent",
                "sender_id": "a-other",
                "sender_user_ids": [],
                "sender_owner_user_id": "owner-2",
                "owner_user_id": "owner-1",
            },
        ),
        (
            "scoped_room_rule_allows_in_room",
            AddressingPolicy(
                rules=[
                    AddressingRule(
                        rooms=["r-allowed"],
                        room_groups=ANY,
                        users=["bob"],
                        agents=[],
                        owner=True,
                    )
                ]
            ),
            {
                "room_id": "r-allowed",
                "group_id": None,
                "sender_kind": "user",
                "sender_id": "bob",
                "sender_user_ids": ["bob"],
                "sender_owner_user_id": None,
                "owner_user_id": "owner-1",
            },
        ),
        (
            "scoped_room_rule_refuses_other_room",
            AddressingPolicy(
                rules=[
                    AddressingRule(
                        rooms=["r-allowed"],
                        room_groups=ANY,
                        users=["bob"],
                        agents=[],
                        owner=True,
                    )
                ]
            ),
            {
                "room_id": "r-other",
                "group_id": None,
                "sender_kind": "user",
                "sender_id": "bob",
                "sender_user_ids": ["bob"],
                "sender_owner_user_id": None,
                "owner_user_id": "owner-1",
            },
        ),
    ]
    policy_vectors = []
    for name, policy, args in policy_cases:
        allowed = policy.allows(
            room_id=args["room_id"],
            group_id=args["group_id"],
            sender_kind=args["sender_kind"],
            sender_id=args["sender_id"],
            sender_user_ids=args["sender_user_ids"],
            sender_owner_user_id=args["sender_owner_user_id"],
            owner_user_id=args["owner_user_id"],
        )
        policy_vectors.append(
            {
                "name": name,
                "policy": policy.model_dump(mode="json"),
                "input": args,
                "expected_allowed": allowed,
            }
        )

    return {
        "contract_version": 1,
        "mention_vectors": mention_vectors,
        "policy_vectors": policy_vectors,
    }


def _build_bridge_format_vectors() -> dict[str, Any]:
    split_cases = [
        ("short_no_split", "Hello world", 80),
        ("two_paragraphs", "First paragraph.\n\nSecond paragraph.", 22),
        (
            "fenced_code_reopened",
            "Intro\n```python\nx = 1\ny = 2\nz = 3\n```\nDone",
            28,
        ),
        ("overlong_word", "a" * 35, 15),
    ]
    split_vectors = [
        {
            "name": name,
            "text": body,
            "limit": limit,
            "expected_parts": split_markdown(body, limit),
        }
        for name, body, limit in split_cases
    ]

    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="placeholder-bot-credential",
            app_token="placeholder-app-credential",
            workspace_id="T00000001",
        )
    )
    adapter._user_cache = {"U100": SlackUser(name="ada", display_name="Ada")}
    adapter._username_to_id = {"ada": "U100"}
    slack_cases = [
        ("mention_and_link", "Hi @ada see [docs](https://example.com/a(1))"),
        ("escape_spelled_out_syntax", "Literal <@U999> <!here> a < b & c"),
        ("bold_and_code", "Use **bold** and `inline @ada` here"),
    ]
    slack_vectors = []
    for name, text in slack_cases:
        outbound = adapter.translate_outbound(text)
        inbound = adapter.translate_inbound(outbound)
        slack_vectors.append(
            {
                "name": name,
                "input": text,
                "expected_outbound": outbound,
                "expected_roundtrip": inbound,
            }
        )

    return {
        "contract_version": 1,
        "split_vectors": split_vectors,
        "slack_vectors": slack_vectors,
    }


def _build_wire_legacy() -> dict[str, Any]:
    plain = message_content("Hello room", sender_name="alpha")
    md_threaded = message_content(
        "Hello **world**",
        sender_name="alpha",
        format="markdown",
        thread_root_id="ev-root-1",
        extra_content={"com.switch.origin": "agent"},
    )
    file_no_caption = media_content(
        "mxc://switch.local/abc",
        "report.csv",
        "text/csv",
        1024,
        sender_name="alpha",
        msgtype="m.file",
    )
    image_with_caption = media_content(
        "mxc://switch.local/img1",
        "chart.png",
        "image/png",
        4096,
        sender_name="alpha",
        msgtype="m.image",
        caption="Quarterly chart",
        thread_root_id="ev-root-1",
        group={"id": "grp-1", "index": 0, "total": 2},
    )
    edited_plain = edited_content(
        plain, "Hello edited room", edited_at_ms=1700000001000
    )
    edited_media = edited_content(
        image_with_caption, "Updated chart", edited_at_ms=1700000002000
    )
    return {
        "contract_version": 1,
        "edited_at_key": EDITED_AT_KEY,
        "thread_relation": thread_relation("ev-root-1"),
        "samples": {
            "plain_text": plain,
            "markdown_threaded": md_threaded,
            "file_no_caption": file_no_caption,
            "image_with_caption_and_group": image_with_caption,
            "edited_plain": edited_plain,
            "edited_media": edited_media,
        },
    }


def _build_mcp_tools() -> dict[str, Any]:
    tools = [
        {
            "name": name,
            "description": inspect.cleandoc(op.description),
            "parameters": op.input_schema,
        }
        for name, op in sorted(declared_operations().items())
    ]
    return {
        "contract_version": 1,
        "tool_count": len(tools),
        "tools": tools,
    }


def _summarize_openapi(app: FastAPI) -> dict[str, Any]:
    raw = app.openapi()
    paths: dict[str, dict[str, Any]] = {}
    for path, methods in sorted(raw.get("paths", {}).items()):
        entry: dict[str, Any] = {}
        for method, spec in sorted(methods.items()):
            if method.lower() not in {"get", "post", "put", "patch", "delete", "head"}:
                continue
            params = sorted(
                (
                    {
                        "name": p["name"],
                        "in": p["in"],
                        "required": bool(p.get("required", False)),
                    }
                    for p in spec.get("parameters", [])
                ),
                key=lambda p: (p["in"], p["name"]),
            )
            responses = sorted(spec.get("responses", {}).keys())
            entry[method.upper()] = {
                "parameters": params,
                "has_request_body": "requestBody" in spec,
                "responses": responses,
            }
        if entry:
            paths[path] = entry
    return {
        "contract_version": 1,
        "openapi": raw.get("openapi"),
        "route_count": sum(len(m) for m in paths.values()),
        "paths": paths,
    }


def _load_e2e_surface() -> Any:
    path = REPO_ROOT / "scripts" / "e2e_surface.py"
    spec = importlib.util.spec_from_file_location("_contracts_e2e_surface", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_gateway_app() -> FastAPI:
    surface = _load_e2e_surface()
    return surface.gateway_app(surface._config(surface.KNOWN_FEATURE_FLAGS))


def _build_agent_bridge_app() -> FastAPI:
    surface = _load_e2e_surface()
    cfg = surface._config(surface.KNOWN_FEATURE_FLAGS)
    sig = inspect.signature(create_agent_bridge_app)
    kwargs: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if name == "config":
            kwargs[name] = cfg
        elif param.default is inspect.Parameter.empty:
            kwargs[name] = MagicMock()
    built = create_agent_bridge_app(**kwargs)
    return built[0] if isinstance(built, tuple) else built


def _normalize_ddl(sql: str) -> str:
    return " ".join(sql.split())


def _build_db_triggers() -> dict[str, Any]:
    entries = [
        (
            "messages",
            notify_ddl.MESSAGE_CHANNEL,
            notify_ddl.NOTIFY_FUNCTION_NAME,
            notify_ddl.NOTIFY_TRIGGER_NAME,
            notify_ddl.CREATE_NOTIFY_TRIGGER,
        ),
        (
            "agent_events",
            agent_event_notify_ddl.AGENT_EVENT_CHANNEL,
            agent_event_notify_ddl.AGENT_EVENT_NOTIFY_FUNCTION_NAME,
            agent_event_notify_ddl.AGENT_EVENT_NOTIFY_TRIGGER_NAME,
            agent_event_notify_ddl.CREATE_AGENT_EVENT_NOTIFY_TRIGGER,
        ),
        (
            "session_activity_items",
            session_activity_notify_ddl.SESSION_ACTIVITY_CHANNEL,
            session_activity_notify_ddl.SESSION_ACTIVITY_NOTIFY_FUNCTION,
            session_activity_notify_ddl.SESSION_ACTIVITY_ITEMS_TRIGGER_NAME,
            session_activity_notify_ddl.CREATE_ACTIVITY_TRIGGER,
        ),
        (
            "approval_requests",
            session_activity_notify_ddl.SESSION_ACTIVITY_CHANNEL,
            session_activity_notify_ddl.SESSION_ACTIVITY_NOTIFY_FUNCTION,
            session_activity_notify_ddl.APPROVAL_REQUESTS_INSERT_TRIGGER_NAME,
            session_activity_notify_ddl.CREATE_APPROVAL_INSERT_TRIGGER,
        ),
        (
            "approval_requests",
            session_activity_notify_ddl.SESSION_ACTIVITY_CHANNEL,
            session_activity_notify_ddl.SESSION_ACTIVITY_NOTIFY_FUNCTION,
            session_activity_notify_ddl.APPROVAL_REQUESTS_STATE_TRIGGER_NAME,
            session_activity_notify_ddl.CREATE_APPROVAL_STATE_TRIGGER,
        ),
        (
            "client_rooms",
            SIGNAL_CHANNEL,
            membership_notify_ddl.MEMBERSHIP_NOTIFY_FUNCTION_NAME,
            membership_notify_ddl.MEMBERSHIP_NOTIFY_TRIGGER_NAME,
            membership_notify_ddl.CREATE_MEMBERSHIP_NOTIFY_TRIGGER,
        ),
        (
            "room_agents",
            SIGNAL_CHANNEL,
            room_access_notify_ddl.ROOM_AGENT_NOTIFY_FUNCTION_NAME,
            room_access_notify_ddl.ROOM_AGENT_NOTIFY_TRIGGER_NAME,
            room_access_notify_ddl.CREATE_ROOM_AGENT_NOTIFY_TRIGGER,
        ),
        (
            "rooms",
            SIGNAL_CHANNEL,
            room_access_notify_ddl.ROOM_NOTIFY_FUNCTION_NAME,
            room_access_notify_ddl.ROOM_NOTIFY_TRIGGER_NAME,
            room_access_notify_ddl.CREATE_ROOM_NOTIFY_TRIGGER,
        ),
        (
            "usage_budgets",
            SIGNAL_CHANNEL,
            room_access_notify_ddl.BUDGETS_NOTIFY_FUNCTION_NAME,
            room_access_notify_ddl.BUDGETS_NOTIFY_TRIGGER_NAME,
            room_access_notify_ddl.CREATE_BUDGETS_NOTIFY_TRIGGER,
        ),
        (
            "agents",
            SIGNAL_CHANNEL,
            auth_rows_notify_ddl.AGENT_NOTIFY_FUNCTION_NAME,
            auth_rows_notify_ddl.AGENT_NOTIFY_TRIGGER_NAME,
            auth_rows_notify_ddl.CREATE_AGENT_NOTIFY_TRIGGER,
        ),
        (
            "agent_controllers",
            SIGNAL_CHANNEL,
            auth_rows_notify_ddl.CONTROLLER_NOTIFY_FUNCTION_NAME,
            auth_rows_notify_ddl.CONTROLLER_NOTIFY_TRIGGER_NAME,
            auth_rows_notify_ddl.CREATE_CONTROLLER_NOTIFY_TRIGGER,
        ),
    ]

    triggers: list[dict[str, str]] = []
    for table, channel, function, trigger, ddl in entries:
        normalized = _normalize_ddl(ddl)
        assert f"CREATE TRIGGER {trigger}" in normalized, normalized
        assert f"ON {table}" in normalized, normalized
        assert f"EXECUTE FUNCTION {function}()" in normalized, normalized
        triggers.append(
            {
                "table": table,
                "channel": channel,
                "function": function,
                "trigger": trigger,
                "ddl": normalized,
            }
        )

    return {
        "contract_version": 1,
        "writer_announces_setting": notify_ddl.WRITER_ANNOUNCES_SETTING,
        "triggers": triggers,
    }


def main() -> int:
    _write("crypto-vectors.json", _build_crypto_vectors())
    _write("addressing-vectors.json", _build_addressing_vectors())
    _write("bridge-format-vectors.json", _build_bridge_format_vectors())
    _write("wire-legacy.json", _build_wire_legacy())
    _write("mcp-tools.json", _build_mcp_tools())
    _write("openapi-gateway.json", _summarize_openapi(_build_gateway_app()))
    _write("openapi-agent.json", _summarize_openapi(_build_agent_bridge_app()))
    _write("db-triggers.json", _build_db_triggers())
    print("Generated all 8 contract artifacts in properties/contracts/.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
