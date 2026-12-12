#!/usr/bin/env python3
"""Layer 3 scheduled read-only drift probe for Switch service connectors.

Strictly non-mutating: performs only HTTP GET discovery metadata checks
(RFC 9728 / RFC 8414) for enabled and experimental OAuth MCP connectors,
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

from switch_core.connections.loader import CATALOG_ROOT, load_catalog  # noqa: E402
from switch_core.outbound import OutboundPolicy, guarded_async_client  # noqa: E402


async def probe_oauth_discovery(
    client: httpx.AsyncClient,
    policy: OutboundPolicy,
    slug: str,
    mcp_url: str,
) -> dict[str, Any]:
    parsed = urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    result: dict[str, Any] = {
        "service": slug,
        "mcp_url": mcp_url,
        "status": "ok",
        "warnings": [],
        "errors": [],
    }
    # RFC 9728 §3.1: try path-suffixed PRM first (e.g. ClickUp's
    # `/.well-known/oauth-protected-resource/mcp`), then fall back to origin root.
    prm_candidates = [
        *(
            [f"{origin}/.well-known/oauth-protected-resource{path}"]
            if path
            else []
        ),
        f"{origin}/.well-known/oauth-protected-resource",
    ]
    try:
        prm = None
        prm_url = prm_candidates[-1]
        for candidate in prm_candidates:
            await policy.check_url(candidate, schemes=("https",))
            response = await client.get(candidate, follow_redirects=False)
            prm = response
            prm_url = candidate
            if response.status_code not in (404, 405):
                break
        assert prm is not None
        result["prm_url"] = prm_url
        result["prm_status"] = prm.status_code
        as_origin = origin
        if prm.status_code == 200:
            data = prm.json()
            servers = data.get("authorization_servers") or []
            if servers and isinstance(servers[0], str):
                candidate = servers[0].rstrip("/")
                if not candidate.startswith("https://"):
                    raise ValueError(
                        f"Refused non-HTTPS authorization server origin: {candidate!r}"
                    )
                as_origin = candidate
                result["authorization_server"] = as_origin
        else:
            result["warnings"].append(f"PRM returned HTTP {prm.status_code}")

        asm_url = f"{as_origin}/.well-known/oauth-authorization-server"
        await policy.check_url(asm_url, schemes=("https",))
        asm = await client.get(asm_url, follow_redirects=False)
        result["asm_status"] = asm.status_code
        if asm.status_code == 200:
            meta = asm.json()
            methods = meta.get("code_challenge_methods_supported") or []
            if "S256" not in methods:
                result["errors"].append(f"PKCE S256 missing from {methods!r}")
                result["status"] = "drift"
            result["has_registration_endpoint"] = bool(
                meta.get("registration_endpoint")
            )
            result["has_revocation_endpoint"] = bool(meta.get("revocation_endpoint"))
            result["cimd_supported"] = bool(
                meta.get("client_id_metadata_document_supported")
            )
        else:
            result["warnings"].append(f"AS metadata returned HTTP {asm.status_code}")
    except Exception as exc:
        result["status"] = "error"
        result["errors"].append(f"{type(exc).__name__}: {exc}")
    return result


async def run_probe(slugs: list[str] | None, dry_run: bool) -> int:
    catalog = load_catalog(CATALOG_ROOT)
    targets = []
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
        targets.append((slug, url))

    if dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "targets": [{"service": s, "mcp_url": u} for s, u in targets],
                },
                indent=2,
            )
        )
        return 0

    policy = OutboundPolicy.parse("")
    results = []
    async with guarded_async_client(policy, timeout=15.0) as client:
        for slug, url in targets:
            results.append(await probe_oauth_discovery(client, policy, slug, url))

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
