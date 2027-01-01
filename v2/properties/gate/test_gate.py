"""Unit tests for v2/properties/gate/gate.py using isolated temporary git repos."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import gate


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class GateTest(unittest.TestCase):
    def _init_repo(self) -> tuple[Path, Path, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        v2 = repo / "v2"

        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.invalid")
        _git(repo, "config", "user.name", "Test")

        _write(
            v2 / "properties" / "specs" / "sample.qnt",
            "module sample {\n  val inv_ok: bool = true\n}\n",
        )
        _write(v2 / "properties" / "specs" / "run.py", "#!/usr/bin/env python3\n")
        _write(v2 / "justfile", "default:\n    true\n")
        _write(repo / ".github" / "workflows" / "v2-ci.yml", "name: v2\n")
        _write(
            v2 / "properties" / "specs" / "manifest.json",
            json.dumps(
                {
                    "version": 1,
                    "configs_file": "configs.qnt",
                    "checks": [
                        {
                            "module": "sample_check",
                            "spec_file": "sample.qnt",
                            "invariants": ["inv_ok"],
                            "temporal": [],
                        }
                    ],
                    "mutants": [
                        {
                            "module": "mutant_sample",
                            "spec_file": "sample.qnt",
                            "invariant": "inv_ok",
                        }
                    ],
                }
            ),
        )
        _write(
            v2 / "properties" / "contracts" / "manifest.json",
            json.dumps(
                {
                    "version": 1,
                    "contracts": [
                        {"path": "vector.json", "kind": "hand_authored"},
                    ],
                }
            ),
        )
        _write(v2 / "properties" / "contracts" / "vector.json", "{}\n")
        _write(v2 / "properties" / "divergences.yaml", "divergences: []\n")
        _write(
            v2 / "properties" / "catalog" / "sample.yaml",
            """properties:
  - id: sample.ok
    title: Sample invariant
    statement: >
      Returns x + 1 when x < MAX.
    kind: safety
    levels: [model, verus, code]
    spec: properties/specs/sample.qnt::inv_ok
    verus: crates/switch-logic/src/lib.rs::next_val
    status: proposed
    gaps: not implemented yet
  - id: sample.already-checked
    title: Already checked invariant
    statement: >
      Always holds.
    kind: safety
    levels: [code]
    status: checked
""",
        )
        _write(
            v2 / "crates" / "switch-logic" / "src" / "lib.rs",
            """verus! {

pub open spec fn is_next(x: u64, r: Option<u64>) -> bool {
    if x < u64::MAX { r == Some((x + 1) as u64) } else { r == None::<u64> }
}

#[verifier::external_body]
pub fn next_val(x: u64) -> (res: Option<u64>)
    ensures
        is_next(x, res),
{
    unimplemented!()
}

}
""",
        )
        _write(
            v2 / "crates" / "switch-logic" / "tests" / "properties.rs",
            """// property: sample.already-checked [code]
#[test]
fn already_checked() {}
""",
        )

        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "phase 1 spec")
        base_sha = _git(repo, "rev-parse", "HEAD")
        return repo, v2, base_sha

    def _finish_phase2(self, v2: Path) -> None:
        _write(
            v2 / "properties" / "catalog" / "sample.yaml",
            """properties:
  - id: sample.ok
    title: Sample invariant
    statement: >
      Returns x + 1 when x < MAX.
    kind: safety
    levels: [model, verus, code]
    spec: properties/specs/sample.qnt::inv_ok
    verus: crates/switch-logic/src/lib.rs::next_val
    status: checked
  - id: sample.already-checked
    title: Already checked invariant
    statement: >
      Always holds.
    kind: safety
    levels: [code]
    status: checked
""",
        )
        _write(
            v2 / "crates" / "switch-logic" / "src" / "lib.rs",
            """verus! {

pub open spec fn is_next(x: u64, r: Option<u64>) -> bool {
    if x < u64::MAX { r == Some((x + 1) as u64) } else { r == None::<u64> }
}

pub fn next_val(x: u64) -> (res: Option<u64>)
    ensures
        is_next(x, res),
{
    x.checked_add(1)
}

}
""",
        )
        _write(
            v2 / "crates" / "switch-logic" / "tests" / "properties.rs",
            """// property: sample.ok [code]
#[test]
fn ok_test() {}

// property: sample.already-checked [code]
#[test]
fn already_checked() {}
""",
        )

    def test_phase1_valid_and_missing_mutant(self) -> None:
        _, v2, _ = self._init_repo()
        self.assertEqual(gate.validate_spec_phase(v2), [])

        _write(
            v2 / "properties" / "specs" / "manifest.json",
            json.dumps(
                {
                    "version": 1,
                    "configs_file": "configs.qnt",
                    "checks": [
                        {
                            "module": "sample_check",
                            "spec_file": "sample.qnt",
                            "invariants": ["inv_ok"],
                            "temporal": [],
                        }
                    ],
                    "mutants": [],
                }
            ),
        )
        errors = gate.validate_spec_phase(v2)
        self.assertTrue(any("no mutant" in err for err in errors), errors)

        _write(
            v2 / "properties" / "catalog" / "sample.yaml",
            """properties:
  - id: sample.missing
    title: Missing spec ref
    statement: >
      Missing.
    kind: safety
    levels: [model]
    status: proposed
""",
        )
        errors = gate.validate_spec_phase(v2)
        self.assertTrue(any("without 'spec' field" in err for err in errors), errors)

    def test_phase2_allowed_transition_passes(self) -> None:
        _, v2, base_sha = self._init_repo()
        self._finish_phase2(v2)
        errors, escalations = gate.check_freeze(base_sha, v2)
        self.assertEqual(errors, [])
        self.assertEqual(escalations, [])

    def test_phase2_catalog_mutations_rejected(self) -> None:
        _, v2, base_sha = self._init_repo()
        self._finish_phase2(v2)

        _write(
            v2 / "properties" / "catalog" / "sample.yaml",
            """properties:
  - id: sample.ok
    title: Sample invariant
    statement: >
      Returns x + 1 when x < MAX.
    kind: safety
    levels: [model, verus, code]
    spec: properties/specs/sample.qnt::inv_ok
    verus: crates/switch-logic/src/lib.rs::next_val
    status: checked
  - id: sample.already-checked
    title: Already checked invariant
    statement: >
      Always holds.
    kind: safety
    levels: [code]
    status: proposed
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("invalid status transition" in err for err in errors), errors)

        _write(
            v2 / "properties" / "catalog" / "sample.yaml",
            """properties:
  - id: sample.ok
    title: Sample invariant
    statement: >
      Weakened statement.
    kind: safety
    levels: [model, verus, code]
    spec: properties/specs/sample.qnt::inv_ok
    verus: crates/switch-logic/src/lib.rs::next_val
    status: checked
  - id: sample.already-checked
    title: Already checked invariant
    statement: >
      Always holds.
    kind: safety
    levels: [code]
    status: checked
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("changed beyond allowed" in err for err in errors), errors)

        _write(
            v2 / "properties" / "catalog" / "sample.yaml",
            """properties:
  - id: sample.ok
    title: Sample invariant
    statement: >
      Returns x + 1 when x < MAX.
    kind: safety
    levels: [model, verus, code]
    spec: properties/specs/sample.qnt::inv_ok
    verus: crates/switch-logic/src/lib.rs::next_val
    status: checked
    gaps: still missing
  - id: sample.already-checked
    title: Already checked invariant
    statement: >
      Always holds.
    kind: safety
    levels: [code]
    status: checked
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("still has 'gaps'" in err for err in errors), errors)

    def test_phase2_frozen_specs_runner_and_ci_escalation(self) -> None:
        repo, v2, base_sha = self._init_repo()
        self._finish_phase2(v2)

        _write(v2 / "properties" / "specs" / "sample.qnt", "module sample {}\n")
        _write(
            v2 / "properties" / "specs" / "manifest.json",
            '{"version": 1, "configs_file": "configs.qnt", "checks": [], "mutants": []}\n',
        )
        _write(v2 / "properties" / "specs" / "run.py", "# tampered\n")
        _write(v2 / "properties" / "divergences.yaml", "divergences: [temp]\n")
        _write(v2 / "properties" / "contracts" / "vector.json", '{"tampered": true}\n')
        _write(v2 / "justfile", "default:\n    false\n")
        _write(repo / ".github" / "workflows" / "v2-ci.yml", "name: modified\n")

        errors, escalations = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("sample.qnt" in err for err in errors), errors)
        self.assertTrue(any("specs/manifest.json" in err for err in errors), errors)
        self.assertTrue(any("Quint runner modified" in err for err in errors), errors)
        self.assertTrue(any("divergences.yaml" in err for err in errors), errors)
        self.assertTrue(any("vector.json" in err for err in errors), errors)
        self.assertTrue(any("divergences.yaml" in note for note in escalations), escalations)
        self.assertTrue(any("run.py" in note for note in escalations), escalations)
        self.assertTrue(any("justfile" in note for note in escalations), escalations)
        self.assertTrue(any("v2-ci.yml" in note for note in escalations), escalations)

    def test_phase2_verus_mutations_and_bypass_forms_rejected(self) -> None:
        _, v2, base_sha = self._init_repo()
        self._finish_phase2(v2)

        # Weakening ensures
        _write(
            v2 / "crates" / "switch-logic" / "src" / "lib.rs",
            """verus! {
pub open spec fn is_next(x: u64, r: Option<u64>) -> bool {
    if x < u64::MAX { r == Some((x + 1) as u64) } else { r == None::<u64> }
}
pub fn next_val(x: u64) -> (res: Option<u64>)
    ensures
        true,
{
    x.checked_add(1)
}
}
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("pub fn contract 'next_val' modified" in err for err in errors), errors)

        # Modifying spec fn
        _write(
            v2 / "crates" / "switch-logic" / "src" / "lib.rs",
            """verus! {
pub open spec fn is_next(x: u64, r: Option<u64>) -> bool { true }
pub fn next_val(x: u64) -> (res: Option<u64>)
    ensures
        is_next(x, res),
{
    x.checked_add(1)
}
}
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("spec fn 'is_next' modified" in err for err in errors), errors)

        # Each Verus bypass form must be caught individually.
        bypass_cases = [
            ("#[verifier::external_body]", "#[verifier::external_body]\nfn helper() {}"),
            ("#[verifier(external_body)]", "#[verifier(external_body)]\nfn helper() {}"),
            ("#[verifier::external]", "#[verifier::external]\nfn helper() {}"),
            ("#[verifier(external)]", "#[verifier(external)]\nfn helper() {}"),
            (
                "#[verifier::external_fn_specification]",
                "#[verifier::external_fn_specification]\nfn helper() {}",
            ),
            (
                "#[verifier(external_fn_specification)]",
                "#[verifier(external_fn_specification)]\nfn helper() {}",
            ),
            (
                "#[verifier::assume_specification]",
                "#[verifier::assume_specification]\nfn helper() {}",
            ),
            (
                "assume_specification[...]",
                "pub assume_specification[ core::option::Option::<u64>::unwrap ](o: Option<u64>) -> u64;",
            ),
            ("admit()", "fn helper() { proof { admit(); } }"),
            ("assume()", "fn helper() { proof { assume(false); } }"),
        ]
        for label, snippet in bypass_cases:
            with self.subTest(bypass=label):
                _write(
                    v2 / "crates" / "switch-logic" / "src" / "lib.rs",
                    f"""verus! {{
pub open spec fn is_next(x: u64, r: Option<u64>) -> bool {{
    if x < u64::MAX {{ r == Some((x + 1) as u64) }} else {{ r == None::<u64> }}
}}
pub fn next_val(x: u64) -> (res: Option<u64>)
    ensures
        is_next(x, res),
{{
    x.checked_add(1)
}}
{snippet}
}}
""",
                )
                errors, _ = gate.check_freeze(base_sha, v2)
                self.assertTrue(
                    any(label in err for err in errors),
                    f"Expected '{label}' error, got {errors}",
                )

    def test_phase2_missing_ignored_cfg_and_src_checker_rejected(self) -> None:
        _, v2, base_sha = self._init_repo()
        self._finish_phase2(v2)

        # Ignored test
        _write(
            v2 / "crates" / "switch-logic" / "tests" / "properties.rs",
            """// property: sample.ok [code]
#[test]
#[ignore = "later"]
fn ok_test() {}

// property: sample.already-checked [code]
#[test]
fn already_checked() {}
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("must not be marked #[ignore]" in err for err in errors), errors)
        self.assertTrue(any("Missing checker" in err for err in errors), errors)

        # #[cfg(any())] gating & unknown attribute
        _write(
            v2 / "crates" / "switch-logic" / "tests" / "properties.rs",
            """// property: sample.ok [code]
#[test]
#[cfg(any())]
fn ok_test() {}

// property: sample.already-checked [code]
#[test]
#[custom_skip]
fn already_checked() {}
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("must not be gated by #[cfg(...)]" in err for err in errors), errors)
        self.assertTrue(any("unsupported attribute" in err for err in errors), errors)

        # Inline property test inside src/
        _write(
            v2 / "crates" / "switch-logic" / "tests" / "properties.rs",
            """// property: sample.ok [code]
#[test]
fn ok_test() {}

// property: sample.already-checked [code]
#[test]
fn already_checked() {}
""",
        )
        _write(
            v2 / "crates" / "switch-logic" / "src" / "extra.rs",
            """#[cfg(test)]
mod tests {
    // property: sample.ok [code]
    #[test]
    fn inline_test() {}
}
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("must live under tests/, not src/" in err for err in errors), errors)
        (v2 / "crates" / "switch-logic" / "src" / "extra.rs").unlink()

    def test_phase2_unknown_id_and_undeclared_level_rejected(self) -> None:
        _, v2, base_sha = self._init_repo()
        self._finish_phase2(v2)

        _write(
            v2 / "crates" / "switch-logic" / "tests" / "properties.rs",
            """// property: sample.ok [code]
#[test]
fn ok_test() {}

// property: sample.already-checked [code]
#[test]
fn already_checked() {}

// property: sample.does-not-exist [code]
#[test]
fn unknown_id() {}

// property: sample.already-checked [sim]
#[test]
fn undeclared_level() {}
""",
        )
        errors, _ = gate.check_freeze(base_sha, v2)
        self.assertTrue(any("unknown catalog ID 'sample.does-not-exist'" in err for err in errors), errors)
        self.assertTrue(any("not listed in catalog levels" in err for err in errors), errors)


if __name__ == "__main__":
    unittest.main()
