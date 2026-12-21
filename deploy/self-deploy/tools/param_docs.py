"""The parameter reference (`docs/self-deploy/parameters.md`), made from the parameters themselves.

    param_docs.py --write     write the reference
    param_docs.py --check     exit 1 if a parameter isn't fully documented, or the reference is out of date (CI)

Sources: each chart's `values.schema.json` and the Terraform module's `variables.tf`. Every parameter a customer may
set must say what it does, its default, its valid values, when to change it, and whether that's safe after install:

- a chart value (a schema property with no `properties` of its own): `description`, `default`, `x-when-to-change`,
  and `x-after-install`, one of `safe`, `restart` (applies on the next rollout) or `never` (set it before install;
  changing it means a new deployment). Valid values come from its `type`, `enum`, `pattern`, `minimum`, `maximum`.
- a Terraform variable: a `description` with a `Change when:` sentence and ending `After install: safe|restart|never.`
  A variable with no `default` is a question the person answers. Valid values come from its `type` and its
  `validation` blocks' `error_message`.

Reads with Python's standard library only. The `variables.tf` reader is not a full HCL parser: it reads the shape
`variables.tf` is written in (one `description = "…"` line, `type`, `default`, `validation { … }`).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
SELF_DEPLOY = ROOT / "deploy" / "self-deploy"
OUT = ROOT / "docs" / "self-deploy" / "parameters.md"
CHARTS = ("switch-server", "switch-boxes")
AFTER_INSTALL = {"safe", "restart", "never"}


@dataclass
class Parameter:
    source: str
    name: str
    description: str
    default: str
    valid: str
    when: str
    after: str
    problems: list[str]


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _shown(value: Any) -> str:
    if value is None:
        return "—"
    return f"`{json.dumps(value)}`"


# ---------------------------------------------------------------- charts


def schema_valid(prop: dict[str, Any]) -> str:
    parts = []
    kind = prop.get("type")
    if kind:
        parts.append(kind if isinstance(kind, str) else " or ".join(kind))
    if "enum" in prop:
        parts.append("one of " + ", ".join(f"`{v}`" for v in prop["enum"]))
    if "pattern" in prop:
        parts.append(f"matching `{prop['pattern']}`")
    if "minimum" in prop:
        parts.append(f"at least {prop['minimum']}")
    if "maximum" in prop:
        parts.append(f"at most {prop['maximum']}")
    return ", ".join(parts)


def chart_parameters(chart: str, schema: dict[str, Any]) -> list[Parameter]:
    found: list[Parameter] = []

    def walk(prop: dict[str, Any], path: str) -> None:
        children = prop.get("properties")
        if isinstance(children, dict) and children:
            for key, child in children.items():
                walk(child, f"{path}.{key}" if path else key)
            return
        problems = []
        for key in ("description", "x-when-to-change", "x-after-install"):
            if not str(prop.get(key, "")).strip():
                problems.append(f"no {key}")
        if "default" not in prop:
            problems.append("no default")
        after = str(prop.get("x-after-install", ""))
        if after and after not in AFTER_INSTALL:
            problems.append(
                f"x-after-install {after!r} isn't one of safe, restart, never"
            )
        found.append(
            Parameter(
                chart,
                path,
                prop.get("description", ""),
                _shown(prop.get("default")),
                schema_valid(prop),
                prop.get("x-when-to-change", ""),
                after,
                problems,
            )
        )

    walk(schema, "")
    return found


# ---------------------------------------------------------------- Terraform


def _block_end(text: str, start: int) -> int:
    """The index just after the `}` closing the block whose `{` is at `start`, skipping strings."""
    depth, i, quoted = 0, start, False
    while i < len(text):
        ch = text[i]
        if quoted:
            if ch == "\\":
                i += 1
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
        elif ch in "{[(":
            depth += 1
        elif ch in "}])":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("a block in variables.tf isn't closed")


def _value_after(body: str, key: str) -> str | None:
    """The text of `key = …` at the top of a block body: a string, or a bracketed value, or the rest of the line."""
    match = re.search(rf"(?m)^\s*{key}\s*=\s*", body)
    if not match:
        return None
    rest = body[match.end() :]
    if rest.startswith('"'):
        end = re.match(r'"((?:[^"\\]|\\.)*)"', rest)
        return json.loads(end.group(0)) if end else None
    if rest[:1] in "{[":
        return " ".join(rest[: _block_end(rest, 0)].split())
    return rest.split("\n", 1)[0].strip()


def terraform_parameters(text: str) -> list[Parameter]:
    found: list[Parameter] = []
    for match in re.finditer(r'(?m)^variable\s+"([A-Za-z0-9_]+)"\s*\{', text):
        name = match.group(1)
        body = text[match.end() - 1 : _block_end(text, match.end() - 1)]
        top = re.sub(r"(?s)validation\s*\{.*?\n\s*\}", "", body)
        description = _value_after(top, "description") or ""
        kind = _value_after(top, "type") or ""
        default = _value_after(top, "default")
        rules = [
            json.loads(m)
            for m in re.findall(r'error_message\s*=\s*("(?:[^"\\]|\\.)*")', body)
        ]
        when_match = re.search(
            r"Change when:\s*(.+?)(?:\s*After install:|$)", description, re.S
        )
        after_match = re.search(
            r"After install:\s*(safe|restart|never)\.?\s*$", description
        )
        problems = []
        if not description:
            problems.append("no description")
        if not when_match:
            problems.append("no `Change when:` sentence")
        if not after_match:
            problems.append("no `After install: safe|restart|never.` ending")
        what = re.split(r"\s*Change when:", description)[0].strip()
        found.append(
            Parameter(
                "terraform",
                name,
                what,
                "required: the person answers it"
                if default is None
                else f"`{default}`",
                "; ".join([kind, *rules]) if rules else kind,
                when_match.group(1).strip() if when_match else "",
                after_match.group(1) if after_match else "",
                problems,
            )
        )
    return found


# ---------------------------------------------------------------- the reference


def collect(root: Path) -> list[Parameter]:
    found: list[Parameter] = []
    variables = root / "terraform" / "variables.tf"
    if variables.is_file():
        found += terraform_parameters(variables.read_text())
    for chart in CHARTS:
        schema = root / "charts" / chart / "values.schema.json"
        if schema.is_file():
            found += chart_parameters(chart, json.loads(schema.read_text()))
    return found


def render(params: list[Parameter]) -> str:
    lines = [
        "# Self-deploy parameters",
        "",
        "Made by `deploy/self-deploy/tools/param_docs.py --write` from the charts' `values.schema.json` and the",
        "Terraform module's `variables.tf`; don't edit it by hand. Set chart values in `values-customer.yaml` and",
        "Terraform variables in `switch.tfvars`, never in the package's own files.",
        "",
        "**After install:** *safe* takes effect on the next `helm upgrade` or `terraform apply`; *restart* also",
        "restarts the parts that read it; *never* must be set before the first install, and changing it means a new",
        "deployment.",
    ]
    for source in ("terraform", *CHARTS):
        rows = [p for p in params if p.source == source]
        if not rows:
            continue
        title = (
            "Terraform variables (`switch.tfvars`)"
            if source == "terraform"
            else f"`{source}` chart values (`values-customer.yaml`)"
        )
        lines += [
            "",
            f"## {title}",
            "",
            "| Parameter | What it does | Default | Valid values | When to change it | After install |",
            "|---|---|---|---|---|---|",
        ]
        for p in rows:
            lines.append(
                f"| `{p.name}` | {_cell(p.description)} | {_cell(p.default)} | {_cell(p.valid)} | {_cell(p.when)} | {_cell(p.after)} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument(
        "--root", default=str(SELF_DEPLOY), help="the self-deploy folder"
    )
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args(argv)
    params = collect(Path(args.root))
    text = render(params)
    out = Path(args.out)
    if args.write:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        print(f"wrote {out} ({len(params)} parameters)")
    gaps = [p for p in params if p.problems]
    for p in gaps:
        print(f"{p.source}: {p.name}: {', '.join(p.problems)}", file=sys.stderr)
    stale = args.check and (not out.is_file() or out.read_text() != text)
    if stale:
        print(
            f"{out} is out of date: run deploy/self-deploy/tools/param_docs.py --write",
            file=sys.stderr,
        )
    if not params:
        print(
            "no parameters found: no variables.tf or values.schema.json",
            file=sys.stderr,
        )
    return 1 if gaps or stale or not params else 0


if __name__ == "__main__":
    sys.exit(main())
