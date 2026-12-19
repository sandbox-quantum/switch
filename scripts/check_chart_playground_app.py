#!/usr/bin/env python3
"""Render the switch chart's playground, and check the app record it installs.

With `playground.enabled` switch-core's serving container gets `SWITCH_APPS`
holding the playground's app record: `files/playground-app.json` (a copy of
`playground/app.json`, since the chart cannot read files outside itself, so
this holds the two equal), its address set to the playground's public origin
plus `/playground/`, and `settings.designerAgent` to `playground.designerAgent`.
Without a designer agent the render is refused. Standalone
(`playground.standalone.enabled`), it is served by a Deployment of its own on
its own address, which the app's address and the store's framer follow, and
the gateway and switch-core serve no /playground/. Off, no app is declared.

Needs `helm` on PATH and PyYAML. Run from the repo root:

    python3 scripts/check_chart_playground_app.py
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
MANIFEST = Path("playground/app.json")
COPY = Path(CHART) / "files/playground-app.json"

PLAYGROUND = [
    "playground.enabled=true",
    "playground.designerAgent=maker",
    "playground.publicUrl=https://switch.example.com",
    "designStore.enabled=true",
    "designStore.ingress.enabled=true",
    "designStore.ingress.host=designs.example.com",
]


def render(settings: list[str]) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", "rel", CHART, "-f", BASE]
    for setting in settings:
        args += ["--set", setting]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def serving_env(settings: list[str]) -> dict[str, Any]:
    result = render(settings)
    if result.returncode != 0:
        raise AssertionError(f"render failed: {result.stderr.strip()}")
    for document in yaml.safe_load_all(result.stdout):
        if (
            isinstance(document, dict)
            and document.get("kind") == "Deployment"
            and document["metadata"]["name"].endswith("-switch-core")
        ):
            container = document["spec"]["template"]["spec"]["containers"][0]
            return {
                entry["name"]: entry.get("value") for entry in container.get("env", [])
            }
    raise AssertionError("no switch-core Deployment rendered")


def check_the_copy_matches_the_manifest() -> None:
    assert json.loads(COPY.read_text()) == json.loads(MANIFEST.read_text()), (
        f"{COPY} differs from {MANIFEST}: copy it again"
    )


def check_the_app_is_declared() -> None:
    apps = json.loads(serving_env(PLAYGROUND)["SWITCH_APPS"])
    expected = json.loads(MANIFEST.read_text())
    expected["urls"] = ["https://switch.example.com/playground/"]
    expected["settings"] = {**expected.get("settings", {}), "designerAgent": "maker"}
    assert apps == [expected], apps


def check_no_designer_is_refused() -> None:
    result = render([*PLAYGROUND, "playground.designerAgent="])
    assert result.returncode != 0 and "playground.designerAgent" in result.stderr, (
        result.stderr
    )


STANDALONE = [
    *PLAYGROUND[:2],
    "playground.standalone.enabled=true",
    "playground.standalone.ingress.enabled=true",
    "playground.standalone.ingress.host=play.example.com",
    *PLAYGROUND[3:],
    "switchCore.serveDashboard=true",
]


def documents(settings: list[str]) -> list[dict[str, Any]]:
    result = render(settings)
    if result.returncode != 0:
        raise AssertionError(f"render failed: {result.stderr.strip()}")
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def named(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any] | None:
    for document in docs:
        if document.get("kind") == kind and document["metadata"]["name"] == name:
            return document
    return None


def check_standalone_serves_it_on_its_own_address() -> None:
    docs = documents(STANDALONE)
    apps = json.loads(serving_env(STANDALONE)["SWITCH_APPS"])
    assert apps[0]["urls"] == ["https://play.example.com/playground/"], apps[0]["urls"]
    assert "GATEWAY_APP_UI_DIR" not in serving_env(STANDALONE)

    gateway_conf = named(docs, "ConfigMap", "rel-gateway-nginx")
    assert gateway_conf is not None
    assert "/playground/" not in gateway_conf["data"]["default.conf"]

    conf = named(docs, "ConfigMap", "rel-playground-nginx")
    assert conf is not None
    nginx = conf["data"]["default.conf"]
    assert "location /gateway {" in nginx and "proxy_buffering off;" in nginx
    assert "proxy_set_header Upgrade $http_upgrade;" in nginx
    assert "frame-src https://designs.example.com;" in nginx

    deployment = named(docs, "Deployment", "rel-playground")
    assert deployment is not None
    [container] = deployment["spec"]["template"]["spec"]["containers"]
    assert container["image"].split("/")[-1].startswith("gateway"), container["image"]
    assert named(docs, "Service", "rel-playground") is not None
    ingress = named(docs, "Ingress", "rel-playground")
    assert ingress is not None
    assert ingress["spec"]["rules"][0]["host"] == "play.example.com"

    store = named(docs, "Deployment", "rel-design-store")
    assert store is not None
    env = {
        e["name"]: e.get("value")
        for e in store["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env["DESIGN_STORE_FRAME_ANCESTORS"] == "https://play.example.com", env


def check_off_declares_no_app() -> None:
    assert "SWITCH_APPS" not in serving_env([])


def main() -> int:
    checks = [
        check_the_copy_matches_the_manifest,
        check_the_app_is_declared,
        check_no_designer_is_refused,
        check_standalone_serves_it_on_its_own_address,
        check_off_declares_no_app,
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
