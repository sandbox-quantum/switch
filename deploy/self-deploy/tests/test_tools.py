"""The parameter reference's completeness check, and the internal-reference grep."""

from __future__ import annotations

import json
from pathlib import Path

import no_internal_refs
import param_docs

GOOD_TF = """
variable "region" {
  description = "AWS region for everything. Change when: never after the first apply. After install: never."
  type        = string
}

variable "box_node_count" {
  description = "Box nodes. Change when: more people use devices. After install: safe."
  type        = object({ min = number, max = number })
  default     = { min = 1, max = 10 }
  validation {
    condition     = var.box_node_count.min >= 1
    error_message = "min must be at least 1."
  }
}
"""

GOOD_SCHEMA = {
    "type": "object",
    "properties": {
        "boxes": {
            "type": "object",
            "properties": {
                "warmPool": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 2,
                    "description": "Spare devices kept ready.",
                    "x-when-to-change": "When people wait for a device at busy times.",
                    "x-after-install": "safe",
                }
            },
        }
    },
}


def folder(tmp_path: Path, tf: str = GOOD_TF, schema: dict | None = None) -> Path:
    (tmp_path / "terraform").mkdir()
    (tmp_path / "terraform" / "variables.tf").write_text(tf)
    (tmp_path / "charts" / "switch-boxes").mkdir(parents=True)
    (tmp_path / "charts" / "switch-boxes" / "values.schema.json").write_text(
        json.dumps(schema or GOOD_SCHEMA)
    )
    return tmp_path


def test_a_fully_documented_package_writes_and_then_checks_clean(
    tmp_path: Path,
) -> None:
    root, out = folder(tmp_path), tmp_path / "parameters.md"
    assert param_docs.main(["--write", "--root", str(root), "--out", str(out)]) == 0
    text = out.read_text()
    assert "| `region` |" in text and "required: the person answers it" in text
    assert (
        "| `boxes.warmPool` |" in text
        and "at least 0" in text
        and "min must be at least 1." in text
    )
    assert param_docs.main(["--check", "--root", str(root), "--out", str(out)]) == 0


def test_a_stale_reference_fails_the_check(tmp_path: Path) -> None:
    root, out = folder(tmp_path), tmp_path / "parameters.md"
    param_docs.main(["--write", "--root", str(root), "--out", str(out)])
    (root / "terraform" / "variables.tf").write_text(
        GOOD_TF.replace("AWS region", "The region")
    )
    assert param_docs.main(["--check", "--root", str(root), "--out", str(out)]) == 1


def test_each_missing_piece_is_named(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    schema = json.loads(json.dumps(GOOD_SCHEMA))
    leaf = schema["properties"]["boxes"]["properties"]["warmPool"]
    del leaf["x-when-to-change"]
    leaf["x-after-install"] = "sometimes"
    tf = GOOD_TF.replace(
        " Change when: more people use devices. After install: safe.", ""
    )
    root, out = folder(tmp_path, tf, schema), tmp_path / "parameters.md"
    assert param_docs.main(["--write", "--root", str(root), "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert (
        "boxes.warmPool: no x-when-to-change" in err
        and "isn't one of safe, restart, never" in err
    )
    assert "box_node_count: no `Change when:` sentence" in err


def test_nothing_to_document_fails(tmp_path: Path) -> None:
    assert (
        param_docs.main(
            ["--check", "--root", str(tmp_path), "--out", str(tmp_path / "p.md")]
        )
        == 1
    )


def test_the_grep_finds_account_ids_and_named_internals_but_not_placeholders(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.md").write_text("account 000000000000 is the placeholder\n")
    assert no_internal_refs.findings([tmp_path]) == []
    (tmp_path / "b.md").write_text("role arn:aws:iam::123456789012:role/x\n")
    (tmp_path / "c.md").write_text("ask on our tailnet over tailscale\n")
    (tmp_path / "d.md").write_text(
        "a fine line internal-refs: allow (an example) 123456789012\n"
    )
    found = no_internal_refs.findings([tmp_path])
    assert any("b.md:1: AWS account id" in f for f in found)
    assert any("c.md:1: Tailscale" in f for f in found)
    assert not any("d.md" in f for f in found)


def test_the_package_itself_names_nothing_internal() -> None:
    assert no_internal_refs.findings([Path(__file__).resolve().parents[1]]) == []
