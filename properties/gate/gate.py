#!/usr/bin/env python3
"""The property catalog's gate: reads the catalog and the checkers' tags, runs nothing.

The catalog (`properties/catalog/*.yaml`) lists what Switch promises. Each
checker names the property it checks with a tag on the definition that checks
it, and this script holds the two to account:

* every entry is well formed and its id is unique;
* a tag names a property that exists, at a level that property lists, and
  sits on a definition: a tag in a comment, a docstring or above nothing is
  an error, and a skipped or expected-to-fail test does not count as a checker;
* a `checked` property has a checker at every level it lists, and no gaps;
* a gap is never listed for a level that has a checker, so a stale excuse
  cannot outlive the checker that replaced it;
* a formal property's `spec` names a definition that exists once its model
  does, and a `checked` one has its model tag on exactly that definition;
* every state machine whose search is split into shards
  (`core/tests/switch_core/properties/test_*.py` taking a `shard`) has its entry
  in the nightly run's matrix (`.github/workflows/properties-scheduled.yml`),
  and every entry there names a test file that exists, so a machine is never
  left out of its long search.

Tags, by level (`<id>` is the property's id):

    model  `/// @property <id>` directly above a Quint definition
    code   `@pytest.mark.property("<id>")` on a test
    system `@checks("<id>")` on a history check
    ui     `@property <id>` in the doc comment directly above a Bombadil export
    system `@property <id>` in the doc comment directly above an export of the fast
           lane (`console/tooling-e2e/src/fast/*.ts`): a scenario or a probe
    code   `@property <id>` in the doc comment directly above an `it` or `it.each`
           in a package's vitest file (`console/packages/*/src/**/*.test.ts`)

An assertion in the server from `antithesis.assertions` that states something
(`always*`, `unreachable`) and whose message starts with a property id, alone or
before `: `, is evidence at the `system` level: the run's assertion log is read
after the fast lane (`properties/history/assertions.py`). `sometimes*` and
`reachable` only show a state was reached, so they are not evidence. A message
that does not start with an id is not about a catalog property, and one that is
not a string literal is an error.

It needs only PyYAML and Pydantic:

    uv run --no-project --with 'pyyaml>=6,<7' --with 'pydantic>=2,<3' \\
        python properties/gate/gate.py check
    just properties
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

REPO_ROOT = Path(__file__).resolve().parents[2]

Level = Literal["model", "code", "system", "ui"]
LEVELS: tuple[Level, ...] = ("model", "code", "system", "ui")

ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*\.[a-z][a-z0-9]*(-[a-z0-9]+)*$")
SPEC_PATTERN = re.compile(r"^(?P<path>[^:]+\.qnt)::(?P<name>\w+)$")

SPECS_DIR = "properties/specs"
MODEL_GLOB = f"{SPECS_DIR}/**/*.qnt"
CODE_GLOBS = ("core/tests/switch_core/properties/**/*.py",)
SYSTEM_GLOB = "properties/history/**/*.py"
UI_GLOB = "console/tooling-e2e/src/explore/spec/*.ts"
FAST_GLOB = "console/tooling-e2e/src/fast/*.ts"
VITEST_GLOB = "console/packages/*/src/**/*.test.ts"
ASSERT_GLOB = "core/switch_core/**/*.py"
RUST_ASSERT_GLOB = "rust/**/*.rs"
ASSERT_PREFIXES = ("always", "sometimes", "reachable", "unreachable")
ASSERT_EVIDENCE = ("always", "unreachable")
ASSERT_MESSAGE = re.compile(
    r"^(?P<id>[a-z][a-z0-9]*\.[a-z][a-z0-9]*(-[a-z0-9]+)*)(: |$)"
)
RUST_LINE_COMMENT = re.compile(r"//[^\n]*")
RUST_ASSERT_MACRO = re.compile(
    r"\b(?:antithesis_sdk::)?assert_(?P<kind>always_or_unreachable|always|unreachable)!\s*\("
)
RUST_STRING_LITERAL = re.compile(r'"(?P<value>[^"\\]*(?:\\.[^"\\]*)*)"')


def _rust_assertion_tags(text: str, label: str) -> list[tuple[str, Tag]]:
    """Extract Antithesis assertion tags from Rust source after stripping
    `/* ... */` and `// ...` comments, handling nested parentheses in the
    condition expression (e.g. `assert_always!(seqs.is_sorted(), "id: ...")`)."""
    stripped = RUST_LINE_COMMENT.sub("", BLOCK_COMMENT.sub("", text))
    found: list[tuple[str, Tag]] = []
    for macro in RUST_ASSERT_MACRO.finditer(stripped):
        # Walk from the opening `(` of the macro invocation to its matching `)`.
        depth = 1
        pos = macro.end()
        in_str = False
        escaped = False
        while pos < len(stripped) and depth > 0:
            ch = stripped[pos]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            pos += 1
        args = stripped[macro.end() : pos - 1]
        str_match = RUST_STRING_LITERAL.search(args)
        if str_match is None:
            continue
        msg_match = ASSERT_MESSAGE.match(str_match["value"])
        if msg_match is not None:
            found.append(
                (msg_match["id"], Tag("system", label, f"assert_{macro['kind']}!"))
            )
    return found


BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
QUINT_DEFINITION = r"(?:pure[ \t]+)?(?:val|def|temporal|action|run)[ \t]+(?P<name>\w+)"
QUINT_DOC = re.compile(
    r"(?P<doc>(?:^[ \t]*///[^\n]*\n)+)"
    rf"(?:[ \t]*{QUINT_DEFINITION})?",
    re.MULTILINE,
)
QUINT_TAG = re.compile(r"^[ \t]*///[ \t]*@property[ \t]+(?P<id>\S+)", re.MULTILINE)
QUINT_NAME = re.compile(rf"^[ \t]*{QUINT_DEFINITION}", re.MULTILINE)
TS_DOC_COMMENT = re.compile(
    r"/\*\*(?P<body>(?:(?!\*/).)*)\*/\s*(?:export\s+(?:default\s+)?(?:async\s+)?(?:const|let|function\*?|class|interface|type|enum)\s+(?P<name>\w+))?",
    re.DOTALL,
)
TS_TEST_DOC = re.compile(
    r"/\*\*(?P<body>(?:(?!\*/).)*)\*/\s*"
    r"(?P<fn>(?:it|test)(?:\.[A-Za-z]+(?:\([^()\n]*\))?)*)"
    r"(?:\((?:(?!\n[ \t]*\n).)*?\)\(|\()\s*(?P<quote>['\"`])(?P<title>.*?)(?P=quote)",
    re.DOTALL,
)
TS_NOT_RUN = {"skip", "todo", "skipIf", "fails"}
TS_TAG = re.compile(r"^\s*\*\s*@property\s+(?P<id>[^\s{]\S*)", re.MULTILINE)

NOT_RUN = {"pytest.mark.skip", "pytest.mark.xfail"}


class Property(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    statement: str
    kind: Literal["safety", "liveness", "reachability"]
    formality: Literal["informal", "semi-formal", "formal"]
    levels: list[Level] = Field(min_length=1)
    owner: str
    status: Literal["proposed", "checked", "retired"]
    spec: str | None = None
    notes: str | None = None
    gaps: dict[Level, str] = {}
    # Properties this one exists to make hold, which a reader should not count
    # as separate assurance: a mechanism, not something a user observes.
    supports: list[str] = []
    # A check that shows the harness works, not that Switch does: it counts as
    # no assurance of its own.
    smoke: bool = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not ID_PATTERN.match(self.id):
            raise ValueError(f"id {self.id!r} is not `area.kebab-name`")
        if len(set(self.levels)) != len(self.levels):
            raise ValueError("levels lists a level twice")
        for level, reason in self.gaps.items():
            if level not in self.levels:
                raise ValueError(f"gap for {level!r}, which is not one of its levels")
            if not reason.strip():
                raise ValueError(f"gap for {level!r} gives no reason")
        if self.id in self.supports:
            raise ValueError("a property cannot support itself")
        if self.status == "checked" and self.gaps:
            raise ValueError("a checked property has no gaps")
        if self.formality == "formal" and self.spec is None:
            raise ValueError("a formal property names its `spec`")
        if self.formality != "formal" and self.spec is not None:
            raise ValueError("only a formal property has a `spec`")
        if self.spec is not None and not SPEC_PATTERN.match(self.spec):
            raise ValueError(f"spec {self.spec!r} is not `path.qnt::Definition`")
        if self.formality == "formal" and "model" not in self.levels:
            raise ValueError("a formal property is checked at the model level")
        return self


class Catalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    properties: list[Property]


class ContractEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    description: str = Field(min_length=1)
    runners: dict[str, str] = Field(min_length=1)


class ContractManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled_implementations: list[str] = Field(min_length=1)
    contracts: list[ContractEntry] = Field(min_length=1)


class DivergenceMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: str | None = None
    path_prefix: str | None = None
    kind: Literal["status", "body", "snapshot"] | None = None
    field: str | None = None


class DivergenceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    area: str = Field(min_length=1)
    target_a_behavior: str = Field(min_length=1)
    target_b_behavior: str = Field(min_length=1)
    authority: str = Field(min_length=1)
    status: Literal["intentional", "temporary"]
    match: DivergenceMatch | None = None


class DivergenceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    divergences: list[DivergenceEntry] = Field(default_factory=list)


@dataclass(frozen=True)
class Tag:
    level: Level
    file: str
    target: str


def load_catalog(root: Path) -> tuple[list[Property], list[str]]:
    """The catalog's properties, and every problem found reading it."""
    properties: list[Property] = []
    problems: list[str] = []
    files = sorted((root / "properties" / "catalog").glob("*.yaml"))
    if not files:
        problems.append("properties/catalog has no *.yaml files")
    for path in files:
        label = path.relative_to(root).as_posix()
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            catalog = Catalog.model_validate(raw)
        except (yaml.YAMLError, ValidationError) as error:
            problems.append(f"{label}: {error}")
            continue
        properties.extend(catalog.properties)
    seen: set[str] = set()
    for prop in properties:
        if prop.id in seen:
            problems.append(f"{prop.id}: listed more than once")
        seen.add(prop.id)
    return properties, problems


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _decorator_name(node: ast.expr) -> str:
    return _dotted(node.func if isinstance(node, ast.Call) else node)


def _mark_stops_a_test(node: ast.expr) -> bool:
    """Whether a mark means the test does not run: a skip or an expected
    failure, or a `skipif` whose condition is the literal `True`. Any other
    `skipif` depends on where it runs, so the test still counts."""
    name = _decorator_name(node)
    if name in NOT_RUN:
        return True
    if name == "pytest.mark.skipif" and isinstance(node, ast.Call) and node.args:
        first = node.args[0]
        return isinstance(first, ast.Constant) and first.value is True
    return False


def _module_marks_stop_tests(tree: ast.AST) -> bool:
    """Whether a module-level `pytestmark` stops every test in the file."""
    if not isinstance(tree, ast.Module):
        return False
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            marks = (
                node.value.elts
                if isinstance(node.value, ast.List | ast.Tuple)
                else [node.value]
            )
            return any(_mark_stops_a_test(mark) for mark in marks)
    return False


def _python_tags(
    tree: ast.AST, label: str, level: Level, decorator: str
) -> tuple[list[tuple[str, Tag]], list[str]]:
    tags: list[tuple[str, Tag]] = []
    problems: list[str] = []

    def visit(node: ast.AST, not_run: bool) -> None:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            not_run = not_run or any(_mark_stops_a_test(d) for d in node.decorator_list)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for d in node.decorator_list:
                    if _decorator_name(d) != decorator:
                        continue
                    first = d.args[0] if isinstance(d, ast.Call) and d.args else None
                    if not (
                        isinstance(first, ast.Constant) and isinstance(first.value, str)
                    ):
                        problems.append(
                            f"{label}:{d.lineno}: `{decorator}` on {node.name} "
                            "takes the property id as a string literal"
                        )
                    elif not not_run:
                        tags.append((first.value, Tag(level, label, node.name)))
        for child in ast.iter_child_nodes(node):
            visit(child, not_run)

    visit(tree, _module_marks_stop_tests(tree))
    return tags, problems


def _assertion_tags(
    tree: ast.AST, label: str
) -> tuple[list[tuple[str, Tag]], list[str]]:
    """Assertions from `antithesis.assertions` whose message names a property,
    and every assertion call whose message is not a string literal.

    The SDK keys an assertion by its message, so a message built at run time
    would make unbounded ids, and the gate could not read which property it is
    for. Only the assertions that state something (`always*`, `unreachable`)
    are evidence; `sometimes*` and `reachable` show a state was reached, which
    is not the property holding."""
    functions: dict[str, str] = {}
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "antithesis.assertions":
            for alias in node.names:
                functions[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module == "antithesis":
            for alias in node.names:
                if alias.name == "assertions":
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "antithesis.assertions":
                    modules.add(alias.asname or "antithesis.assertions")
    tags: list[tuple[str, Tag]] = []
    problems: list[str] = []

    def called(func: ast.expr) -> str | None:
        if isinstance(func, ast.Name):
            return functions.get(func.id)
        if isinstance(func, ast.Attribute) and ast.unparse(func.value) in modules:
            return func.attr
        return None

    def visit(node: ast.AST, owner: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            owner = node.name
        name = called(node.func) if isinstance(node, ast.Call) else None
        if (
            isinstance(node, ast.Call)
            and name is not None
            and name.startswith(ASSERT_PREFIXES)
        ):
            position = (
                0
                if name in ("reachable", "unreachable")
                else 2
                if "_than" in name
                else 1
            )
            message = (
                node.args[position]
                if len(node.args) > position
                else next(
                    (kw.value for kw in node.keywords if kw.arg == "message"), None
                )
            )
            if not (
                isinstance(message, ast.Constant) and isinstance(message.value, str)
            ):
                problems.append(
                    f"{label}:{node.lineno}: `{name}` takes its message as a string literal"
                )
            elif name.startswith(ASSERT_EVIDENCE):
                match = ASSERT_MESSAGE.match(message.value)
                if match:
                    tags.append((match["id"], Tag("system", label, owner)))
        for child in ast.iter_child_nodes(node):
            visit(child, owner)

    if functions or modules:
        visit(tree, "<module>")
    return tags, problems


def find_tags(root: Path) -> tuple[dict[str, list[Tag]], list[str]]:
    """Each tagged property id with its tags, and every problem found reading them."""
    found: dict[str, list[Tag]] = defaultdict(list)
    problems: list[str] = []

    for path in sorted(root.glob(MODEL_GLOB)):
        label = path.relative_to(root).as_posix()
        text = BLOCK_COMMENT.sub("", path.read_text(encoding="utf-8"))
        for block in QUINT_DOC.finditer(text):
            for tag in QUINT_TAG.finditer(block["doc"]):
                if block["name"] is None:
                    problems.append(
                        f"{label}: tag for {tag['id']} is not above a definition"
                    )
                else:
                    found[tag["id"]].append(Tag("model", label, block["name"]))

    for glob, level, decorator in (
        *((code_glob, "code", "pytest.mark.property") for code_glob in CODE_GLOBS),
        (SYSTEM_GLOB, "system", "checks"),
    ):
        for path in sorted(root.glob(glob)):
            label = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=label)
            except SyntaxError as error:
                problems.append(f"{label}: cannot be read for tags: {error}")
                continue
            tags, tag_problems = _python_tags(tree, label, level, decorator)
            problems.extend(tag_problems)
            for tagged, tag in tags:
                found[tagged].append(tag)

    for path in sorted(root.glob(ASSERT_GLOB)):
        label = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=label)
        except SyntaxError as error:
            problems.append(f"{label}: cannot be read for assertions: {error}")
            continue
        tags, tag_problems = _assertion_tags(tree, label)
        problems.extend(tag_problems)
        for tagged, tag in tags:
            found[tagged].append(tag)

    for path in sorted(root.glob(RUST_ASSERT_GLOB)):
        label = path.relative_to(root).as_posix()
        for tagged, tag in _rust_assertion_tags(
            path.read_text(encoding="utf-8"), label
        ):
            found[tagged].append(tag)

    for ts_glob, ts_level in ((UI_GLOB, "ui"), (FAST_GLOB, "system")):
        for path in sorted(root.glob(ts_glob)):
            label = path.relative_to(root).as_posix()
            for comment in TS_DOC_COMMENT.finditer(path.read_text(encoding="utf-8")):
                for tag in TS_TAG.finditer(comment["body"]):
                    if comment["name"] is None:
                        problems.append(
                            f"{label}: tag for {tag['id']} is not above an export"
                        )
                    else:
                        found[tag["id"]].append(Tag(ts_level, label, comment["name"]))
    for path in sorted(root.glob(VITEST_GLOB)):
        label = path.relative_to(root).as_posix()
        for comment in TS_TEST_DOC.finditer(path.read_text(encoding="utf-8")):
            skipped = TS_NOT_RUN & set(
                re.sub(r"\([^()]*\)", "", comment["fn"]).split(".")[1:]
            )
            for tag in TS_TAG.finditer(comment["body"]):
                if skipped:
                    problems.append(
                        f"{label}: {comment['title']!r} is tagged for {tag['id']} but is {comment['fn']}, which does not run"
                    )
                else:
                    found[tag["id"]].append(Tag("code", label, comment["title"]))
    return found, problems


def _spec_problems(root: Path, prop: Property, tags: list[Tag]) -> list[str]:
    assert prop.spec is not None
    match = SPEC_PATTERN.match(prop.spec)
    assert match is not None
    label = f"{SPECS_DIR}/{match['path']}"
    path = root / label
    if not path.is_file():
        if prop.status == "checked":
            return [f"{prop.id}: checked, but {label} does not exist"]
        return []
    text = BLOCK_COMMENT.sub("", path.read_text(encoding="utf-8"))
    if match["name"] not in {m["name"] for m in QUINT_NAME.finditer(text)}:
        return [f"{prop.id}: {match['name']} is not defined in {label}"]
    if prop.status == "checked" and Tag("model", label, match["name"]) not in tags:
        return [
            f"{prop.id}: checked, but {match['name']} in {label} carries no tag for it"
        ]
    return []


MACHINES = Path("core/tests/switch_core/properties")
NIGHTLY = Path(".github/workflows/properties-scheduled.yml")
CONTRACTS_MANIFEST = Path("properties/contracts/manifest.yaml")
DIVERGENCES_MANIFEST = Path("properties/divergences.yaml")
_TAKES_A_SHARD = re.compile(r"\bshard: Shard\b")


def _divergences_problems(root: Path, by_id: dict[str, Property]) -> list[str]:
    """Validate `properties/divergences.yaml`: unique ids and every `authority`
    references an existing catalog property ID or an existing contract file."""
    path = root / DIVERGENCES_MANIFEST
    if not path.exists():
        return []
    problems: list[str] = []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        manifest = DivergenceManifest.model_validate(raw)
    except (OSError, yaml.YAMLError, ValidationError) as error:
        return [f"{DIVERGENCES_MANIFEST}: {error}"]

    seen: set[str] = set()
    for entry in manifest.divergences:
        if entry.id in seen:
            problems.append(
                f"{DIVERGENCES_MANIFEST}: duplicate divergence id '{entry.id}'"
            )
        seen.add(entry.id)
        if entry.authority not in by_id and not (root / entry.authority).is_file():
            problems.append(
                f"{DIVERGENCES_MANIFEST}: divergence '{entry.id}' authority "
                f"'{entry.authority}' is neither a catalog property ID nor an existing file"
            )
    return problems


def _contracts_problems(root: Path) -> list[str]:
    """Validate `properties/contracts/manifest.yaml`, its contract files, and
    every enabled implementation's registered runner."""
    manifest_path = root / CONTRACTS_MANIFEST
    if not manifest_path.exists():
        return []
    problems: list[str] = []
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest = ContractManifest.model_validate(raw)
    except (OSError, yaml.YAMLError, ValidationError) as error:
        return [f"{CONTRACTS_MANIFEST}: {error}"]

    seen_ids: set[str] = set()
    for entry in manifest.contracts:
        if entry.id in seen_ids:
            problems.append(f"{CONTRACTS_MANIFEST}: duplicate contract id {entry.id!r}")
        seen_ids.add(entry.id)
        artifact = root / entry.path
        if not artifact.is_file():
            problems.append(
                f"{CONTRACTS_MANIFEST}: contract {entry.id!r} points to missing file {entry.path}"
            )
        elif artifact.suffix == ".json":
            try:
                json.loads(artifact.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                problems.append(
                    f"{CONTRACTS_MANIFEST}: contract {entry.id!r} ({entry.path}) is invalid JSON: {error}"
                )
        for impl in manifest.enabled_implementations:
            runner = entry.runners.get(impl)
            if not runner:
                problems.append(
                    f"{CONTRACTS_MANIFEST}: contract {entry.id!r} has no runner for enabled implementation {impl!r}"
                )
            elif not (root / runner).is_file():
                problems.append(
                    f"{CONTRACTS_MANIFEST}: contract {entry.id!r} runner for {impl!r} does not exist: {runner}"
                )
    return problems


def _nightly_problems(root: Path) -> list[str]:
    """The nightly matrix against the sharded machines on disk, both ways. A tree without the nightly workflow (a
    test's) has nothing to hold to it."""
    if not (root / NIGHTLY).exists():
        return []
    try:
        workflow = yaml.safe_load((root / NIGHTLY).read_text())
        listed = workflow["jobs"]["state-machines"]["strategy"]["matrix"]["machine"]
    except (OSError, yaml.YAMLError, KeyError, TypeError) as error:
        return [
            f"{NIGHTLY}: no state-machines matrix to check ({type(error).__name__})"
        ]
    names = set(listed)
    problems = [
        f"{NIGHTLY}: lists {name}, but {MACHINES}/test_{name}.py does not exist"
        for name in sorted(names)
        if not (root / MACHINES / f"test_{name}.py").is_file()
    ]
    for path in sorted((root / MACHINES).glob("test_*.py")):
        name = path.stem.removeprefix("test_")
        if name not in names and _TAKES_A_SHARD.search(path.read_text()):
            problems.append(
                f"{MACHINES}/{path.name}: a sharded machine missing from {NIGHTLY}'s matrix"
            )
    return problems


def check(root: Path) -> list[str]:
    """Every way the catalog and the checkers disagree; empty when they agree."""
    properties, problems = load_catalog(root)
    by_id = {prop.id: prop for prop in properties}
    tags, tag_problems = find_tags(root)
    problems.extend(tag_problems)

    for tagged, found in sorted(tags.items()):
        prop = by_id.get(tagged)
        for tag in found:
            where = f"{tag.level} ({tag.file}: {tag.target})"
            if prop is None:
                problems.append(f"{tagged}: tagged at {where}, but not in the catalog")
            elif prop.status == "retired":
                problems.append(f"{tagged}: retired, but still checked at {where}")
            elif tag.level not in prop.levels:
                problems.append(f"{tagged}: checked at {where}, which it does not list")

    for prop in properties:
        for supported in prop.supports:
            if supported not in by_id:
                problems.append(f"{prop.id}: supports {supported}, not in the catalog")
        found = tags.get(prop.id, [])
        checked_at = {tag.level for tag in found}
        for level in prop.levels:
            if level in checked_at and level in prop.gaps:
                problems.append(
                    f"{prop.id}: lists a gap at {level}, which has a checker"
                )
            if prop.status == "checked" and level not in checked_at:
                problems.append(f"{prop.id}: checked, but nothing checks it at {level}")
        if prop.spec is not None:
            problems.extend(_spec_problems(root, prop, found))
    problems.extend(_nightly_problems(root))
    problems.extend(_contracts_problems(root))
    problems.extend(_divergences_problems(root, by_id))
    return problems


def table(root: Path) -> str:
    """Property by level: `yes` a checker exists, `gap` an excuse is listed, `-` neither, blank not needed."""
    properties, _ = load_catalog(root)
    tags, _ = find_tags(root)
    width = max((len(prop.id) for prop in properties), default=0)
    lines = [
        f"{'property':<{width}}  {'status':<8}  "
        + "  ".join(f"{level:<6}" for level in LEVELS)
        + "  note"
    ]
    for prop in properties:
        checked_at = {tag.level for tag in tags.get(prop.id, [])}
        cells = []
        for level in LEVELS:
            if level not in prop.levels:
                cells.append("")
            elif level in checked_at:
                cells.append("yes")
            elif level in prop.gaps:
                cells.append("gap")
            else:
                cells.append("-")
        note = "smoke" if prop.smoke else ""
        if prop.supports:
            note = f"supports {', '.join(prop.supports)}"
        lines.append(
            f"{prop.id:<{width}}  {prop.status:<8}  "
            + "  ".join(f"{cell:<6}" for cell in cells)
            + f"  {note}".rstrip()
        )
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["check", "table"])
    command = parser.parse_args(argv).command
    if command == "table":
        print(table(REPO_ROOT))
        return 0
    problems = check(REPO_ROOT)
    for problem in problems:
        print(
            f"::error::{problem}" if _in_github_actions() else problem, file=sys.stderr
        )
    if problems:
        return 1
    print("The property catalog and its checkers agree.")
    return 0


def _in_github_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
