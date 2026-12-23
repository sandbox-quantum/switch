#!/usr/bin/env python3
"""Render the switch chart's plug-in settings, and check what it hands
switch-core.

`plugins.ingressFrom` is admitted to switch-core's API port, and
`plugins.appsUrl` is handed on as `PLUGIN_APPS_URL` when set, and
`plugins.files.s3` as `PLUGIN_S3_*` when it names a bucket.

Needs `helm` on PATH and PyYAML. Run from the repo root:

    python3 scripts/check_chart_plugins.py
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from typing import Any

import yaml

CHART = "deploy/remote/helm/switch"
BASE = "deploy/remote/helm/render-check-values.yaml"

PEER = {"podSelector": {"matchLabels": {"app.kubernetes.io/instance": "elsewhere"}}}


def values() -> dict[str, Any]:
    return {
        "networkPolicy": {
            "ingressFrom": [{"podSelector": {"matchLabels": {"app": "x"}}}]
        },
        "plugins": {"ingressFrom": [PEER]},
        "switchCore": {"featureFlags": {"enabled": ["plugins"]}},
    }


def render(extra: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as handle:
        yaml.safe_dump(extra, handle)
        handle.flush()
        args = ["helm", "template", "rel", CHART, "-f", BASE, "-f", handle.name]
        return subprocess.run(args, capture_output=True, text=True, check=False)


def documents(extra: dict[str, Any]) -> list[dict[str, Any]]:
    result = render(extra)
    if result.returncode != 0:
        raise AssertionError(f"render failed: {result.stderr.strip()}")
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def core(docs: list[dict[str, Any]]) -> dict[str, Any]:
    for document in docs:
        if document.get("kind") == "Deployment" and document["metadata"][
            "name"
        ].endswith("-switch-core"):
            return document["spec"]["template"]["spec"]
    raise AssertionError("no switch-core Deployment rendered")


def env_of(container: dict[str, Any]) -> dict[str, Any]:
    return {
        entry["name"]: entry.get("value", entry.get("valueFrom"))
        for entry in container.get("env", [])
    }


def check_their_pods_reach_the_api() -> None:
    docs = documents(values())
    for document in docs:
        if document.get("kind") == "NetworkPolicy" and document["metadata"][
            "name"
        ].endswith("-switch-core"):
            rules = [r for r in document["spec"]["ingress"] if r["from"] == [PEER]]
            assert rules and rules[0]["ports"] == [{"protocol": "TCP", "port": 8000}], (
                document["spec"]["ingress"]
            )
            return
    raise AssertionError("no switch-core NetworkPolicy rendered")


def check_the_apps_address_is_passed_when_set() -> None:
    address = "https://apps.example.com"
    set_ = documents({"plugins": {"appsUrl": address}})
    assert env_of(core(set_)["containers"][0])["PLUGIN_APPS_URL"] == address
    unset = env_of(core(documents({}))["containers"][0])
    assert "PLUGIN_APPS_URL" not in unset, unset["PLUGIN_APPS_URL"]


def check_the_files_bucket_is_passed_when_set() -> None:
    s3 = {
        "bucket": "example-apps-bucket",
        "prefix": "prod/apps",
        "region": "us-east-1",
        "kmsKeyId": "example-key",
    }
    env = env_of(core(documents({"plugins": {"files": {"s3": s3}}}))["containers"][0])
    assert env["PLUGIN_S3_BUCKET"] == "example-apps-bucket", env
    assert env["PLUGIN_S3_PREFIX"] == "prod/apps", env
    assert env["PLUGIN_S3_REGION"] == "us-east-1", env
    assert env["PLUGIN_S3_KMS_KEY_ID"] == "example-key", env
    assert "PLUGIN_S3_ENDPOINT_URL" not in env, env
    # Without a bucket nothing else is passed: the rest means nothing alone.
    unset = env_of(
        core(documents({"plugins": {"files": {"s3": {"prefix": "x"}}}}))["containers"][
            0
        ]
    )
    assert not [name for name in unset if name.startswith("PLUGIN_S3_")], unset


def main() -> int:
    checks = [
        check_their_pods_reach_the_api,
        check_the_apps_address_is_passed_when_set,
        check_the_files_bucket_is_passed_when_set,
    ]
    failed = 0
    for check in checks:
        try:
            check()
            print(f"ok   {check.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"FAIL {check.__name__}: {error}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
