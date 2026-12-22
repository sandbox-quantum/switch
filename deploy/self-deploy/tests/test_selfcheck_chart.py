"""The hourly self-check in the switch-boxes chart: its copy of the script, and what the rendered chart grants it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
CHART = PACKAGE / "charts" / "switch-boxes"
ACCOUNT = "switch-selfcheck"


@pytest.mark.parametrize("name", ["selfcheck.py", "incluster-checks.json"])
def test_the_charts_copy_is_the_packages_own(name: str) -> None:
    assert (CHART / "files" / name).read_bytes() == (
        PACKAGE / "selfcheck" / name
    ).read_bytes(), (
        f"cp deploy/self-deploy/selfcheck/{name} deploy/self-deploy/charts/switch-boxes/files/{name}"
    )


def need_helm() -> str:
    """helm, or a skip on a laptop without it. In CI a missing helm fails: a skip there would hide the chart."""
    helm = shutil.which("helm")
    if helm is None:
        if os.environ.get("CI"):
            pytest.fail("helm isn't installed, and CI must render the chart")
        pytest.skip("helm isn't installed")
    return helm


def render(*extra: str) -> list[dict]:
    if os.environ.get("CI"):
        import yaml
    else:
        yaml = pytest.importorskip("yaml")
    helm = need_helm()
    out = subprocess.run(
        [
            helm,
            "template",
            "t",
            str(CHART),
            "-f",
            str(CHART / "tests" / "values-contract.yaml"),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def selfcheck_rules(docs: list[dict]) -> list[tuple[str | None, dict]]:
    roles = {
        (d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d
        for d in docs
        if d["kind"] in ("Role", "ClusterRole")
    }
    rules = []
    for b in docs:
        if b["kind"] not in ("RoleBinding", "ClusterRoleBinding"):
            continue
        if not any(s.get("name") == ACCOUNT for s in b.get("subjects", [])):
            continue
        ns = b["metadata"].get("namespace")
        role = roles[
            (
                b["roleRef"]["kind"],
                ns if b["roleRef"]["kind"] == "Role" else None,
                b["roleRef"]["name"],
            )
        ]
        rules += [(ns, r) for r in role["rules"]]
    return rules


def test_the_job_may_only_read() -> None:
    rules = selfcheck_rules(render())
    assert rules
    verbs = {v for _ns, r in rules for v in r["verbs"]}
    assert verbs <= {"get", "list"}
    assert not any(
        "*" in r["verbs"] or "*" in r["resources"] or "*" in r["apiGroups"]
        for _ns, r in rules
    )
    assert not any(
        "pods/exec" in r["resources"] or "pods/log" in r["resources"]
        for _ns, r in rules
    )


def test_the_job_reads_no_secret_but_the_four_lists_by_name() -> None:
    secret_rules = [
        (ns, r) for ns, r in selfcheck_rules(render()) if "secrets" in r["resources"]
    ]
    assert secret_rules and all(
        r["verbs"] == ["get"] and ns == "switch-hosted" for ns, r in secret_rules
    )
    names = {n for _ns, r in secret_rules for n in r["resourceNames"]}
    assert names == {
        f"{base}{shard}"
        for base in ("box-map", "pool-map", "box-owners", "box-removals")
        for shard in ["", *(f"-{i}" for i in range(1, 16))]
    }


def test_its_token_is_mounted_into_the_job_alone() -> None:
    docs = render()
    mounting = []
    for d in docs:
        spec = d.get("spec") or {}
        pod = (
            spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec")
            or spec.get("template", {}).get("spec")
            or {}
        )
        for v in pod.get("volumes", []):
            for src in (v.get("projected") or {}).get("sources", []) + [v]:
                if (src.get("secret") or {}).get(
                    "name"
                ) == "switch-boxes-selfcheck" or (src.get("secret") or {}).get(
                    "secretName"
                ) == "switch-boxes-selfcheck":
                    mounting.append((d["kind"], d["metadata"]["name"]))
    assert mounting == [("CronJob", "switch-selfcheck")]


def test_the_job_posts_to_the_workers_address_hourly_one_at_a_time() -> None:
    job = next(
        d
        for d in render("--set", "selfcheck.coreUrl=https://boxes-api.example.com")
        if d["kind"] == "CronJob"
    )
    spec = job["spec"]
    pod = spec["jobTemplate"]["spec"]["template"]["spec"]
    command = pod["containers"][0]["command"]
    assert command[command.index("--post") + 1] == "https://boxes-api.example.com"
    assert command[:4] == ["python3", "-I", "/opt/selfcheck/selfcheck.py", "incluster"]
    assert (
        spec["concurrencyPolicy"] == "Forbid"
        and spec["jobTemplate"]["spec"]["backoffLimit"] == 0
    )
    assert (
        pod["automountServiceAccountToken"] is False
        and pod["serviceAccountName"] == ACCOUNT
    )
    assert pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True


def test_off_renders_nothing_of_it() -> None:
    docs = render("--set", "selfcheck.enabled=false")
    assert not any("selfcheck" in d["metadata"]["name"] for d in docs)


def job_pod(docs: list[dict]) -> dict:
    job = next(
        d
        for d in docs
        if d["kind"] == "CronJob" and d["metadata"]["name"] == "switch-selfcheck"
    )
    return job["spec"]["jobTemplate"]["spec"]["template"]


def mounted_files(docs: list[dict], pod: dict) -> set[str]:
    """Every file path the job's container sees, from its mounts and their volumes' items."""
    spec = pod["spec"]
    volumes = {v["name"]: v for v in spec["volumes"]}
    cm = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ConfigMap"}
    files = set()
    for m in spec["containers"][0]["volumeMounts"]:
        v = volumes[m["name"]]
        root = m["mountPath"].rstrip("/")
        if "configMap" in v:
            files |= {f"{root}/{k}" for k in cm[v["configMap"]["name"]]["data"]}
        for src in (v.get("projected") or {}).get("sources", []):
            for kind in ("secret", "configMap"):
                for item in (src.get(kind) or {}).get("items", []):
                    files.add(f"{root}/{item['path']}")
            if "serviceAccountToken" in src:
                files.add(f"{root}/{src['serviceAccountToken']['path']}")
    return files


def test_every_path_the_job_is_told_about_is_mounted() -> None:
    """Core's CA (TLS for the post and the probe), its token, the script, its list and config, and the API token."""
    docs = render()
    pod = job_pod(docs)
    files = mounted_files(docs, pod)
    container = pod["spec"]["containers"][0]
    named = {e["value"] for e in container["env"] if e["value"].startswith("/")}
    named |= {a for a in container["command"] if a.startswith("/")}
    config = json.loads(
        next(
            d
            for d in docs
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "switch-selfcheck"
        )["data"]["selfcheck.json"]
    )
    named.add(config["boxes"]["core_ca_file"])
    named |= {
        "/opt/selfcheck/incluster-checks.json",
        "/var/run/secrets/kubernetes.io/serviceaccount/token",
        "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
    }
    assert named <= files, sorted(named - files)


def test_the_job_may_reach_dns_and_443_only_and_nothing_reaches_it() -> None:
    docs = render()
    pod = job_pod(docs)
    policies = [
        d
        for d in docs
        if d["kind"] == "NetworkPolicy"
        and d["metadata"]["namespace"] == "switch-hosted"
        and all(
            pod["metadata"]["labels"].get(k) == v
            for k, v in d["spec"]["podSelector"].get("matchLabels", {}).items()
        )
    ]
    assert [p["metadata"]["name"] for p in policies] == ["switch-selfcheck"]
    spec = policies[0]["spec"]
    assert set(spec["policyTypes"]) == {"Ingress", "Egress"} and not spec.get("ingress")
    ports = {
        (p["protocol"], p["port"]) for rule in spec["egress"] for p in rule["ports"]
    }
    assert ports == {("UDP", 53), ("TCP", 53), ("TCP", 443)}
    dns = [r for r in spec["egress"] if any(p["port"] == 53 for p in r["ports"])]
    assert dns and all(r.get("to") for r in dns)  # DNS only to kube-dns


def render_fails(*extra: str) -> str:
    helm = need_helm()
    ran = subprocess.run(
        [
            helm,
            "template",
            "t",
            str(CHART),
            "-f",
            str(CHART / "tests" / "values-contract.yaml"),
            *extra,
        ],
        capture_output=True,
        text=True,
    )
    assert ran.returncode != 0
    return ran.stderr


def test_with_no_workers_address_it_refuses_rather_than_post_to_server_url() -> None:
    assert "never the public server_url" in render_fails("--set", "selfcheck.coreUrl=")


def test_the_post_address_may_not_be_server_urls_host() -> None:
    err = render_fails("--set", "selfcheck.coreUrl=https://switch-core.example.net:443")
    assert "server_url's host" in err


def test_the_workers_address_is_used_when_selfcheck_names_none() -> None:
    schema = json.loads((CHART / "values.schema.json").read_text())
    if "coreUrl" not in schema["properties"]["workers"]["properties"]:
        pytest.skip(
            "workers.coreUrl comes with the boxes chart's split of the box and workers addresses"
        )
    docs = render(
        "--set",
        "selfcheck.coreUrl=",
        "--set-json",
        'workers={"coreUrl": "https://boxes-api.example.net"}',
    )
    command = job_pod(docs)["spec"]["containers"][0]["command"]
    assert command[command.index("--post") + 1] == "https://boxes-api.example.net"


def test_the_only_policy_in_the_hosted_namespace_selects_the_job_alone() -> None:
    """The operator, workers, reaper and remover share switch-hosted with no policy of their own: a policy there that
    selected them (an empty selector) would cut their traffic."""
    hosted = [
        d
        for d in render()
        if d["kind"] == "NetworkPolicy"
        and d["metadata"]["namespace"] == "switch-hosted"
    ]
    assert [d["spec"]["podSelector"] for d in hosted] == [
        {"matchLabels": {"app": "switch-selfcheck"}}
    ]
