"""Unit tests for scripts/connector_drift_probe.py."""

from __future__ import annotations

import importlib.util
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from switch_core.outbound import OutboundPolicy


def _load_probe_module():
    repo_root = Path(__file__).resolve().parents[4]
    probe_path = repo_root / "scripts" / "connector_drift_probe.py"
    spec = importlib.util.spec_from_file_location("connector_drift_probe", probe_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ChunkedStream(httpx.AsyncByteStream):
    def __init__(self, chunk: bytes, count: int) -> None:
        self._chunk = chunk
        self._count = count
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._count):
            self.chunks_yielded += 1
            yield self._chunk


@pytest.mark.asyncio
async def test_drift_probe_skips_static_endpoint_oauth_connectors(capsys) -> None:
    module = _load_probe_module()
    exit_code = await module.run_probe(None, dry_run=True)
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    probed = {target["service"] for target in payload["targets"]}
    # Static-endpoint OAuth MCP connectors have no RFC 9728/8414 discovery metadata.
    for static_slug in ("bigquery", "gitlab", "salesforce"):
        assert static_slug not in probed
    # Discovery-based connectors remain included.
    for dynamic_slug in (
        "calendly",
        "canva",
        "grafana",
        "launchdarkly",
        "miro",
        "vercel",
    ):
        assert dynamic_slug in probed


@pytest.mark.asyncio
async def test_drift_probe_fails_nonzero_on_unknown_or_unmatched_service(
    capsys,
) -> None:
    module = _load_probe_module()
    assert await module.run_probe(["definitely-not-a-connector"], dry_run=True) == 1
    assert "Unknown connector slug" in capsys.readouterr().err

    assert await module.run_probe(["bigquery"], dry_run=True) == 1
    assert (
        "No discoverable OAuth MCP connector targets matched" in capsys.readouterr().err
    )


@pytest.mark.asyncio
async def test_drift_probe_rejects_oversized_content_length_and_stream() -> None:
    module = _load_probe_module()
    policy = OutboundPolicy.parse("0.0.0.0/0,::/0")
    huge_stream = _ChunkedStream(b"x" * 16_384, count=20)

    def handle_content_length(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": str(module.MAX_METADATA_BYTES + 1)},
            stream=_ChunkedStream(b"{}", count=1),
        )

    def handle_chunked_stream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=huge_stream)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle_content_length)
    ) as client:
        res = await module.probe_oauth_discovery(
            client, policy, "calendly", "https://198.51.100.10/"
        )
    assert res["status"] == "error"
    assert "exceeded" in res["errors"][0]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle_chunked_stream)
    ) as client:
        res = await module.probe_oauth_discovery(
            client, policy, "calendly", "https://198.51.100.10/"
        )
    assert res["status"] == "error"
    assert "exceeded" in res["errors"][0]
    # Stopped reading as soon as the 64 KiB cap was crossed (5 * 16 KiB = 80 KiB < 20 chunks).
    assert huge_stream.chunks_yielded <= 5
