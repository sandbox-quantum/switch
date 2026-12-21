#!/usr/bin/env python3
"""Render the switch chart with its Signal daemon off and on, and check it.

The Signal daemon (signal-cli behind its token proxy, for the official Signal
app) is optional in the chart. Off, nothing of it renders and switch-core is
offered no daemon. On, the chart runs one pod of it that is never two (one
replica, Recreate), on a volume an uninstall keeps, unprivileged on a
read-only root and on amd64 nodes, points switch-core at it and admits only
switch-core to it, both by NetworkPolicy and by a token the chart generates or
reads from your Secret. A daemon run elsewhere can be named instead, but not
both, and not half of one. The pre-upgrade migration Job is given no daemon,
since its token Secret may not exist yet when it runs. These are the promises
deploy/remote/helm/switch/README.md makes about `signal.*`; a render that
breaks one fails here, before a cluster finds out.

Needs `helm` on PATH and PyYAML. Run from the repo root:

    python3 scripts/check_chart_signal.py
"""

from __future__ import annotations

import base64
import re
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import yaml

CHART = "deploy/remote/helm/switch"
BASE = "deploy/remote/helm/render-check-values.yaml"
RELEASE = "rel"
ON = ("--set", "signal.enabled=true")
TOKEN = {"name": f"{RELEASE}-signal-token", "key": "token"}


def render(*args: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["helm", "template", RELEASE, CHART, "-f", BASE, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [doc for doc in yaml.safe_load_all(out) if doc]


def render_error(*args: str) -> str:
    result = subprocess.run(
        ["helm", "template", RELEASE, CHART, "-f", BASE, *args],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, f"expected the render to fail: {args}"
    return result.stderr


def signal_objects(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        doc["kind"]: doc
        for doc in docs
        if doc["metadata"].get("labels", {}).get("app.kubernetes.io/component")
        == "signal"
    }


def workload(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def env_entries(container: dict[str, Any]) -> dict[str, Any]:
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}


def core_env(docs: list[dict[str, Any]]) -> dict[str, Any]:
    pod = workload(docs, "Deployment", f"{RELEASE}-switch-core")["spec"]["template"]
    [core] = [c for c in pod["spec"]["containers"] if c["name"] == "switch-core"]
    return env_entries(core)


def signal_env(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return {key: value for key, value in core_env(docs).items() if "SIGNAL" in key}


def test_off_by_default_renders_nothing_and_offers_no_daemon() -> None:
    docs = render()
    assert signal_objects(docs) == {}
    assert signal_env(docs) == {}


def test_on_runs_one_daemon_and_points_switch_core_at_it() -> None:
    docs = render(*ON)
    objects = signal_objects(docs)
    assert set(objects) == {
        "Deployment",
        "Service",
        "PersistentVolumeClaim",
        "NetworkPolicy",
        "Secret",
    }, sorted(objects)

    assert signal_env(docs) == {
        "SIGNAL_DAEMON_URL": f"http://{RELEASE}-signal:8080",
        "SIGNAL_DAEMON_SECRET": {"secretKeyRef": TOKEN},
    }

    deployment = objects["Deployment"]["spec"]
    assert deployment["replicas"] == 1
    assert deployment["strategy"] == {"type": "Recreate"}
    pod = deployment["template"]["spec"]
    [container] = pod["containers"]
    assert container["name"] == "signal"
    assert "initContainers" not in pod
    assert [p["containerPort"] for p in container["ports"]] == [8080]
    assert env_entries(container) == {"SIGNAL_CLI_TOKEN": {"secretKeyRef": TOKEN}}

    service = objects["Service"]
    assert service["metadata"]["name"] == f"{RELEASE}-signal"
    assert service["spec"]["type"] == "ClusterIP"
    assert [p["port"] for p in service["spec"]["ports"]] == [8080]


def test_the_image_is_the_first_party_one_and_lands_on_amd64() -> None:
    pod = signal_objects(render(*ON))["Deployment"]["spec"]["template"]["spec"]
    image = pod["containers"][0]["image"]
    # By tag here, by digest once the release (or CI's placeholder pin) has
    # pinned it: either way, the switch-signal-cli image.
    repository = image.split("@")[0].rsplit(":", 1)[0]
    assert repository.rsplit("/", 1)[-1] == "switch-signal-cli", image
    assert pod["nodeSelector"] == {"kubernetes.io/arch": "amd64"}


def test_the_probes_ask_the_proxy_and_never_need_the_token() -> None:
    container = signal_objects(render(*ON))["Deployment"]["spec"]["template"]["spec"][
        "containers"
    ][0]
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert probe in container, f"no {probe}"
        assert container[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
        assert "httpHeaders" not in container[probe]["httpGet"]
    # /healthz is answered by signal-cli, which listens only once it has
    # loaded every account: liveness waits for the startup probe, which gives
    # that at least five minutes, rather than killing a slow start.
    startup = container["startupProbe"]
    assert startup["periodSeconds"] * startup["failureThreshold"] >= 300, startup
    assert "initialDelaySeconds" not in container["livenessProbe"]


def test_a_slow_daemon_can_be_given_longer_to_start() -> None:
    container = signal_objects(
        render(*ON, "--set", "signal.startupProbe.failureThreshold=240")
    )["Deployment"]["spec"]["template"]["spec"]["containers"][0]
    assert container["startupProbe"]["failureThreshold"] == 240


def test_the_pod_is_unprivileged_and_writes_only_its_volumes() -> None:
    pod = signal_objects(render(*ON))["Deployment"]["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    context = pod["securityContext"]
    assert context["runAsNonRoot"] is True
    assert (context["runAsUser"], context["runAsGroup"], context["fsGroup"]) == (
        10001,
        10001,
        10001,
    )
    assert context["seccompProfile"] == {"type": "RuntimeDefault"}
    container = pod["containers"][0]["securityContext"]
    assert container["readOnlyRootFilesystem"] is True
    assert container["allowPrivilegeEscalation"] is False
    assert container["capabilities"] == {"drop": ["ALL"]}
    mounts = {m["mountPath"]: m["name"] for m in pod["containers"][0]["volumeMounts"]}
    assert mounts == {"/var/lib/signal-cli": "data", "/tmp": "tmp"}
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"] == {
        "claimName": f"{RELEASE}-signal-data"
    }
    assert volumes["tmp"] == {"name": "tmp", "emptyDir": {}}


def test_the_volume_outlives_the_release() -> None:
    pvc = signal_objects(render(*ON))["PersistentVolumeClaim"]
    assert pvc["metadata"]["name"] == f"{RELEASE}-signal-data"
    assert pvc["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "5Gi"
    assert "storageClassName" not in pvc["spec"]

    pvc = signal_objects(
        render(*ON, "--set", "signal.persistence.storageClass=encrypted")
    )["PersistentVolumeClaim"]
    assert pvc["spec"]["storageClassName"] == "encrypted"


def test_velero_leaves_the_volume_out_of_backups() -> None:
    """A backup of the namespace (BACKUP.md, Option 3) would otherwise be a
    second copy of every linked account's keys: the claim is excluded from
    snapshots, and the volume from file-system backup."""
    objects = signal_objects(render(*ON))
    labels = objects["PersistentVolumeClaim"]["metadata"]["labels"]
    assert labels.get("velero.io/exclude-from-backup") == "true", labels
    template = objects["Deployment"]["spec"]["template"]
    mounts = {
        m["mountPath"]: m["name"]
        for m in template["spec"]["containers"][0]["volumeMounts"]
    }
    annotations = template["metadata"].get("annotations", {})
    excluded = annotations.get("backup.velero.io/backup-volumes-excludes", "")
    assert excluded.split(",") == [mounts["/var/lib/signal-cli"]], excluded


def test_only_switch_core_reaches_it() -> None:
    policy = signal_objects(render(*ON))["NetworkPolicy"]["spec"]
    assert policy["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/instance": RELEASE,
        "app.kubernetes.io/component": "signal",
    }
    assert policy["policyTypes"] == ["Ingress"]
    assert policy["ingress"] == [
        {
            "from": [
                {
                    "podSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/instance": RELEASE,
                            "app.kubernetes.io/component": "switch-core",
                        }
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": 8080}],
        }
    ]
    off = render(*ON, "--set", "signal.networkPolicy.enabled=false")
    assert "NetworkPolicy" not in signal_objects(off)


def test_the_chart_generates_a_token_both_sides_read() -> None:
    secret = signal_objects(render(*ON))["Secret"]
    assert secret["metadata"]["name"] == TOKEN["name"]
    assert secret["type"] == "Opaque"
    assert set(secret["data"]) == {"token"}
    # `helm template` can't `lookup`, so this is a fresh value; an install
    # keeps the stored one. Long, random, and what the proxy and switch-core's
    # settings accept either way.
    token = base64.b64decode(secret["data"]["token"]).decode()
    assert len(token) == 48 and re.fullmatch(r"[A-Za-z0-9]+", token), token
    again = signal_objects(render(*ON))["Secret"]["data"]["token"]
    assert base64.b64decode(again).decode() != token


def test_an_existing_token_secret_replaces_the_generated_one() -> None:
    docs = render(
        *ON,
        "--set",
        "signal.token.existingSecret=my-signal-token",
        "--set",
        "signal.token.existingSecretKey=bearer",
    )
    objects = signal_objects(docs)
    assert "Secret" not in objects
    assert not any(
        d["kind"] == "Secret" and "signal" in d["metadata"]["name"] for d in docs
    )
    mine = {"secretKeyRef": {"name": "my-signal-token", "key": "bearer"}}
    container = objects["Deployment"]["spec"]["template"]["spec"]["containers"][0]
    assert env_entries(container) == {"SIGNAL_CLI_TOKEN": mine}
    assert signal_env(docs)["SIGNAL_DAEMON_SECRET"] == mine


def test_the_pre_upgrade_migration_job_gets_no_daemon() -> None:
    docs = render(*ON)
    job = workload(docs, "Job", f"{RELEASE}-migrate")
    assert job["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    [migrate] = job["spec"]["template"]["spec"]["containers"]
    assert not any("SIGNAL" in name for name in env_entries(migrate))
    # The pod's own migrating init container starts after the Secret exists,
    # and loads the same configuration as the server.
    pod = workload(docs, "Deployment", f"{RELEASE}-switch-core")["spec"]["template"]
    [init] = [c for c in pod["spec"]["initContainers"] if c["name"] == "migrate"]
    assert {k: v for k, v in env_entries(init).items() if "SIGNAL" in k} == (
        signal_env(docs)
    )


def test_a_daemon_elsewhere() -> None:
    docs = render(
        "--set",
        "switchCore.signal.daemonUrl=https://signal.example:8443",
        "--set",
        "switchCore.signal.daemonSecret.existingSecret=signal-token",
    )
    assert signal_objects(docs) == {}
    assert signal_env(docs) == {
        "SIGNAL_DAEMON_URL": "https://signal.example:8443",
        "SIGNAL_DAEMON_SECRET": {
            "secretKeyRef": {"name": "signal-token", "key": "token"}
        },
    }


def test_refuses_contradictions() -> None:
    for elsewhere in (
        "switchCore.signal.daemonUrl=https://signal.example:8443",
        "switchCore.signal.daemonSecret.existingSecret=signal-token",
    ):
        assert "Clear one of them" in render_error(*ON, "--set", elsewhere)
    assert "no daemon to send the token to" in render_error(
        "--set", "switchCore.signal.daemonSecret.existingSecret=signal-token"
    )
    assert "Name the Secret holding it" in render_error(
        "--set", "switchCore.signal.daemonUrl=https://signal.example:8443"
    )


TESTS: list[Callable[[], None]] = [
    test_off_by_default_renders_nothing_and_offers_no_daemon,
    test_on_runs_one_daemon_and_points_switch_core_at_it,
    test_the_image_is_the_first_party_one_and_lands_on_amd64,
    test_the_probes_ask_the_proxy_and_never_need_the_token,
    test_a_slow_daemon_can_be_given_longer_to_start,
    test_the_pod_is_unprivileged_and_writes_only_its_volumes,
    test_the_volume_outlives_the_release,
    test_velero_leaves_the_volume_out_of_backups,
    test_only_switch_core_reaches_it,
    test_the_chart_generates_a_token_both_sides_read,
    test_an_existing_token_secret_replaces_the_generated_one,
    test_the_pre_upgrade_migration_job_gets_no_daemon,
    test_a_daemon_elsewhere,
    test_refuses_contradictions,
]


def main() -> int:
    failed = 0
    for test in TESTS:
        try:
            test()
        except (AssertionError, subprocess.CalledProcessError, StopIteration) as exc:
            failed += 1
            detail = (
                exc.stderr if isinstance(exc, subprocess.CalledProcessError) else exc
            )
            print(f"FAIL {test.__name__}: {detail!r}")
        else:
            print(f"ok   {test.__name__}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
