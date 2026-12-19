#!/usr/bin/env python3
"""Render the switch chart's design store, and check how Switch knows it.

With `designStore.enabled` the store is declared to switch-core by its slug
(`designStore.pluginSlug`, default `design-store`): switch-core's serving
container gets `SWITCH_PLUGINS`, naming the store's public origin and the
item type from `design-store/plugin.json` (copied into the chart, which
cannot read files outside itself, so this holds the two equal), and the
secret from the store's Secret in the env var the declaration names. The
store gets `DESIGN_STORE_PLUGIN_SLUG`. The migrating containers get neither:
a pre-upgrade hook may run before the store's Secret exists. A store
registered by hand (`pluginSlug` empty, `pluginId` set) gets its id and no
declaration; neither, or both, fails the render. Off, nothing of it renders.

Needs `helm` on PATH and PyYAML. Run from the repo root:

    python3 scripts/check_chart_design_store.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

CHART = "deploy/remote/helm/switch"
BASE = "deploy/remote/helm/render-check-values.yaml"
RELEASE = "rel"
MANIFEST = Path("design-store/plugin.json")
SECRET_ENV = "SWITCH_PLUGIN_SECRET_DESIGN_STORE"

STORE = [
    "designStore.enabled=true",
    "designStore.ingress.enabled=true",
    "designStore.ingress.host=designs.example.com",
    "playground.publicUrl=https://switch.example.com",
]


def render(settings: list[str]) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", RELEASE, CHART, "-f", BASE]
    for setting in settings:
        args += ["--set", setting]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def documents(settings: list[str]) -> list[dict[str, Any]]:
    result = render(settings)
    if result.returncode != 0:
        raise AssertionError(f"render failed: {result.stderr.strip()}")
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def env_of(container: dict[str, Any]) -> dict[str, Any]:
    return {
        entry["name"]: entry.get("value", entry.get("valueFrom"))
        for entry in container.get("env", [])
    }


def workload(docs: list[dict[str, Any]], kind: str, suffix: str) -> dict[str, Any]:
    for document in docs:
        if document.get("kind") == kind and document["metadata"]["name"].endswith(
            suffix
        ):
            return document["spec"]["template"]["spec"]
    raise AssertionError(f"no {kind} named *{suffix} rendered")


def refused(settings: list[str], reason: str) -> None:
    result = render(settings)
    if result.returncode == 0:
        raise AssertionError(f"rendered, expected a refusal naming {reason!r}")
    if reason not in result.stderr:
        raise AssertionError(f"refused for another reason: {result.stderr.strip()}")


def check_the_store_is_declared_by_its_slug() -> None:
    docs = documents(STORE)
    core = workload(docs, "Deployment", "-switch-core")
    serving = env_of(core["containers"][0])
    manifest = json.loads(MANIFEST.read_text())
    assert json.loads(serving["SWITCH_PLUGINS"]) == [
        {
            "slug": "design-store",
            "name": manifest["name"],
            "baseUrl": "https://designs.example.com",
            "itemTypes": manifest["itemTypes"],
            "secretEnv": SECRET_ENV,
        }
    ], serving["SWITCH_PLUGINS"]
    assert serving[SECRET_ENV] == {
        "secretKeyRef": {"name": "rel-design-store-plugin", "key": "secret"}
    }, serving[SECRET_ENV]
    for container in core["initContainers"]:
        env = env_of(container)
        assert "SWITCH_PLUGINS" not in env and SECRET_ENV not in env, container["name"]
    migrate = workload(docs, "Job", "-migrate")
    assert "SWITCH_PLUGINS" not in env_of(migrate["containers"][0])

    store = env_of(workload(docs, "Deployment", "-design-store")["containers"][0])
    assert store["DESIGN_STORE_PLUGIN_SLUG"] == "design-store", store
    assert "DESIGN_STORE_PLUGIN_ID" not in store, store


def check_another_slug_is_used_on_both_sides() -> None:
    docs = documents([*STORE, "designStore.pluginSlug=designs"])
    serving = env_of(workload(docs, "Deployment", "-switch-core")["containers"][0])
    assert json.loads(serving["SWITCH_PLUGINS"])[0]["slug"] == "designs"
    store = env_of(workload(docs, "Deployment", "-design-store")["containers"][0])
    assert store["DESIGN_STORE_PLUGIN_SLUG"] == "designs", store


def check_a_store_registered_by_hand_is_not_declared() -> None:
    docs = documents([*STORE, "designStore.pluginSlug=", "designStore.pluginId=abc123"])
    serving = env_of(workload(docs, "Deployment", "-switch-core")["containers"][0])
    assert "SWITCH_PLUGINS" not in serving and SECRET_ENV not in serving, serving
    store = env_of(workload(docs, "Deployment", "-design-store")["containers"][0])
    assert store["DESIGN_STORE_PLUGIN_ID"] == "abc123", store
    assert "DESIGN_STORE_PLUGIN_SLUG" not in store, store


def check_both_or_neither_is_refused() -> None:
    refused([*STORE, "designStore.pluginId=abc123"], "Clear one")
    refused([*STORE, "designStore.pluginSlug="], "designStore.pluginSlug (default")


def check_a_bad_slug_is_refused() -> None:
    refused(
        [*STORE, "designStore.pluginSlug=Not_A_Slug"], "designStore.pluginSlug must"
    )


def check_off_declares_nothing() -> None:
    serving = env_of(
        workload(documents([]), "Deployment", "-switch-core")["containers"][0]
    )
    assert "SWITCH_PLUGINS" not in serving and SECRET_ENV not in serving, serving


CHECKS = [
    check_the_store_is_declared_by_its_slug,
    check_another_slug_is_used_on_both_sides,
    check_a_store_registered_by_hand_is_not_declared,
    check_both_or_neither_is_refused,
    check_a_bad_slug_is_refused,
    check_off_declares_nothing,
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
