"""Zips and manifests for the tests of plug-ins Switch hosts."""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

ITEM_TYPES = [
    {
        "name": "page",
        "instructions": "Publish with {url}/publish.py; open at {url}/view/<pass>.",
        "accesses": ["read", "write"],
    }
]
INDEX = b"<!doctype html><title>Studio</title><script src=assets/app-1a2b.js></script>"
SCRIPT = b"fetch('/gateway/auth/config')"


def zip_of(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    return out.getvalue()


def hosted_manifest(**overrides: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "slug": "studio",
        "name": "Studio",
        "screens": {"hosted": True},
        "items": {"store": "switch", "types": ITEM_TYPES},
        "settings": {"colour": "green"},
    }
    manifest.update(overrides)
    return manifest


def package(
    manifest: dict[str, Any] | None = None,
    ui: dict[str, bytes] | None = None,
    source: dict[str, bytes] | None = None,
) -> bytes:
    """A package: the manifest, the built app under `ui/`, and optionally its
    source under `source/`."""
    files = {"index.html": INDEX, "assets/app-1a2b.js": SCRIPT} if ui is None else ui
    return zip_of(
        {
            "plugin.json": json.dumps(manifest or hosted_manifest()).encode(),
            **{f"ui/{path}": data for path, data in files.items()},
            **{f"source/{path}": data for path, data in (source or {}).items()},
        }
    )
