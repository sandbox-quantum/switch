#!/usr/bin/env python3
"""Static spec gate for Switch Base v2 (Two-Phase Software Factory).

Implements the Phase 1 (`--spec-phase`) and Phase 2 (`--check-freeze <sha>`)
checks defined in `internal/property-testing/spec-maintenance.md`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

V2_ROOT = Path(__file__).resolve().parents[2]
CATALOG_DIR = V2_ROOT / "properties" / "catalog"
CONTRACTS_MANIFEST = V2_ROOT / "properties" / "contracts" / "manifest.json"
SPECS_DIR = V2_ROOT / "properties" / "specs"
VERUS_DIR = V2_ROOT / "crates" / "switch-logic" / "verus"

REQUIRED_FIELDS = {"id", "title", "statement", "kind", "levels", "status"}
VALID_KINDS = {"safety", "liveness", "reachability"}
VALID_STATUSES = {"proposed", "checked", "retired"}
VALID_LEVELS = {"model", "verus", "code", "sim", "store", "system"}

HIGH_RISK_PREFIXES = (
    "v2/properties/gate/",
    "v2/properties/specs/replay/",
    "v2/crates/switch-store-conformance/",
    "v2/crates/switch-store-sqlite/migrations/",
    "v2/crates/switch-store-postgres/migrations/",
)


def _load_yaml_properties(text: str, source: str) -> list[dict[str, Any]]:
    """Parse catalog YAML via PyYAML if installed, else minimal subset parser."""
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(text) or {}
        props = data.get("properties", [])
        if not isinstance(props, list):
            raise ValueError(f"{source}: top-level 'properties' must be a list")
        return props
    except ModuleNotFoundError:
        return _parse_simple_catalog_yaml(text, source)


def _parse_simple_catalog_yaml(text: str, source: str) -> list[dict[str, Any]]:
    """Zero-dependency fallback parser for standard catalog YAML files."""
    props: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    multiline_key: str | None = None
    multiline_buf: list[str] = []

    def flush_multiline() -> None:
        nonlocal multiline_key, multiline_buf
        if current is not None and multiline_key is not None:
            current[multiline_key] = " ".join(line.strip() for line in multiline_buf).strip()
        multiline_key = None
        multiline_buf = []

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith("properties:"):
            continue
        if re.match(r"^\s*-\s+id:\s*", raw):
            flush_multiline()
            if current is not None:
                props.append(current)
            current = {"id": raw.split("id:", 1)[1].strip()}
            continue
        if current is None:
            raise ValueError(f"{source}: unexpected line before first property: {raw}")
        if multiline_key is not None and raw.startswith("      "):
            multiline_buf.append(raw)
            continue
        flush_multiline()
        match = re.match(r"^\s{4}([a-zA-Z0-9_]+):\s*(.*)$", raw)
        if not match:
            raise ValueError(f"{source}: unsupported YAML syntax: {raw}")
        key, val = match.group(1), match.group(2).strip()
        if val in (">", "|"):
            multiline_key = key
            multiline_buf = []
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            current[key] = [item.strip() for item in inner.split(",") if item.strip()]
        else:
            current[key] = val

    flush_multiline()
    if current is not None:
        props.append(current)
    return props


def validate_spec_phase() -> list[str]:
    errors: list[str] = []
    seen_ids: dict[str, Path] = {}

    if not CATALOG_DIR.is_dir():
        return [f"Missing catalog directory: {CATALOG_DIR}"]

    catalog_files = sorted(CATALOG_DIR.glob("*.yaml"))
    if not catalog_files:
        errors.append("No catalog *.yaml files found under v2/properties/catalog/")

    for path in catalog_files:
        try:
            props = _load_yaml_properties(path.read_text(encoding="utf-8"), str(path))
        except Exception as exc:
            errors.append(str(exc))
            continue

        for prop in props:
            missing = REQUIRED_FIELDS - set(prop.keys())
            if missing:
                errors.append(f"{path.name}: property {prop.get('id', '<unknown>')} missing fields: {sorted(missing)}")
                continue
            prop_id = str(prop["id"])
            if prop_id in seen_ids:
                errors.append(f"Duplicate property ID '{prop_id}' in {path.name} and {seen_ids[prop_id].name}")
            seen_ids[prop_id] = path

            if prop["kind"] not in VALID_KINDS:
                errors.append(f"{path.name}:{prop_id}: invalid kind '{prop['kind']}'")
            if prop["status"] not in VALID_STATUSES:
                errors.append(f"{path.name}:{prop_id}: invalid status '{prop['status']}'")
            levels = prop["levels"]
            if not isinstance(levels, list) or not levels or any(lvl not in VALID_LEVELS for lvl in levels):
                errors.append(f"{path.name}:{prop_id}: invalid levels {levels!r}")

            if "spec" in prop:
                spec_path = V2_ROOT / str(prop["spec"])
                if not spec_path.is_file():
                    errors.append(f"{path.name}:{prop_id}: missing Quint spec '{prop['spec']}'")
            if "verus" in prop:
                verus_path = V2_ROOT / str(prop["verus"])
                if not verus_path.is_file():
                    errors.append(f"{path.name}:{prop_id}: missing Verus file '{prop['verus']}'")

    if not CONTRACTS_MANIFEST.is_file():
        errors.append(f"Missing contracts manifest: {CONTRACTS_MANIFEST}")
    else:
        try:
            manifest = json.loads(CONTRACTS_MANIFEST.read_text(encoding="utf-8"))
            if not isinstance(manifest.get("contracts"), list):
                errors.append("contracts/manifest.json: 'contracts' must be a list")
            for entry in manifest.get("contracts", []):
                target = V2_ROOT / "properties" / "contracts" / str(entry.get("path", ""))
                if not target.is_file():
                    errors.append(f"contracts/manifest.json: missing contract artifact '{target}'")
        except Exception as exc:
            errors.append(f"Invalid contracts/manifest.json: {exc}")

    return errors


def _git_show(sha: str, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{sha}:{rel_path}"],
        cwd=V2_ROOT.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def _git_changed_files(base_sha: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", base_sha],
        cwd=V2_ROOT.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _normalize_catalog_for_freeze(props: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for prop in props:
        copy = dict(prop)
        # Phase 2 is allowed to flip status proposed -> checked and clear gaps.
        if copy.get("status") == "checked":
            copy["status"] = "proposed_or_checked"
        elif copy.get("status") == "proposed":
            copy["status"] = "proposed_or_checked"
        copy.pop("gaps", None)
        normalized[str(copy["id"])] = copy
    return normalized


def check_freeze(base_sha: str) -> tuple[list[str], list[str]]:
    """Verify Phase 2 did not alter frozen Phase 1 spec artifacts."""
    errors: list[str] = []
    escalations: list[str] = []

    changed = _git_changed_files(base_sha)
    for rel in changed:
        if any(rel.startswith(prefix) for prefix in HIGH_RISK_PREFIXES):
            escalations.append(f"High-risk path touched (requires human review): {rel}")

        if rel.startswith("v2/properties/specs/") and rel.endswith(".qnt"):
            errors.append(f"Freeze broken: Quint spec modified in Phase 2: {rel}")
        elif rel.startswith("v2/crates/switch-logic/verus/") and rel.endswith(".rs"):
            errors.append(f"Freeze broken: Verus spec modified in Phase 2: {rel}")
        elif rel.startswith("v2/properties/contracts/"):
            errors.append(f"Freeze broken: hand-authored contract modified in Phase 2: {rel}")
        elif rel.startswith("v2/properties/catalog/") and rel.endswith(".yaml"):
            old_text = _git_show(base_sha, rel)
            new_path = V2_ROOT.parent / rel
            if old_text is None or not new_path.is_file():
                errors.append(f"Freeze broken: catalog file added or deleted in Phase 2: {rel}")
                continue
            old_norm = _normalize_catalog_for_freeze(_load_yaml_properties(old_text, f"{base_sha}:{rel}"))
            new_norm = _normalize_catalog_for_freeze(
                _load_yaml_properties(new_path.read_text(encoding="utf-8"), rel)
            )
            if old_norm != new_norm:
                errors.append(
                    f"Freeze broken: catalog {rel} changed beyond allowed proposed->checked / gaps cleanup"
                )

    return errors, escalations


def main() -> int:
    parser = argparse.ArgumentParser(description="Switch Base v2 static spec gate")
    parser.add_argument("--spec-phase", action="store_true", help="Run Phase 1 spec validation")
    parser.add_argument("--check-freeze", metavar="SHA", help="Run Phase 2 freeze check against approved spec SHA")
    args = parser.parse_args()

    if not args.spec_phase and not args.check_freeze:
        parser.error("Specify --spec-phase or --check-freeze <SHA>")

    errors = validate_spec_phase()
    escalations: list[str] = []

    if args.check_freeze:
        freeze_errors, escalations = check_freeze(args.check_freeze)
        errors.extend(freeze_errors)

    for note in escalations:
        print(f"ESCALATE: {note}")

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print("OK: v2 spec gate passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
