"""The hourly self-check in the switch-boxes chart: its copy of the script, and what the rendered chart grants it."""

from __future__ import annotations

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


def render(*extra: str) -> list[dict]:
    yaml = pytest.importorskip("yaml")
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm isn't installed")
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
