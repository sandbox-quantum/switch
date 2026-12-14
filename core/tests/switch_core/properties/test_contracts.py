"""Python conformance runner for `properties/contracts/*`.

Every contract in `properties/contracts/manifest.yaml` is loaded from disk and
verified against the live Python implementation. Any unintentional drift in
wire shapes, crypto derivation, addressing, bridge formatting, MCP tools,
HTTP OpenAPI routes, or `CREATE TRIGGER` DDL definitions fails here.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from switch_core.addressing import AddressingPolicy
from switch_core.bridges.collaboration.chunking import split_markdown
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
    SlackUser,
)
from switch_core.clients.mentions import mention_regex, mentionable_text
from switch_core.keys import Keyring, Purpose, UndecryptableError
from switch_core.transport.content import (
    EDITED_AT_KEY,
    edited_content,
    media_content,
    message_content,
    thread_relation,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
CONTRACTS_DIR = REPO_ROOT / "properties" / "contracts"


def _load_json(name: str) -> dict[str, Any]:
    return json.loads((CONTRACTS_DIR / name).read_text(encoding="utf-8"))


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    return mod


def test_crypto_contract_vectors() -> None:
    data = _load_json("crypto-vectors.json")
    keyring = Keyring.parse(data["secret_keys"], legacy_secret=data["legacy_secret"])

    for vec in data["hkdf_vectors"]:
        purpose = Purpose(vec["purpose"])
        derived = keyring.derive(purpose, vec["key_id"])
        assert derived.hex() == vec["derived_hex"], vec

    for vec in data["encryption_vectors"]:
        assert keyring.decrypt(vec["ciphertext"]) == vec["expected_plaintext"], vec[
            "name"
        ]

    # Round-trip encrypt with current key produces the documented prefix and decrypts.
    ct = keyring.encrypt("roundtrip-check")
    assert ct.startswith(f"{data['encrypted_prefix']}{keyring.current.id}$")
    assert keyring.decrypt(ct) == "roundtrip-check"

    for vec in data["undecryptable_vectors"]:
        narrow = Keyring.parse(vec["secret_keys"], legacy_secret=vec["legacy_secret"])
        with pytest.raises(UndecryptableError):
            narrow.decrypt(vec["ciphertext"])


def test_addressing_contract_vectors() -> None:
    data = _load_json("addressing-vectors.json")

    for vec in data["mention_vectors"]:
        cleaned = mentionable_text(vec["body"])
        matched = sorted(
            name for name in vec["known_names"] if mention_regex(name).search(cleaned)
        )
        assert matched == vec["expected_mentions"], vec["name"]

    for vec in data["policy_vectors"]:
        policy = AddressingPolicy.model_validate(vec["policy"])
        inp = vec["input"]
        allowed = policy.allows(
            room_id=inp["room_id"],
            group_id=inp["group_id"],
            sender_kind=inp["sender_kind"],
            sender_id=inp["sender_id"],
            sender_user_ids=inp["sender_user_ids"],
            sender_owner_user_id=inp["sender_owner_user_id"],
            owner_user_id=inp["owner_user_id"],
        )
        assert allowed is vec["expected_allowed"], vec["name"]


def test_bridge_format_contract_vectors() -> None:
    data = _load_json("bridge-format-vectors.json")

    for vec in data["split_vectors"]:
        assert split_markdown(vec["text"], vec["limit"]) == vec["expected_parts"], vec[
            "name"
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
    for vec in data["slack_vectors"]:
        outbound = adapter.translate_outbound(vec["input"])
        assert outbound == vec["expected_outbound"], vec["name"]
        assert adapter.translate_inbound(outbound) == vec["expected_roundtrip"], vec[
            "name"
        ]


def test_wire_legacy_contract_vectors() -> None:
    data = _load_json("wire-legacy.json")
    assert data["edited_at_key"] == EDITED_AT_KEY
    assert data["thread_relation"] == thread_relation("ev-root-1")

    samples = data["samples"]
    plain = message_content("Hello room", sender_name="alpha")
    assert plain == samples["plain_text"]

    md_threaded = message_content(
        "Hello **world**",
        sender_name="alpha",
        format="markdown",
        thread_root_id="ev-root-1",
        extra_content={"com.switch.origin": "agent"},
    )
    assert md_threaded == samples["markdown_threaded"]

    file_no_caption = media_content(
        "mxc://switch.local/abc",
        "report.csv",
        "text/csv",
        1024,
        sender_name="alpha",
        msgtype="m.file",
    )
    assert file_no_caption == samples["file_no_caption"]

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
    assert image_with_caption == samples["image_with_caption_and_group"]
    assert (
        edited_content(plain, "Hello edited room", edited_at_ms=1700000001000)
        == samples["edited_plain"]
    )
    assert (
        edited_content(image_with_caption, "Updated chart", edited_at_ms=1700000002000)
        == samples["edited_media"]
    )


def test_mcp_tools_openapi_and_db_triggers_contracts() -> None:
    gen = _load_module("_contracts_generate", CONTRACTS_DIR / "generate.py")

    assert gen._build_mcp_tools() == _load_json("mcp-tools.json")
    assert gen._summarize_openapi(gen._build_gateway_app()) == _load_json(
        "openapi-gateway.json"
    )
    assert gen._summarize_openapi(gen._build_agent_bridge_app()) == _load_json(
        "openapi-agent.json"
    )
    assert gen._build_db_triggers() == _load_json("db-triggers.json")


def test_gate_contract_manifest_validation(tmp_path: Path) -> None:
    gate = _load_module(
        "properties_gate", REPO_ROOT / "properties" / "gate" / "gate.py"
    )

    # Live repo manifest passes with zero problems.
    assert gate._contracts_problems(REPO_ROOT) == []

    # Planted broken manifest: missing artifact + missing runner for enabled impl.
    contracts_dir = tmp_path / "properties" / "contracts"
    contracts_dir.mkdir(parents=True)
    (contracts_dir / "manifest.yaml").write_text(
        "enabled_implementations: [python, rust]\n"
        "contracts:\n"
        "  - id: broken\n"
        "    path: properties/contracts/does-not-exist.json\n"
        "    description: missing\n"
        "    runners:\n"
        "      python: core/tests/missing.py\n",
        encoding="utf-8",
    )
    problems = gate._contracts_problems(tmp_path)
    assert any("missing file" in p for p in problems), problems
    assert any("runner for 'python' does not exist" in p for p in problems), problems
    assert any("no runner for enabled implementation 'rust'" in p for p in problems), (
        problems
    )
