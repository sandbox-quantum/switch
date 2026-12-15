#!/usr/bin/env python3
"""Layer 3 scheduled read-only drift probe for Switch service connectors.

Strictly non-mutating: performs only HTTP GET discovery metadata checks
(RFC 9728 / RFC 8414) for enabled and beta OAuth MCP connectors,
verifying PKCE S256 support and endpoint reachability without calling any
mutating vendor APIs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from switch_core.connections.loader import (  # noqa: E402
    CATALOG_ROOT,
    ConnectionDefinition,
    load_catalog,
)
from switch_core.outbound import OutboundPolicy, guarded_async_client  # noqa: E402

MAX_METADATA_BYTES = 64 * 1024


def _bounded_json(resp: httpx.Response, what: str) -> dict[str, Any]:
    if len(resp.content) > MAX_METADATA_BYTES:
        raise ValueError(f"{what} exceeded {MAX_METADATA_BYTES} bytes")
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(f"{what} is not a JSON object")
    return data


def _prm_candidates(mcp_url: str) -> list[str]:
    parsed = urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        return [
            f"{origin}/.well-known/oauth-protected-resource{path}",
            f"{origin}/.well-known/oauth-protected-resource",
        ]
    return [f"{origin}/.well-known/oauth-protected-resource"]


def _asm_candidates(issuer_url: str) -> list[str]:
    parsed = urlparse(issuer_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        return [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{origin}/.well-known/oauth-authorization-server",
        f"{origin}/.well-known/openid-configuration",
    ]


async def _fetch_first_metadata(
    client: httpx.AsyncClient,
    policy: OutboundPolicy,
    candidates: list[str],
) -> tuple[str, httpx.Response]:
    last_url = candidates[0]
    last_resp: httpx.Response | None = None
    for url in candidates:
        await policy.check_url(url, schemes=("https",))
        resp = await client.get(url, follow_redirects=False)
        last_url, last_resp = url, resp
        if resp.status_code == 200 or resp.status_code not in (404, 405):
            return url, resp
    assert last_resp is not None
    return last_url, last_resp


async def probe_oauth_discovery(
    client: httpx.AsyncClient,
    policy: OutboundPolicy,
    target: ConnectionDefinition | str,
    mcp_url: str,
) -> dict[str, Any]:
    if isinstance(target, str):
        slug = target
        catalog_entry = load_catalog(CATALOG_ROOT).get(slug)
        defn = catalog_entry.definition if catalog_entry is not None else None
    else:
        defn = target
        slug = defn.slug
    parsed = urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    result: dict[str, Any] = {
        "service": slug,
        "mcp_url": mcp_url,
        "status": "ok",
        "warnings": [],
        "errors": [],
    }
    try:
        prm_url, prm = await _fetch_first_metadata(
            client, policy, _prm_candidates(mcp_url)
        )
        result["prm_url"] = prm_url
        result["prm_status"] = prm.status_code
        as_issuer = origin
        if prm.status_code == 200:
            data = _bounded_json(prm, "protected resource metadata")
            servers = data.get("authorization_servers") or []
            if servers and isinstance(servers[0], str):
                candidate = servers[0].rstrip("/")
                as_parsed = urlparse(candidate)
                if (
                    as_parsed.scheme != "https"
                    or not as_parsed.hostname
                    or as_parsed.username is not None
                    or as_parsed.password is not None
                ):
                    raise ValueError(
                        f"Refused non-HTTPS authorization server origin: {candidate!r}"
                    )
                as_issuer = candidate
                result["authorization_server"] = as_issuer
        else:
            result["warnings"].append(f"PRM returned HTTP {prm.status_code}")

        asm_url, asm = await _fetch_first_metadata(
            client, policy, _asm_candidates(as_issuer)
        )
        result["asm_url"] = asm_url
        result["asm_status"] = asm.status_code
        if asm.status_code == 200:
            meta = _bounded_json(asm, "authorization server metadata")
            methods = meta.get("code_challenge_methods_supported") or []
            if "S256" not in methods:
                result["errors"].append(f"PKCE S256 missing from {methods!r}")
                result["status"] = "drift"
            has_reg = bool(meta.get("registration_endpoint"))
            has_rev = bool(meta.get("revocation_endpoint"))
            cimd = bool(meta.get("client_id_metadata_document_supported"))
            result["has_registration_endpoint"] = has_reg
            result["has_revocation_endpoint"] = has_rev
            result["cimd_supported"] = cimd
            oauth = defn.auth.oauth if defn is not None else None
            if oauth is not None:
                if oauth.registration == "dynamic" and not has_reg:
                    result["errors"].append(
                        "Declared registration=dynamic but registration_endpoint missing"
                    )
                    result["status"] = "drift"
                if oauth.registration == "cimd" and not cimd:
                    result["errors"].append(
                        "Declared registration=cimd but client_id_metadata_document_supported is false"
                    )
                    result["status"] = "drift"
                if oauth.revocation_discovered and not has_rev:
                    result["errors"].append(
                        "Declared revocation_discovered=true but revocation_endpoint missing"
                    )
                    result["status"] = "drift"
        else:
            result["errors"].append(f"AS metadata returned HTTP {asm.status_code}")
            result["status"] = "drift"
    except Exception as exc:
        result["status"] = "error"
        result["errors"].append(f"{type(exc).__name__}: {exc}")
    return result


async def run_probe(slugs: list[str] | None, dry_run: bool) -> int:
    catalog = load_catalog(CATALOG_ROOT)
    targets: list[tuple[ConnectionDefinition, str]] = []
    for slug, entry in sorted(catalog.items()):
        if slugs and slug not in slugs:
            continue
        defn = entry.definition
        if not defn.enabled or defn.adapter != "oauth" or defn.mcp is None:
            continue
        if not defn.mcp.servers:
            continue
        url = defn.mcp.servers[0].url
        if "{" in url:
            continue
        targets.append((defn, url))

    if dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "targets": [{"service": d.slug, "mcp_url": u} for d, u in targets],
                },
                indent=2,
            )
        )
        return 0

    policy = OutboundPolicy.parse("")
    results = []
    async with guarded_async_client(policy, timeout=15.0) as client:
        for defn, url in targets:
            results.append(await probe_oauth_discovery(client, policy, defn, url))

    print(json.dumps({"results": results}, indent=2))
    failed = [r for r in results if r["status"] != "ok"]
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--service", action="append", help="Limit probe to connector slug(s)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List target discovery URLs without making network requests",
    )
    args = parser.parse_args()
    return asyncio.run(run_probe(args.service, args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
