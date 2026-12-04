"""The loader on an api_key entry that mints (`auth.api_key.mint`): the person
pastes a client credential, Core keeps it and hands agents only a token it
mints with it, which lasts an hour or less."""

from __future__ import annotations

import pytest

from switch_core.connections.loader import CatalogError, load_catalog
from tests.switch_core.connections.test_loader import (
    CLI_ENTRY,
    _write_example,
    catalog_copy,  # noqa: F401 - a fixture
)

MINT_ENTRY = """slug: example
name: Example
category: Marketing
description: Read Example leads.
enabled: true
adapter: api_key
auth:
  type: api_key
  refresh: none
  api_key:
    fields:
      - name: tenant
        label: Tenant ID
        secret: false
        pattern: "[0-9]{3}-[A-Z]{3}-[0-9]{3}"
      - { name: client_id, label: Client ID, secret: true }
      - { name: client_secret, label: Client secret, secret: true }
    mint:
      url: "https://{tenant}.example.test/identity/oauth/token"
      form:
        grant_type: client_credentials
        client_id: "{client_id}"
        client_secret: "{client_secret}"
      account_id: scope
      label: scope
      refusals:
        403: Example has not turned on MCP for this tenant.
token: { kind: minted, max_lifetime: 3600 }
mcp:
  servers:
    - name: example
      url: "https://mcp.example.test/mcp"
      headers:
        Authorization: "Bearer {access_token}"
        X-Example-Tenant: "{tenant}"
tools: { mode: pass_through }
"""


def test_loads_an_entry_that_mints(catalog_copy):  # noqa: F811
    _write_example(catalog_copy, MINT_ENTRY)
    definition = load_catalog(catalog_copy)["example"].definition
    sign_in = definition.auth.api_key
    assert sign_in is not None and sign_in.identity is None
    assert sign_in.mint is not None
    assert sign_in.mint.form["client_secret"] == "{client_secret}"
    assert sign_in.mint.refusals == {
        403: "Example has not turned on MCP for this tenant."
    }
    assert definition.token is not None
    assert definition.token.kind == "minted"
    assert definition.token.issued_to_agents


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        # A secret field never reaches the MCP server: only what is minted.
        (
            'X-Example-Tenant: "{tenant}"',
            'X-Example-Tenant: "{client_secret}"',
            "unknown field 'client_secret'",
        ),
        (
            'Authorization: "Bearer {access_token}"',
            'Authorization: "Bearer {client_id}"',
            "unknown field 'client_id'",
        ),
        (
            '        Authorization: "Bearer {access_token}"\n',
            "",
            r"names the header the minted token goes in, as \{access_token\}",
        ),
        # What it hands out is minted, for an hour at most.
        (
            "token: { kind: minted, max_lifetime: 3600 }",
            "token: { kind: pass_through, max_lifetime: 3600 }",
            "hands out only what it mints",
        ),
        (
            "token: { kind: minted, max_lifetime: 3600 }",
            "token: { kind: minted, max_lifetime: 7200 }",
            "a minted token lives at most 3600 seconds",
        ),
        # The tenant picks the vendor's host only as a whole label.
        (
            "https://{tenant}.example.test/identity",
            "https://auth.example.test{tenant}/identity",
            "only as a whole host label",
        ),
        # A secret never goes in a URL, where logs keep it.
        (
            "/identity/oauth/token",
            "/identity/{client_secret}/token",
            "may name only",
        ),
        (
            "      - { name: client_id, label: Client ID, secret: true }\n",
            "      - { name: access_token, label: Token, secret: true }\n",
            "a field may not be named access_token",
        ),
        (
            "    mint:\n",
            "    identity:\n"
            "      method: GET\n"
            '      url: "https://api.example.test/me"\n'
            '      headers: { X-Key: "{client_id}" }\n'
            "    mint:\n",
            "identity call, or by minting a token: one of the two",
        ),
        (
            "      refusals:\n        403: Example has not turned on MCP for this tenant.\n",
            "      refusals:\n        404: Not found.\n",
            "refusals",
        ),
    ],
)
def test_refuses_an_entry_that_mints_badly(
    catalog_copy,  # noqa: F811
    old: str,
    new: str,
    message: str,
):
    assert old in MINT_ENTRY
    _write_example(catalog_copy, MINT_ENTRY.replace(old, new))
    with pytest.raises(CatalogError, match=message):
        load_catalog(catalog_copy)


def test_refuses_a_command_line_tool_on_an_entry_that_mints(catalog_copy):  # noqa: F811
    cli = CLI_ENTRY.split("cli:\n", 1)[1].split("access:\n", 1)[0]
    cli = cli.replace(
        "  token_env: EXCLI_TOKEN\n", '  env: { EXCLI_TOKEN: "{access_token}" }\n'
    )
    text = MINT_ENTRY.replace(
        MINT_ENTRY[MINT_ENTRY.index("mcp:\n") : MINT_ENTRY.index("tools:")],
        "cli:\n" + cli,
    )
    _write_example(catalog_copy, text)
    with pytest.raises(CatalogError, match="not a command-line tool"):
        load_catalog(catalog_copy)


def test_an_entry_that_does_not_mint_still_hands_out_nothing(catalog_copy):  # noqa: F811
    text = (
        MINT_ENTRY.replace(
            "    mint:\n"
            '      url: "https://{tenant}.example.test/identity/oauth/token"\n'
            "      form:\n"
            "        grant_type: client_credentials\n"
            '        client_id: "{client_id}"\n'
            '        client_secret: "{client_secret}"\n'
            "      account_id: scope\n"
            "      label: scope\n"
            "      refusals:\n"
            "        403: Example has not turned on MCP for this tenant.\n",
            "    identity:\n"
            "      method: GET\n"
            '      url: "https://{tenant}.example.test/me"\n'
            '      headers: { X-Key: "{client_id}" }\n',
        )
        .replace("Bearer {access_token}", "Bearer {client_secret}")
    )
    _write_example(catalog_copy, text)
    with pytest.raises(CatalogError, match="never handed to an agent"):
        load_catalog(catalog_copy)

