"""The hourly self-check in the switch-boxes chart: its copy of the script, and what the rendered chart grants it."""

from __future__ import annotations

import importlib.util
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


def test_with_no_workers_address_it_refuses() -> None:
    """No selfcheck.coreUrl and no server_url: refused (by the workers' own requirement first, or the job's)."""
    err = render_fails("--set", "selfcheck.coreUrl=", "--set", "server_url=")
    assert (
        "server_url is required" in err
        or "never the boxes' public box.serverUrl" in err
    )


def test_the_post_address_may_not_be_the_boxes_public_host() -> None:
    err = render_fails("--set", "selfcheck.coreUrl=https://switch-core.example.net:443")
    assert "box.serverUrl's host" in err


def test_the_workers_address_is_used_when_selfcheck_names_none() -> None:
    """With no selfcheck.coreUrl, the job posts to server_url: the workers' internal (boxes-api) address."""
    docs = render("--set", "selfcheck.coreUrl=")
    command = job_pod(docs)["spec"]["containers"][0]["command"]
    assert command[command.index("--post") + 1] == "https://boxes-api.example.net"


def test_boxes_enrol_at_the_public_host_and_workers_and_gate_stay_on_boxes_api() -> (
    None
):
    """The box URL split (switch-boxes v4.9): the operator's config and squid's Core host name the public
    box.serverUrl, never boxes-api; the workers post to server_url (boxes-api); the node gate stays on boxes-api."""
    docs = render("--set", "nodeGate.enabled=true")

    def named(kind: str, name: str) -> dict:
        return next(
            d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name
        )

    config = json.loads(
        named("ConfigMap", "switch-box-operator")["data"]["config.json"]
    )
    assert config["server_url"] == "https://switch-core.example.net"
    assert config["server_host"] == "switch-core.example.net"
    squid = named("ConfigMap", "squid-base")["data"]["squid.conf"]
    assert "acl switch_core dstdomain switch-core.example.net" in squid
    assert "boxes-api" not in squid
    gate = json.loads(named("ConfigMap", "switch-node-gate")["data"]["config.json"])
    assert gate["server_host"] == "boxes-api.example.net"
    container = named("Deployment", "switch-hosted-controller")["spec"]["template"][
        "spec"
    ]["containers"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["SWITCH_HOSTED_WORKERS_CORE_URL"] == "https://boxes-api.example.net"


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


def test_the_operator_names_the_box_image_by_its_release() -> None:
    """The operator's `releases` maps the box image to the release's name, which Core shows as the box version."""
    docs = render()
    operator = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "switch-box-operator"
    )
    config = json.loads(operator["data"]["config.json"])
    assert config["releases"] == {config["image"]: "2027.01.0"}


def test_an_existing_storage_class_keeps_its_own_parameters() -> None:
    """A StorageClass's parameters are immutable: the template keeps an existing class's own KMS key (Helm's lookup,
    which `helm template` can't see, so this pins the template's rule as text), and a new one takes the values'."""
    text = (CHART / "templates" / "cluster.yaml").read_text()
    assert (
        'lookup "storage.k8s.io/v1" "StorageClass" "" .Values.operator.storage_class'
        in text
    )
    assert '$kms = index ($existing.parameters | default dict) "kmsKeyId"' in text
    key = (
        "arn:aws:kms:xx-example-1:000000000000:key/00000000-0000-4000-8000-000000000000"
    )
    docs = render("--set", f"storageClass.kmsKeyId={key}")
    gp3 = next(d for d in docs if d["kind"] == "StorageClass")
    assert gp3["parameters"]["kmsKeyId"] == key


def boxes_values_script():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(
        "boxes_values", CHART / "tools" / "values_from_terraform.py"
    )
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def terraform_outputs(**extra: object) -> dict:
    d = "example"
    names = {
        n: f"switch/{d}/shared/{n}"
        for n in (
            "controller-token",
            "provisioner-token",
            "reaper-token",
            "remover-token",
            "selfcheck-token",
        )
    }
    raw = {
        "box_node_selector": {"switch.dev/pool": "agents"},
        "box_node_toleration": {
            "key": "switch.dev/pool",
            "value": "agents",
            "effect": "NoSchedule",
        },
        "boxes_api_host": "boxes-api.switch.example.com",
        "server_url": "https://switch.example.com",
        "secret_names": {f"shared/{k}": v for k, v in names.items()},
        "region": "us-east-2",
        "boxes_cluster_name": f"switch-{d}-boxes",
        "internal_alb_subnet_cidrs": ["10.40.1.0/24", "10.40.2.0/24"],
        "box_zones": ["us-east-2a"],
        "squid_cluster_ip": "172.20.0.10",
        **extra,
    }
    return {
        k: {"value": v} for k, v in raw.items()
    }  # as `terraform output -json` writes them


def release_and_images() -> tuple[dict, dict]:
    digest = "@sha256:" + "a" * 64
    release = {
        k: f"ghcr.io/example/{k}{digest}"
        for k in ("controller", "box", "squid", "core", "gateway")
    }
    # The values script refuses a release.json without its release name (3c6917c9c0).
    release["release"] = "2027.01.0"
    images = {
        k: f"registry.example.com/switch-example/{k}{digest}"
        for k in ("controller", "box", "squid", "pause")
    }
    return release, images


def test_the_values_script_holds_the_jobs_traffic_to_the_vpcs_ranges() -> None:
    script = boxes_values_script()
    release, images = release_and_images()
    ca = "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n"
    out = script.values(
        terraform_outputs(private_subnet_cidrs=["10.40.64.0/19", "10.40.96.0/19"]),
        release,
        images,
        ca,
    )
    assert out["selfcheck"]["enabled"] is True
    assert out["selfcheck"]["egressCidrs"] == [
        "10.40.64.0/19",
        "10.40.96.0/19",
        "10.40.1.0/24",
        "10.40.2.0/24",
    ]
    with pytest.raises(script.Refused, match="private_subnet_cidrs"):
        script.values(terraform_outputs(), release, images, ca)


def test_the_jobs_443_goes_only_to_the_vpcs_ranges() -> None:
    """Security's must-fix: no egress rule reaches everywhere (`to: []` or no `to`), and 443 goes to the given ranges."""
    docs = render()
    policy = next(
        d
        for d in docs
        if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "switch-selfcheck"
    )
    for rule in policy["spec"]["egress"]:
        assert rule.get("to"), rule
    web = [
        r for r in policy["spec"]["egress"] if any(p["port"] == 443 for p in r["ports"])
    ]
    assert len(web) == 1
    cidrs = [t["ipBlock"]["cidr"] for t in web[0]["to"]]
    assert cidrs and all(not c.startswith("0.0.0.0") for c in cidrs)
    assert all(
        set(t) == {"ipBlock"} and "except" not in t["ipBlock"] for t in web[0]["to"]
    )


@pytest.mark.parametrize(
    ("cidrs", "words"),
    [
        ("[]", "selfcheck.egressCidrs is empty"),
        ('["0.0.0.0/0"]', "isn't a private range"),
        ('["8.8.8.0/24"]', "isn't a private range"),
    ],
)
def test_the_chart_refuses_a_public_or_missing_range(cidrs: str, words: str) -> None:
    assert words in render_fails("--set-json", f"selfcheck.egressCidrs={cidrs}")


def test_the_job_can_read_the_autoscaler_under_its_charts_own_name() -> None:
    rules = [
        r
        for ns, r in selfcheck_rules(render())
        if ns == "kube-system" and "deployments" in r["resources"]
    ]
    assert {n for r in rules for n in r["resourceNames"]} == {
        "cluster-autoscaler",
        "cluster-autoscaler-aws-cluster-autoscaler",
    }
