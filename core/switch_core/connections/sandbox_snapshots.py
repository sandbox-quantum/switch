"""Snapshot tool loader for Sandbox Sample Data / Dry-Run MCP proxy mode.

When a connector is not yet authenticated in a sandbox workflow room, Core
supplies the connector's committed MCP `tools/list` snapshot to `VendorServer`
so the session host can classify, filter, and serve `[SANDBOX SAMPLE DATA]` and
`[SANDBOX DRY-RUN — NO EXTERNAL WRITE]` responses with zero upstream calls.
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from switch_core.connections.loader import CATALOG_ROOT

logger = logging.getLogger(__name__)

_TESTS_SNAPSHOTS_DIR = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "switch_core"
    / "connections"
    / "snapshots"
)


def _snapshot_path(slug: str) -> Path | None:
    override = os.environ.get("SWITCH_SANDBOX_SNAPSHOTS_DIR")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override) / f"{slug}.tools.json")
    candidates.append(CATALOG_ROOT / slug / "snapshot.tools.json")
    candidates.append(_TESTS_SNAPSHOTS_DIR / f"{slug}.tools.json")
    for path in candidates:
        if path.is_file():
            return path
    return None


@lru_cache(maxsize=64)
def load_snapshot_tools(slug: str) -> tuple[dict[str, Any], ...]:
    """Return normalized MCP tool descriptors from a connector's committed snapshot."""
    path = _snapshot_path(slug)
    if path is None:
        return ()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(
            "Failed to read sandbox snapshot for connector %s (%s): %s",
            slug,
            path,
            exc,
        )
        return ()

    tools_raw = raw.get("tools") if isinstance(raw, dict) else raw
    if not isinstance(tools_raw, list):
        return ()

    normalized: list[dict[str, Any]] = []
    for item in tools_raw:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        entry: dict[str, Any] = {
            "name": item["name"],
            "description": item.get("description")
            if isinstance(item.get("description"), str)
            else "",
            "inputSchema": item.get("inputSchema")
            if isinstance(item.get("inputSchema"), dict)
            else {"type": "object"},
        }
        annotations = item.get("annotations")
        clean_ann: dict[str, bool] = {}
        if isinstance(annotations, dict):
            if isinstance(annotations.get("readOnlyHint"), bool):
                clean_ann["readOnlyHint"] = annotations["readOnlyHint"]
            if isinstance(annotations.get("destructiveHint"), bool):
                clean_ann["destructiveHint"] = annotations["destructiveHint"]
        if "readOnlyHint" not in clean_ann and isinstance(
            item.get("readOnlyHint"), bool
        ):
            clean_ann["readOnlyHint"] = item["readOnlyHint"]
        if "destructiveHint" not in clean_ann and isinstance(
            item.get("destructiveHint"), bool
        ):
            clean_ann["destructiveHint"] = item["destructiveHint"]
        if clean_ann:
            entry["annotations"] = clean_ann
        normalized.append(entry)
    return tuple(normalized)
