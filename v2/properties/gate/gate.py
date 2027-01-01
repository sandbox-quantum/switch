#!/usr/bin/env python3
"""Static spec gate for Switch Base v2 (Two-Phase Software Factory).

Implements the Phase 1 (`--spec-phase`) and Phase 2 (`--check-freeze <sha>`)
checks enforcing frozen catalog, contract, Quint, and Verus specifications.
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

REQUIRED_FIELDS = {"id", "title", "statement", "kind", "levels", "status"}
VALID_KINDS = {"safety", "liveness", "reachability"}
VALID_STATUSES = {"proposed", "checked", "retired"}
VALID_LEVELS = {"model", "verus", "code", "sim", "store", "system"}
TEST_TAG_LEVELS = {"code", "sim", "store", "system"}
VALID_CONTRACT_KINDS = {"hand_authored", "generated"}

HIGH_RISK_PREFIXES = (
    "v2/properties/gate/",
    "v2/properties/specs/replay/",
    "v2/properties/specs/run.py",
    "v2/properties/divergences.yaml",
    "v2/crates/switch-store-conformance/",
    "v2/crates/switch-store-sqlite/migrations/",
    "v2/crates/switch-store-postgres/migrations/",
    "v2/justfile",
    ".github/workflows/v2-ci.yml",
)
HIGH_RISK_SUBSTRINGS = ("/auth/", "/authz/", "/keyring", "/vault")
HIGH_RISK_TCK_RE = re.compile(r"^v2/crates/[^/]+-tck/")

PROPERTY_TAG_RE = re.compile(
    r"^\s*//\s*property:\s*([A-Za-z0-9_.\-]+)\s*\[([a-z]+)\]\s*$"
)
TEST_ATTR_RE = re.compile(r"^\s*#\[(?:tokio::)?test(?:\s*\(.*\))?\]\s*$|^\s*#\[rstest\]\s*$")
IGNORE_ATTR_RE = re.compile(r"^\s*#\[ignore(?:\s*=|\s*\(|\s*\])")
CFG_ATTR_RE = re.compile(r"^\s*#\[cfg(?:_attr)?\s*\(")
ALLOWED_TEST_EXTRA_ATTR_RE = re.compile(
    r"^\s*#\[(?:allow\([^]]*\)|should_panic(?:\s*\([^]]*\))?)\]\s*$"
)
OTHER_ATTR_RE = re.compile(r"^\s*#\[")

VERUS_FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("#[verifier::external_body]", re.compile(r"#\[\s*verifier\s*::\s*external_body\s*\]")),
    ("#[verifier(external_body)]", re.compile(r"#\[\s*verifier\s*\(\s*external_body\s*\)\s*\]")),
    ("#[verifier::external]", re.compile(r"#\[\s*verifier\s*::\s*external\s*\]")),
    ("#[verifier(external)]", re.compile(r"#\[\s*verifier\s*\(\s*external\s*\)\s*\]")),
    (
        "#[verifier::external_fn_specification]",
        re.compile(r"#\[\s*verifier\s*::\s*external_fn_specification\s*\]"),
    ),
    (
        "#[verifier(external_fn_specification)]",
        re.compile(r"#\[\s*verifier\s*\(\s*external_fn_specification\s*\)\s*\]"),
    ),
    (
        "#[verifier::assume_specification]",
        re.compile(r"#\[\s*verifier\s*::\s*assume_specification\s*\]"),
    ),
    (
        "assume_specification[...]",
        re.compile(r"\bassume_specification\s*\["),
    ),
    ("admit()", re.compile(r"\badmit\s*\(")),
    ("assume()", re.compile(r"\bassume\s*\(")),
]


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


def _load_yaml_divergences(text: str, source: str) -> list[Any]:
    """Parse divergences YAML via PyYAML if installed, else minimal subset parser."""
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(text)
        if data is None:
            raise ValueError(f"{source}: missing top-level 'divergences' list")
        if not isinstance(data, dict) or not isinstance(data.get("divergences"), list):
            raise ValueError(f"{source}: top-level 'divergences' must be a list")
        return data["divergences"]
    except ModuleNotFoundError:
        stripped = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not stripped or not stripped[0].startswith("divergences:"):
            raise ValueError(f"{source}: top-level 'divergences' must be a list")
        rest = stripped[0].split(":", 1)[1].strip()
        if rest == "[]":
            return []
        if rest:
            raise ValueError(f"{source}: top-level 'divergences' must be a list")
        items = [line for line in stripped[1:] if line.startswith("-")]
        return items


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


def _strip_rust_comments(text: str) -> str:
    """Remove // line comments and /* */ block comments while preserving newlines."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text[i : i + 2] == "/*":
                    depth += 1
                    i += 2
                elif text[i : i + 2] == "*/":
                    depth -= 1
                    i += 2
                else:
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _find_matching_brace(text: str, open_idx: int) -> int:
    depth = 0
    for idx in range(open_idx, len(text)):
        if text[idx] == "{":
            depth += 1
        elif text[idx] == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _extract_verus_contracts(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Extract normalized `spec fn` blocks and `pub fn` contract headers.

    Returns `(spec_fns, pub_fn_headers)`.
    Strips `#[verifier::external_body]` before extracting headers so Phase 2 may
    remove `external_body` and provide the real implementation without breaking
    the frozen contract.
    """
    cleaned = _strip_rust_comments(text)
    cleaned = re.sub(
        r"#\[\s*verifier\s*(?:::\s*external_body|\(\s*external_body\s*\))\s*\]",
        "",
        cleaned,
    )

    spec_fns: dict[str, str] = {}
    spec_re = re.compile(
        r"\b(?:pub(?:\([^)]*\))?\s+)?(?:open\s+|closed\s+)?spec\s+fn\s+([A-Za-z_][A-Za-z0-9_]*)\b"
    )
    for match in spec_re.finditer(cleaned):
        name = match.group(1)
        brace = cleaned.find("{", match.end())
        if brace == -1:
            semi = cleaned.find(";", match.end())
            if semi != -1:
                spec_fns[name] = _normalize_ws(cleaned[match.start() : semi + 1])
            continue
        end = _find_matching_brace(cleaned, brace)
        if end != -1:
            spec_fns[name] = _normalize_ws(cleaned[match.start() : end + 1])

    pub_fn_headers: dict[str, str] = {}
    pub_fn_re = re.compile(
        r"\bpub(?:\([^)]*\))?\s+(?:const\s+|async\s+|unsafe\s+)*fn\s+([A-Za-z_][A-Za-z0-9_]*)\b"
    )
    for match in pub_fn_re.finditer(cleaned):
        prefix = cleaned[max(0, match.start() - 16) : match.start()]
        if re.search(r"\b(?:spec|proof)\s+$", prefix):
            continue
        name = match.group(1)
        brace = cleaned.find("{", match.end())
        semi = cleaned.find(";", match.end())
        if brace == -1 or (semi != -1 and semi < brace):
            continue
        header = cleaned[match.start() : brace]
        pub_fn_headers[name] = _normalize_ws(header)

    return spec_fns, pub_fn_headers


def _load_specs_manifest(v2_root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    manifest_path = v2_root / "properties" / "specs" / "manifest.json"
    if not manifest_path.is_file():
        return None, [f"Missing specs manifest: {manifest_path}"]
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, [f"Invalid specs/manifest.json: {exc}"]
    if not isinstance(data.get("checks"), list) or not isinstance(data.get("mutants"), list):
        return None, ["specs/manifest.json: 'checks' and 'mutants' must be lists"]
    return data, []


def _load_catalog(v2_root: Path) -> tuple[list[tuple[Path, dict[str, Any]]], list[str]]:
    catalog_dir = v2_root / "properties" / "catalog"
    errors: list[str] = []
    entries: list[tuple[Path, dict[str, Any]]] = []

    if not catalog_dir.is_dir():
        return [], [f"Missing catalog directory: {catalog_dir}"]

    catalog_files = sorted(catalog_dir.glob("*.yaml"))
    if not catalog_files:
        return [], ["No catalog *.yaml files found under v2/properties/catalog/"]

    for path in catalog_files:
        try:
            props = _load_yaml_properties(path.read_text(encoding="utf-8"), str(path))
        except Exception as exc:
            errors.append(str(exc))
            continue
        for prop in props:
            entries.append((path, prop))

    return entries, errors


def _validate_spec_ref(
    v2_root: Path,
    source: str,
    prop_id: str,
    spec_ref: str,
    checked_invariants: set[tuple[str, str]],
    mutant_invariants: set[tuple[str, str]],
) -> list[str]:
    errors: list[str] = []
    if "::" not in spec_ref:
        return [
            f"{source}:{prop_id}: 'spec' must use '<path>::<Invariant>' format (got '{spec_ref}')"
        ]
    rel_file, inv_name = spec_ref.split("::", 1)
    spec_path = v2_root / rel_file
    if not spec_path.is_file():
        return [f"{source}:{prop_id}: missing Quint spec '{rel_file}'"]
    spec_text = spec_path.read_text(encoding="utf-8")
    if not re.search(rf"\b(?:val|temporal|def)\s+{re.escape(inv_name)}\b", spec_text):
        errors.append(
            f"{source}:{prop_id}: invariant '{inv_name}' not defined in '{rel_file}'"
        )
    spec_basename = Path(rel_file).name
    if (spec_basename, inv_name) not in checked_invariants:
        errors.append(
            f"{source}:{prop_id}: invariant '{inv_name}' ({spec_basename}) not listed under checks in properties/specs/manifest.json"
        )
    if (spec_basename, inv_name) not in mutant_invariants:
        errors.append(
            f"{source}:{prop_id}: invariant '{inv_name}' ({spec_basename}) has no mutant in properties/specs/manifest.json"
        )
    return errors


def _validate_verus_ref(v2_root: Path, source: str, prop_id: str, verus_ref: str) -> list[str]:
    if "::" not in verus_ref:
        return [
            f"{source}:{prop_id}: 'verus' must use '<path>::<Symbol>' format (got '{verus_ref}')"
        ]
    rel_file, symbol = verus_ref.split("::", 1)
    verus_path = v2_root / rel_file
    if not verus_path.is_file():
        return [f"{source}:{prop_id}: missing Verus file '{rel_file}'"]
    verus_text = _strip_rust_comments(verus_path.read_text(encoding="utf-8"))
    if not re.search(rf"\b(?:spec\s+|proof\s+)?fn\s+{re.escape(symbol)}\b", verus_text):
        return [
            f"{source}:{prop_id}: Verus symbol '{symbol}' not found in '{rel_file}'"
        ]
    return []


def validate_spec_phase(v2_root: Path | None = None) -> list[str]:
    root = v2_root or V2_ROOT
    errors: list[str] = []
    seen_ids: dict[str, Path] = {}

    specs_manifest, manifest_errors = _load_specs_manifest(root)
    errors.extend(manifest_errors)

    checked_invariants: set[tuple[str, str]] = set()
    mutant_invariants: set[tuple[str, str]] = set()
    if specs_manifest is not None:
        for entry in specs_manifest["checks"]:
            spec_file = str(entry.get("spec_file", ""))
            for inv in entry.get("invariants", []):
                checked_invariants.add((spec_file, str(inv)))
            for temp in entry.get("temporal", []):
                checked_invariants.add((spec_file, str(temp)))
        for entry in specs_manifest["mutants"]:
            spec_file = str(entry.get("spec_file", ""))
            inv = str(entry.get("invariant", ""))
            if spec_file and inv:
                mutant_invariants.add((spec_file, inv))

    catalog_entries, catalog_errors = _load_catalog(root)
    errors.extend(catalog_errors)

    for path, prop in catalog_entries:
        missing = REQUIRED_FIELDS - set(prop.keys())
        if missing:
            errors.append(
                f"{path.name}: property {prop.get('id', '<unknown>')} missing fields: {sorted(missing)}"
            )
            continue
        prop_id = str(prop["id"])
        if prop_id in seen_ids:
            errors.append(
                f"Duplicate property ID '{prop_id}' in {path.name} and {seen_ids[prop_id].name}"
            )
        seen_ids[prop_id] = path

        if prop["kind"] not in VALID_KINDS:
            errors.append(f"{path.name}:{prop_id}: invalid kind '{prop['kind']}'")
        if prop["status"] not in VALID_STATUSES:
            errors.append(f"{path.name}:{prop_id}: invalid status '{prop['status']}'")
        levels = prop["levels"]
        if not isinstance(levels, list) or not levels or any(lvl not in VALID_LEVELS for lvl in levels):
            errors.append(f"{path.name}:{prop_id}: invalid levels {levels!r}")
            continue

        if prop["status"] == "retired":
            continue

        if "model" in levels and "spec" not in prop:
            errors.append(f"{path.name}:{prop_id}: declares level 'model' without 'spec' field")
        if "verus" in levels and "verus" not in prop:
            errors.append(f"{path.name}:{prop_id}: declares level 'verus' without 'verus' field")

        if "spec" in prop:
            errors.extend(
                _validate_spec_ref(
                    root,
                    path.name,
                    prop_id,
                    str(prop["spec"]),
                    checked_invariants,
                    mutant_invariants,
                )
            )
        if "verus" in prop:
            errors.extend(_validate_verus_ref(root, path.name, prop_id, str(prop["verus"])))

    divergences_path = root / "properties" / "divergences.yaml"
    if not divergences_path.is_file():
        errors.append(f"Missing divergences file: {divergences_path}")
    else:
        try:
            _load_yaml_divergences(divergences_path.read_text(encoding="utf-8"), str(divergences_path))
        except Exception as exc:
            errors.append(str(exc))

    contracts_manifest = root / "properties" / "contracts" / "manifest.json"
    if not contracts_manifest.is_file():
        errors.append(f"Missing contracts manifest: {contracts_manifest}")
    else:
        try:
            manifest = json.loads(contracts_manifest.read_text(encoding="utf-8"))
            if not isinstance(manifest.get("contracts"), list):
                errors.append("contracts/manifest.json: 'contracts' must be a list")
            else:
                for entry in manifest["contracts"]:
                    rel = str(entry.get("path", ""))
                    kind = entry.get("kind")
                    if kind not in VALID_CONTRACT_KINDS:
                        errors.append(
                            f"contracts/manifest.json: entry '{rel}' has invalid kind {kind!r} (expected one of {sorted(VALID_CONTRACT_KINDS)})"
                        )
                    target = root / "properties" / "contracts" / rel
                    if not rel or not target.is_file():
                        errors.append(
                            f"contracts/manifest.json: missing contract artifact '{target}'"
                        )
        except Exception as exc:
            errors.append(f"Invalid contracts/manifest.json: {exc}")

    return errors


def _git_show(repo_root: Path, sha: str, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{sha}:{rel_path}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def _git_changed_files(repo_root: Path, base_sha: str) -> list[str]:
    tracked = subprocess.run(
        ["git", "diff", "--name-only", base_sha],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    files = {line.strip() for line in tracked.stdout.splitlines() if line.strip()}
    files.update(line.strip() for line in untracked.stdout.splitlines() if line.strip())
    return sorted(files)


def _is_high_risk(rel: str) -> bool:
    if any(rel.startswith(prefix) for prefix in HIGH_RISK_PREFIXES):
        return True
    if HIGH_RISK_TCK_RE.match(rel):
        return True
    return any(sub in rel for sub in HIGH_RISK_SUBSTRINGS)


def _scan_property_tags(v2_root: Path) -> tuple[set[tuple[str, str]], list[str]]:
    """Scan Rust source and test files for `// property: <id> [<level>]` tags.

    Property tests must live under `v2/crates/*/tests/*.rs` so the non-vacuity
    runner can isolate them cleanly against `<base_sha>`.
    """
    found: set[tuple[str, str]] = set()
    errors: list[str] = []
    crates_dir = v2_root / "crates"
    if not crates_dir.is_dir():
        return found, errors

    src_files = sorted(crates_dir.glob("*/src/**/*.rs"))
    for path in src_files:
        lines = path.read_text(encoding="utf-8").splitlines()
        rel = path.relative_to(v2_root)
        for idx, line in enumerate(lines):
            if PROPERTY_TAG_RE.match(line):
                errors.append(
                    f"{rel}:{idx + 1}: property tests must live under tests/, not src/"
                )

    test_files = sorted(crates_dir.glob("*/tests/**/*.rs"))
    for path in test_files:
        lines = path.read_text(encoding="utf-8").splitlines()
        rel = path.relative_to(v2_root)
        for idx, line in enumerate(lines):
            match = PROPERTY_TAG_RE.match(line)
            if not match:
                continue
            prop_id, level = match.group(1), match.group(2)
            # Look forward across adjacent comment/attribute lines until `fn` or blank/other line.
            saw_test_attr = False
            rejected_attr = False
            for nxt in lines[idx + 1 :]:
                stripped = nxt.strip()
                if not stripped or stripped.startswith("//"):
                    continue
                if TEST_ATTR_RE.match(nxt):
                    saw_test_attr = True
                    continue
                if IGNORE_ATTR_RE.match(nxt):
                    errors.append(
                        f"{rel}:{idx + 1}: property test for '{prop_id} [{level}]' must not be marked #[ignore]"
                    )
                    rejected_attr = True
                    continue
                if CFG_ATTR_RE.match(nxt):
                    errors.append(
                        f"{rel}:{idx + 1}: property test for '{prop_id} [{level}]' must not be gated by #[cfg(...)]"
                    )
                    rejected_attr = True
                    continue
                if ALLOWED_TEST_EXTRA_ATTR_RE.match(nxt):
                    continue
                if OTHER_ATTR_RE.match(nxt):
                    errors.append(
                        f"{rel}:{idx + 1}: property test for '{prop_id} [{level}]' has unsupported attribute '{stripped}'"
                    )
                    rejected_attr = True
                    continue
                break
            if rejected_attr:
                continue
            if not saw_test_attr:
                errors.append(
                    f"{rel}:{idx + 1}: property tag '{prop_id} [{level}]' is not attached to a test function"
                )
                continue
            found.add((prop_id, level))
    return found, errors


def _validate_tag_targets(
    found_tags: set[tuple[str, str]],
    catalog_props: dict[str, dict[str, Any]],
) -> list[str]:
    errors: list[str] = []
    for prop_id, level in sorted(found_tags):
        if prop_id not in catalog_props:
            errors.append(f"Property tag references unknown catalog ID '{prop_id}' [{level}]")
            continue
        if level not in TEST_TAG_LEVELS:
            errors.append(
                f"Property tag for '{prop_id}' uses invalid test level '{level}' (expected one of {sorted(TEST_TAG_LEVELS)})"
            )
            continue
        declared = catalog_props[prop_id].get("levels", [])
        if not isinstance(declared, list) or level not in declared:
            errors.append(
                f"Property tag '{prop_id} [{level}]' declares level '{level}' not listed in catalog levels {declared!r}"
            )
    return errors


def _check_verus_phase2(v2_root: Path, repo_root: Path, base_sha: str, changed: list[str]) -> list[str]:
    errors: list[str] = []
    logic_src = v2_root / "crates" / "switch-logic" / "src"
    if logic_src.is_dir():
        for path in sorted(logic_src.rglob("*.rs")):
            cleaned = _strip_rust_comments(path.read_text(encoding="utf-8"))
            rel = path.relative_to(v2_root)
            for label, pattern in VERUS_FORBIDDEN_PATTERNS:
                if pattern.search(cleaned):
                    errors.append(
                        f"Verus anti-gaming violation in {rel}: forbidden '{label}' present in Phase 2"
                    )

    for rel in changed:
        if rel.startswith("v2/crates/switch-logic/src/spec/") and rel.endswith(".rs"):
            errors.append(f"Freeze broken: Verus spec module modified in Phase 2: {rel}")
            continue
        if rel.startswith("v2/crates/switch-logic/src/") and rel.endswith(".rs"):
            old_text = _git_show(repo_root, base_sha, rel)
            if old_text is None:
                # Newly added file in Phase 2 is allowed (still checked above for forbidden patterns).
                continue
            new_path = repo_root / rel
            if not new_path.is_file():
                errors.append(f"Freeze broken: switch-logic source file deleted in Phase 2: {rel}")
                continue
            old_specs, old_headers = _extract_verus_contracts(old_text)
            new_specs, new_headers = _extract_verus_contracts(new_path.read_text(encoding="utf-8"))
            for name, old_body in old_specs.items():
                if name not in new_specs:
                    errors.append(
                        f"Freeze broken: Verus spec fn '{name}' deleted in {rel}"
                    )
                elif new_specs[name] != old_body:
                    errors.append(
                        f"Freeze broken: Verus spec fn '{name}' modified in {rel}"
                    )
            for name, old_hdr in old_headers.items():
                if name not in new_headers:
                    errors.append(
                        f"Freeze broken: pub fn contract '{name}' deleted in {rel}"
                    )
                elif new_headers[name] != old_hdr:
                    errors.append(
                        f"Freeze broken: pub fn contract '{name}' modified in {rel}"
                    )
    return errors


def _check_contracts_freeze(repo_root: Path, base_sha: str, changed: list[str]) -> list[str]:
    errors: list[str] = []
    manifest_rel = "v2/properties/contracts/manifest.json"
    old_manifest_text = _git_show(repo_root, base_sha, manifest_rel)
    old_entries: dict[str, dict[str, Any]] = {}
    if old_manifest_text is not None:
        try:
            old_manifest = json.loads(old_manifest_text)
            for entry in old_manifest.get("contracts", []):
                old_entries[str(entry.get("path", ""))] = entry
        except json.JSONDecodeError:
            errors.append(f"Unable to parse {manifest_rel} at {base_sha}")

    new_entries: dict[str, dict[str, Any]] = {}
    new_manifest_path = repo_root / manifest_rel
    if new_manifest_path.is_file():
        try:
            new_manifest = json.loads(new_manifest_path.read_text(encoding="utf-8"))
            for entry in new_manifest.get("contracts", []):
                new_entries[str(entry.get("path", ""))] = entry
        except json.JSONDecodeError:
            pass

    if manifest_rel in changed:
        for path, old_entry in old_entries.items():
            if old_entry.get("kind") == "hand_authored":
                if new_entries.get(path) != old_entry:
                    errors.append(
                        f"Freeze broken: hand-authored contract manifest entry modified/removed: {path}"
                    )
        for path, new_entry in new_entries.items():
            if path not in old_entries and new_entry.get("kind") == "hand_authored":
                errors.append(
                    f"Freeze broken: hand-authored contract added in Phase 2: {path}"
                )

    for rel in changed:
        if not rel.startswith("v2/properties/contracts/") or rel == manifest_rel:
            continue
        subpath = rel.removeprefix("v2/properties/contracts/")
        old_entry = old_entries.get(subpath)
        new_entry = new_entries.get(subpath)
        if old_entry and old_entry.get("kind") == "generated":
            continue
        if new_entry and new_entry.get("kind") == "generated":
            continue
        errors.append(f"Freeze broken: hand-authored contract modified in Phase 2: {rel}")

    return errors


def _check_catalog_freeze(repo_root: Path, base_sha: str, changed: list[str]) -> list[str]:
    errors: list[str] = []
    for rel in changed:
        if not (rel.startswith("v2/properties/catalog/") and rel.endswith(".yaml")):
            continue
        old_text = _git_show(repo_root, base_sha, rel)
        new_path = repo_root / rel
        if old_text is None or not new_path.is_file():
            errors.append(f"Freeze broken: catalog file added or deleted in Phase 2: {rel}")
            continue
        old_props = {
            str(p["id"]): p for p in _load_yaml_properties(old_text, f"{base_sha}:{rel}")
        }
        new_props = {
            str(p["id"]): p
            for p in _load_yaml_properties(new_path.read_text(encoding="utf-8"), rel)
        }
        if set(old_props.keys()) != set(new_props.keys()):
            errors.append(
                f"Freeze broken: catalog {rel} added or removed properties in Phase 2"
            )
            continue
        for prop_id, old_prop in old_props.items():
            new_prop = new_props[prop_id]
            old_status = old_prop.get("status")
            new_status = new_prop.get("status")
            if old_status != new_status and not (
                old_status == "proposed" and new_status == "checked"
            ):
                errors.append(
                    f"Freeze broken: {rel}:{prop_id} invalid status transition '{old_status}' -> '{new_status}' (only proposed -> checked allowed)"
                )
            old_cmp = {k: v for k, v in old_prop.items() if k not in ("status", "gaps")}
            new_cmp = {k: v for k, v in new_prop.items() if k not in ("status", "gaps")}
            if old_cmp != new_cmp:
                errors.append(
                    f"Freeze broken: catalog {rel}:{prop_id} changed beyond allowed proposed->checked / gaps cleanup"
                )
    return errors


def check_freeze(base_sha: str, v2_root: Path | None = None) -> tuple[list[str], list[str]]:
    """Verify Phase 2 completeness and that frozen Phase 1 spec artifacts were not altered."""
    root = v2_root or V2_ROOT
    repo_root = root.parent
    errors: list[str] = []
    escalations: list[str] = []

    changed = _git_changed_files(repo_root, base_sha)
    for rel in changed:
        if _is_high_risk(rel):
            escalations.append(f"High-risk path touched (requires human review): {rel}")

        if rel.startswith("v2/properties/specs/") and (
            rel.endswith(".qnt")
            or rel == "v2/properties/specs/manifest.json"
            or rel == "v2/properties/specs/run.py"
        ):
            if rel == "v2/properties/specs/run.py":
                errors.append(f"Freeze broken: Quint runner modified in Phase 2: {rel}")
            else:
                errors.append(f"Freeze broken: Quint spec artifact modified in Phase 2: {rel}")
        elif rel == "v2/properties/divergences.yaml":
            errors.append(f"Freeze broken: divergences.yaml modified in Phase 2: {rel}")

    errors.extend(_check_catalog_freeze(repo_root, base_sha, changed))
    errors.extend(_check_contracts_freeze(repo_root, base_sha, changed))
    errors.extend(_check_verus_phase2(root, repo_root, base_sha, changed))

    # Completeness: every non-retired property must be checked, gap-free, and covered.
    found_tags, tag_errors = _scan_property_tags(root)
    errors.extend(tag_errors)

    catalog_entries, _ = _load_catalog(root)
    catalog_props = {
        str(prop["id"]): prop for _, prop in catalog_entries if "id" in prop
    }
    errors.extend(_validate_tag_targets(found_tags, catalog_props))
    for path, prop in catalog_entries:
        prop_id = str(prop.get("id", "<unknown>"))
        status = prop.get("status")
        if status == "retired":
            continue
        if status != "checked":
            errors.append(
                f"Phase 2 incomplete: {path.name}:{prop_id} still has status '{status}' (expected 'checked')"
            )
        if "gaps" in prop:
            errors.append(
                f"Phase 2 incomplete: {path.name}:{prop_id} still has 'gaps' declared"
            )
        levels = prop.get("levels", [])
        if isinstance(levels, list):
            for level in levels:
                if level in TEST_TAG_LEVELS and (prop_id, level) not in found_tags:
                    errors.append(
                        f"Missing checker: {path.name}:{prop_id} declares level '{level}' with no '// property: {prop_id} [{level}]' test"
                    )

    return errors, escalations


def main() -> int:
    parser = argparse.ArgumentParser(description="Switch Base v2 static spec gate")
    parser.add_argument("--spec-phase", action="store_true", help="Run Phase 1 spec validation")
    parser.add_argument(
        "--check-freeze",
        metavar="SHA",
        help="Run Phase 2 freeze & completeness check against approved spec SHA",
    )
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
