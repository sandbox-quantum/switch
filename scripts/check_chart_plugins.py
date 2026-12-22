#!/usr/bin/env python3
"""Render the switch chart's plug-ins run elsewhere, and check what it hands
switch-core.

Each entry of `plugins.declared` is a plug-in's manifest, and for one with
items the existing Secret holding its shared secret. switch-core's serving
container gets every manifest in `SWITCH_PLUGINS` (no slug twice),
`secretEnv` set to `SWITCH_PLUGIN_SECRET_<SLUG>` for one
with items, and that env var from the Secret named; the migrating containers
get neither. Without the `plugins` feature flag the render fails. A plug-in
with items and no Secret, one with a Secret and no
items, one setting `secretEnv` itself, and a bad slug fail the render.
`plugins.ingressFrom` is admitted to switch-core's API port, and
`plugins.appsUrl` is handed on as `PLUGIN_APPS_URL` when set.

Needs `helm` on PATH and PyYAML. Run from the repo root:

    python3 scripts/check_chart_plugins.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from typing import Any

import yaml

CHART = "deploy/remote/helm/switch"
BASE = "deploy/remote/helm/render-check-values.yaml"

STORE = {
    "slug": "design-playground",
    "name": "Design playground",
    "items": {
        "baseUrl": "https://designs.example.com",
        "types": [
            {"name": "design", "instructions": "x", "accesses": ["read", "write"]}
        ],
    },
    "screens": {"urls": ["https://play.example.com/playground/"]},
}
NOTES = {"slug": "notes", "name": "Notes"}
PEER = {"podSelector": {"matchLabels": {"app.kubernetes.io/instance": "elsewhere"}}}


def values(declared: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "networkPolicy": {
            "ingressFrom": [{"podSelector": {"matchLabels": {"app": "x"}}}]
        },
        "plugins": {"declared": declared, "ingressFrom": [PEER]},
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


def refused(declared: list[dict[str, Any]], reason: str) -> None:
    result = render(values(declared))
    if result.returncode == 0:
        raise AssertionError(f"rendered, expected a refusal naming {reason!r}")
    if reason not in result.stderr:
        raise AssertionError(f"refused for another reason: {result.stderr.strip()}")


def check_the_plugins_are_declared() -> None:
    spec = core(
        documents(
            values(
                [
                    {"manifest": STORE, "secret": {"name": "dp", "key": "secret"}},
                    {"manifest": NOTES},
                ]
            )
        )
    )
    serving = env_of(spec["containers"][0])
    env = "SWITCH_PLUGIN_SECRET_DESIGN_PLAYGROUND"
    assert json.loads(serving["SWITCH_PLUGINS"]) == [
        {**STORE, "secretEnv": env},
        NOTES,
    ], serving["SWITCH_PLUGINS"]
    assert serving[env] == {"secretKeyRef": {"name": "dp", "key": "secret"}}, serving[
        env
    ]
    for container in spec.get("initContainers", []):
        assert "SWITCH_PLUGINS" not in env_of(container), container["name"]


def check_bad_entries_are_refused() -> None:
    refused([{"manifest": STORE}], "set secret.name and secret.key")
    refused(
        [{"manifest": NOTES, "secret": {"name": "dp", "key": "secret"}}],
        "leave out secret",
    )
    refused(
        [
            {
                "manifest": {**STORE, "secretEnv": "X"},
                "secret": {"name": "dp", "key": "secret"},
            }
        ],
        "leave it out",
    )
    refused([{"manifest": {**NOTES, "slug": "Not_A_Slug"}}], "manifest.slug must")
    refused([{"secret": {"name": "dp", "key": "secret"}}], "needs manifest")
    refused([{"manifest": NOTES}, {"manifest": NOTES}], "declared twice")


def check_they_need_the_flag() -> None:
    off = values([{"manifest": NOTES}])
    off["switchCore"] = {"featureFlags": {"enabled": []}}
    result = render(off)
    assert (
        result.returncode != 0 and "needs the plugins feature flag" in result.stderr
    ), result.stderr


def check_their_pods_reach_the_api() -> None:
    docs = documents(values([{"manifest": NOTES}]))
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


def check_none_declares_nothing() -> None:
    serving = env_of(core(documents({}))["containers"][0])
    assert "SWITCH_PLUGINS" not in serving, serving["SWITCH_PLUGINS"]


def check_the_apps_address_is_passed_when_set() -> None:
    address = "https://apps.example.com"
    set_ = documents({"plugins": {"appsUrl": address}})
    assert env_of(core(set_)["containers"][0])["PLUGIN_APPS_URL"] == address
    unset = env_of(core(documents({}))["containers"][0])
    assert "PLUGIN_APPS_URL" not in unset, unset["PLUGIN_APPS_URL"]


def main() -> int:
    checks = [
        check_the_plugins_are_declared,
        check_bad_entries_are_refused,
        check_they_need_the_flag,
        check_their_pods_reach_the_api,
        check_none_declares_nothing,
        check_the_apps_address_is_passed_when_set,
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
