#!/usr/bin/env python3
"""Render the switch chart's optional S3 skill storage settings, and check each refusal.

Checks the promises `deploy/remote/helm/switch/values.yaml` makes about
`switchCore.skills.storage`:
- Default (`mode: database`, no S3 settings) emits no `SKILL_*` or `AWS_*` env vars.
- `mode: s3` (and mixed-mode `mode: database` with `s3.bucket`) wires `SKILL_STORAGE`
  and `SKILL_S3_*`, and `s3.credentialsSecret` wires `AWS_*` via `secretKeyRef`.
- Bad combinations fail the render instead of a pod: `mode: s3` without a bucket,
  invalid `mode`, bad `s3.prefix`, invalid `s3.addressingStyle`, and
  `s3.credentialsSecret` combined with an IRSA annotation on `switchCore.serviceAccount`.

Needs `helm` on PATH and PyYAML. Run from the repo root:

    python3 scripts/check_chart_skill_storage.py
"""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

CHART = "deploy/remote/helm/switch"
BASE = "deploy/remote/helm/render-check-values.yaml"
CONFIG_PY = Path("core/switch_core/config.py")
RELEASE = "rel"


def render(
    settings: list[str],
    *,
    values_files: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", RELEASE, CHART, "-f", BASE]
    for values_file in values_files or []:
        args += ["-f", values_file]
    for setting in settings:
        args += ["--set", setting]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def core_env_entries(
    settings: list[str],
    *,
    values_files: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    result = render(settings, values_files=values_files)
    if result.returncode != 0:
        raise AssertionError(f"render failed: {result.stderr.strip()}")
    for document in yaml.safe_load_all(result.stdout):
        if not isinstance(document, dict) or document.get("kind") != "Deployment":
            continue
        if not document["metadata"]["name"].endswith("switch-core"):
            continue
        containers: list[dict[str, Any]] = document["spec"]["template"]["spec"][
            "containers"
        ]
        return {entry["name"]: entry for entry in containers[0].get("env", [])}
    raise AssertionError("no switch-core Deployment rendered")


def refused(settings: list[str], reason: str) -> None:
    result = render(settings)
    if result.returncode == 0:
        raise AssertionError(f"rendered, expected a refusal naming {reason!r}")
    if reason not in result.stderr:
        raise AssertionError(f"refused for another reason: {result.stderr.strip()}")


def check_default_emits_no_skill_storage_env() -> None:
    env = core_env_entries([])
    assert "SKILL_STORAGE" not in env, env
    for key in env:
        assert not key.startswith("SKILL_S3_"), env
        assert not key.startswith("AWS_"), env


def check_s3_mode_renders_all_settings() -> None:
    env = core_env_entries(
        [
            "switchCore.skills.storage.mode=s3",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.prefix=prod/skills",
            "switchCore.skills.storage.s3.region=us-east-1",
            "switchCore.skills.storage.s3.endpointUrl=https://s3.example.test",
            "switchCore.skills.storage.s3.addressingStyle=path",
            "switchCore.skills.storage.s3.allowInsecureEndpoint=true",
            "switchCore.skills.storage.s3.kmsKeyId=arn:aws:kms:us-east-1:123456789012:key/example",
            "switchCore.skills.storage.s3.cacheMaxBytes=67108864",
        ]
    )
    assert env["SKILL_STORAGE"]["value"] == "s3", env
    assert env["SKILL_S3_BUCKET"]["value"] == "example-skills-bucket", env
    assert env["SKILL_S3_PREFIX"]["value"] == "prod/skills", env
    assert env["SKILL_S3_REGION"]["value"] == "us-east-1", env
    assert env["SKILL_S3_ENDPOINT_URL"]["value"] == "https://s3.example.test", env
    assert env["SKILL_S3_ADDRESSING_STYLE"]["value"] == "path", env
    assert env["SKILL_S3_ALLOW_INSECURE_ENDPOINT"]["value"] == "true", env
    assert (
        env["SKILL_S3_KMS_KEY_ID"]["value"]
        == "arn:aws:kms:us-east-1:123456789012:key/example"
    ), env
    assert env["SKILL_S3_CACHE_MAX_BYTES"]["value"] == "67108864", env
    assert "AWS_ACCESS_KEY_ID" not in env, env


def _switch_config_fields() -> set[str]:
    tree = ast.parse(CONFIG_PY.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "SwitchConfig":
            return {
                stmt.target.id
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            }
    raise AssertionError(f"SwitchConfig not found in {CONFIG_PY}")


def check_every_emitted_skill_env_is_a_switch_config_field() -> None:
    env = core_env_entries(
        [
            "switchCore.skills.storage.mode=s3",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.prefix=prod/skills",
            "switchCore.skills.storage.s3.region=us-east-1",
            "switchCore.skills.storage.s3.endpointUrl=https://s3.example.test",
            "switchCore.skills.storage.s3.addressingStyle=path",
            "switchCore.skills.storage.s3.allowInsecureEndpoint=true",
            "switchCore.skills.storage.s3.kmsKeyId=alias/example",
            "switchCore.skills.storage.s3.cacheMaxBytes=1048576",
        ]
    )
    fields = _switch_config_fields()
    skill_vars = sorted(k for k in env if k.startswith("SKILL_"))
    unknown = [k for k in skill_vars if k.lower() not in fields]
    assert not unknown, f"Chart emits SKILL_* env vars not in SwitchConfig: {unknown}"


def check_database_mode_with_bucket_for_migration_step() -> None:
    env = core_env_entries(
        [
            "switchCore.skills.storage.mode=database",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.prefix=staging",
        ]
    )
    assert env["SKILL_STORAGE"]["value"] == "database", env
    assert env["SKILL_S3_BUCKET"]["value"] == "example-skills-bucket", env
    assert env["SKILL_S3_PREFIX"]["value"] == "staging", env


def check_credentials_secret_uses_secret_key_ref() -> None:
    env = core_env_entries(
        [
            "switchCore.skills.storage.mode=s3",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.credentialsSecret=skill-s3-creds",
        ]
    )
    assert env["AWS_ACCESS_KEY_ID"]["valueFrom"]["secretKeyRef"] == {
        "name": "skill-s3-creds",
        "key": "AWS_ACCESS_KEY_ID",
    }
    assert env["AWS_SECRET_ACCESS_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "skill-s3-creds",
        "key": "AWS_SECRET_ACCESS_KEY",
    }
    assert env["AWS_SESSION_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "name": "skill-s3-creds",
        "key": "AWS_SESSION_TOKEN",
        "optional": True,
    }


def check_s3_without_bucket_is_refused() -> None:
    refused(
        ["switchCore.skills.storage.mode=s3"],
        "s3.bucket is required",
    )


def check_invalid_mode_is_refused() -> None:
    refused(
        ["switchCore.skills.storage.mode=gcs"],
        'must be "database" or "s3"',
    )


def check_bad_prefixes_are_refused() -> None:
    base = [
        "switchCore.skills.storage.mode=s3",
        "switchCore.skills.storage.s3.bucket=example-skills-bucket",
    ]
    refused([*base, "switchCore.skills.storage.s3.prefix=/leading"], "start with '/'")
    refused([*base, "switchCore.skills.storage.s3.prefix=a//b"], "contain '//'")
    refused([*base, "switchCore.skills.storage.s3.prefix=a/../b"], "contain '..'")
    refused([*base, "switchCore.skills.storage.s3.prefix=bad prefix!"], "contain only")


def check_invalid_addressing_style_is_refused() -> None:
    refused(
        [
            "switchCore.skills.storage.mode=s3",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.addressingStyle=invalid",
        ],
        'must be "auto", "path", or "virtual"',
    )


def check_credentials_secret_with_irsa_annotation_is_refused() -> None:
    refused(
        [
            "switchCore.skills.storage.mode=s3",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.credentialsSecret=skill-s3-creds",
            r"switchCore.serviceAccount.annotations.eks\.amazonaws\.com/role-arn=arn:aws:iam::123456789012:role/example-switch",
        ],
        "static AWS keys override IRSA",
    )


def check_cache_max_bytes_large_yaml_int_from_values_file() -> None:
    """YAML integers >= 1e6 decode as float64 in Helm; -f must still render a plain integer."""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", encoding="utf-8", delete=True
    ) as tmp:
        yaml.safe_dump(
            {
                "switchCore": {
                    "skills": {
                        "storage": {
                            "mode": "s3",
                            "s3": {
                                "bucket": "example-skills-bucket",
                                "cacheMaxBytes": 67108864,
                            },
                        }
                    }
                }
            },
            tmp,
        )
        tmp.flush()
        env = core_env_entries([], values_files=[tmp.name])
    assert env["SKILL_S3_CACHE_MAX_BYTES"]["value"] == "67108864", env

    refused(
        [
            "switchCore.skills.storage.mode=s3",
            "switchCore.skills.storage.s3.bucket=example-skills-bucket",
            "switchCore.skills.storage.s3.cacheMaxBytes=-1",
        ],
        "must be at least 0",
    )


CHECKS = [
    check_default_emits_no_skill_storage_env,
    check_s3_mode_renders_all_settings,
    check_every_emitted_skill_env_is_a_switch_config_field,
    check_database_mode_with_bucket_for_migration_step,
    check_credentials_secret_uses_secret_key_ref,
    check_s3_without_bucket_is_refused,
    check_invalid_mode_is_refused,
    check_bad_prefixes_are_refused,
    check_invalid_addressing_style_is_refused,
    check_credentials_secret_with_irsa_annotation_is_refused,
    check_cache_max_bytes_large_yaml_int_from_values_file,
]


def main() -> int:
    failed = 0
    for check in CHECKS:
        try:
            check()
        except AssertionError as error:
            failed += 1
            print(f"FAIL {check.__name__}: {error}")
        else:
            print(f"ok   {check.__name__}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
