"""Remove a Switch deployment, and prove nothing billable is left.

Run by a person in their own terminal, never by the agent: it asks the person to type the deployment's name, and
again to approve the destroy plan. In order:

1. The guards: the AWS login is the account in `switch.tfvars`, and each kubeconfig context is this deployment's
   own cluster. Anything else stops it before it reads or changes anything.
2. What carries the deployment's tag, counted by type, and the person types the deployment name to go on.
3. Kubernetes first: the charts are uninstalled and the devices' namespaces, every claim on a disk and every load
   balancer Service and Ingress are deleted, so the cluster's own controllers delete the load balancers and disks
   they made. It waits until AWS shows none left for either cluster, because `terraform destroy` doesn't know them
   and the VPC delete would hang on them.
4. Terraform: a saved destroy plan, shown as counts, then applied only once the person types `yes`. A database
   still protected from deletion stops it, with the one setting to change.
5. What's left: anything still carrying the tag, and anything the clusters made. Keys and secrets AWS holds for
   their waiting period are listed as expected. Anything else fails the run, with the command to remove it: this
   script never deletes an AWS resource itself.

The records bucket (Terraform's state) is kept, on purpose; the last line says how to remove it.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from selfcheck import (
    FAIL,
    PASS,
    WARN,
    Report,
    Runner,
    Settings,
    Stop,
    check_account,
    check_contexts,
    items,
    load_settings,
    run_command,
    show,
)

TAG = "switch:deployment"
#: Waiting for the clusters' load balancers and disks to go: they usually take two to five minutes.
WAIT_S = 900
#: What AWS keeps for its waiting period after a delete, on purpose: listed, never a failure.
PENDING_OK = ("kms:key", "secretsmanager:secret")


def tagged(s: Settings, run: Runner) -> list[str]:
    """Every resource ARN carrying the deployment's tag in its region, and its IAM roles (IAM is global, and the
    tagging API doesn't list roles): those named for the deployment and tagged with it."""
    ran = run(
        s.aws(
            "resourcegroupstaggingapi",
            "get-resources",
            "--tag-filters",
            f"Key={TAG},Values={s.deployment}",
        )
    )
    if ran.code != 0:
        raise Stop(
            "The tagged resources couldn't be listed (tag:GetResources). Nothing was changed."
        )
    arns = [r["ResourceARN"] for r in ran.json().get("ResourceTagMappingList", [])]
    roles = run(
        s.aws(
            "iam",
            "list-roles",
            "--query",
            f"Roles[?starts_with(RoleName, 'switch-{s.deployment}-')].[RoleName,Arn]",
        )
    )
    for name, arn in (roles.json() or []) if roles.code == 0 else []:
        tags = run(s.aws("iam", "list-role-tags", "--role-name", name))
        if tags.code == 0 and any(
            t.get("Key") == TAG and t.get("Value") == s.deployment
            for t in tags.json().get("Tags", [])
        ):
            arns.append(arn)
    return sorted(set(arns))


def kind_of(arn: str) -> str:
    parts = arn.split(":")
    service = parts[2] if len(parts) > 2 else "?"
    resource = parts[5] if len(parts) > 5 else ""
    return f"{service}:{resource.split('/', 1)[0]}"


def cluster_leftovers(s: Settings, run: Runner) -> list[str]:
    """Load balancers and disks the clusters' controllers made for this deployment's clusters, still in AWS."""
    found: list[str] = []
    for cluster in (s.server_cluster, s.boxes_cluster):
        lbs = run(
            s.aws(
                "resourcegroupstaggingapi",
                "get-resources",
                "--resource-type-filters",
                "elasticloadbalancing:loadbalancer",
                "--tag-filters",
                f"Key=elbv2.k8s.aws/cluster,Values={cluster}",
            )
        )
        if lbs.code == 0:
            found += [
                r["ResourceARN"] for r in lbs.json().get("ResourceTagMappingList", [])
            ]
        for key in (f"kubernetes.io/cluster/{cluster}", "KubernetesCluster"):
            filters = (
                [f"Name=tag-key,Values={key}"]
                if key != "KubernetesCluster"
                else [f"Name=tag:KubernetesCluster,Values={cluster}"]
            )
            vols = run(s.aws("ec2", "describe-volumes", "--filters", *filters))
            if vols.code == 0:
                found += [v["VolumeId"] for v in vols.json().get("Volumes", [])]
    return sorted(set(found))


def confirm(ask: Callable[[str], str], prompt: str, expected: str) -> bool:
    return ask(prompt).strip() == expected


def uninstall(s: Settings, run: Runner, report: Report) -> None:
    """Both charts, then what holds an AWS resource: device namespaces, disk claims, load balancer Services and
    Ingresses. Missing is fine (a rerun after a partial teardown)."""
    boxes, server = s.config["boxes"], s.config["server"]
    steps: list[tuple[str, list[str]]] = [
        (
            "uninstall the boxes chart",
            s.helm(
                boxes["context"],
                "uninstall",
                boxes["release"],
                "-n",
                boxes["home"],
                "--wait",
                "--ignore-not-found",
            ),
        ),
        (
            "delete the devices' namespaces",
            s.kubectl(
                boxes["context"],
                "delete",
                "namespace",
                "-l",
                boxes["box_namespace_label"],
                "--wait=true",
                "--timeout=10m",
            ),
        ),
        (
            "uninstall the server chart",
            s.helm(
                server["context"],
                "uninstall",
                server["release"],
                "-n",
                server["namespace"],
                "--wait",
                "--ignore-not-found",
            ),
        ),
    ]
    for context in (boxes["context"], server["context"]):
        steps += [
            (
                f"delete the Ingresses ({context})",
                s.kubectl(
                    context,
                    "delete",
                    "ingress",
                    "--all-namespaces",
                    "--all",
                    "--wait=true",
                    "--timeout=5m",
                ),
            ),
            (
                f"delete the disk claims ({context})",
                s.kubectl(
                    context,
                    "delete",
                    "pvc",
                    "--all-namespaces",
                    "--all",
                    "--wait=true",
                    "--timeout=10m",
                ),
            ),
        ]
        services = (
            items(run, s.kubectl(context, "get", "services", "-A", "-o", "json")) or []
        )
        for svc in services:
            if (svc.get("spec") or {}).get("type") == "LoadBalancer":
                meta = svc["metadata"]
                steps.append(
                    (
                        f"delete the load balancer Service {meta['name']} ({context})",
                        s.kubectl(
                            context,
                            "-n",
                            meta["namespace"],
                            "delete",
                            "service",
                            meta["name"],
                            "--wait=true",
                            "--timeout=5m",
                        ),
                    )
                )
    for name, argv in steps:
        ran = run(argv)
        if ran.code != 0 and "not found" not in (ran.err + ran.out).lower():
            report.add(
                FAIL,
                name,
                "failed",
                (ran.err or ran.out).strip().splitlines()[-1][:200]
                if (ran.err or ran.out).strip()
                else "",
            )
            raise Stop(
                f"Couldn't {name}. Nothing in AWS was destroyed. Fix it and run this again: it carries on."
            )
        report.add(PASS, name, "done")


def wait_for_cluster_leftovers(
    s: Settings,
    run: Runner,
    report: Report,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    deadline = clock() + WAIT_S
    while True:
        left = cluster_leftovers(s, run)
        if not left:
            report.add(PASS, "the clusters' load balancers and disks", "gone")
            return
        if clock() >= deadline:
            report.add(
                FAIL,
                "the clusters' load balancers and disks",
                f"{len(left)} still there after {WAIT_S // 60} min: {', '.join(left[:10])}",
                "Check them in the AWS console (they carry the cluster's tag), then run this again.",
            )
            raise Stop(
                "Load balancers or disks the clusters made are still there, so the network can't be removed yet. Nothing was destroyed."
            )
        sleep(30)


def destroy(
    s: Settings, run: Runner, report: Report, ask: Callable[[str], str]
) -> None:
    tf = ["terraform", f"-chdir={s.terraform_dir}"]
    if s.tfvars.get("deletion_protection", True) is not False:
        raise Stop(
            "The database is protected from deletion. Set `deletion_protection = false` in switch.tfvars, then run"
            " the plan and apply steps once (AGENT.md steps 6 and 7) so AWS lifts it, then run this again."
        )
    tfvars = Path(s.tfvars.get("_path", "switch.tfvars")).name
    planned = run(
        [
            *tf,
            "plan",
            "-destroy",
            f"-var-file={tfvars}",
            "-out=destroy.plan",
            "-input=false",
        ]
    )
    if planned.code != 0:
        raise Stop(
            "terraform couldn't make the destroy plan. Its message says why; nothing was destroyed."
        )
    shown = run([*tf, "show", "-json", "destroy.plan"])
    changes = [
        c
        for c in shown.json().get("resource_changes", [])
        if c.get("change", {}).get("actions") != ["no-op"]
    ]
    deletes = [c for c in changes if c["change"]["actions"] == ["delete"]]
    if len(deletes) != len(changes):
        raise Stop(
            "The destroy plan would do more than delete. Nothing was destroyed: ask us."
        )
    print(f"\nThe destroy plan deletes {len(deletes)} resources:")
    for kind, count in sorted(Counter(c["type"] for c in deletes).items()):
        print(f"  {count:>3}  {kind}")
    if not confirm(ask, "\nType yes to delete them: ", "yes"):
        raise Stop("Not confirmed. Nothing was destroyed.")
    applied = run([*tf, "apply", "-input=false", "destroy.plan"])
    if applied.code != 0:
        report.add(
            FAIL,
            "terraform destroy",
            "stopped part-way",
            "Run this again: it carries on from where it stopped. Never delete Terraform's lock by hand.",
        )
        raise Stop("terraform destroy stopped part-way. Run this again.")
    report.add(PASS, "terraform destroy", f"{len(deletes)} resources deleted")


def leftovers(s: Settings, run: Runner, report: Report) -> None:
    left = tagged(s, run)
    pending = [a for a in left if kind_of(a) in PENDING_OK]
    billable = [a for a in left if kind_of(a) not in PENDING_OK]
    billable += cluster_leftovers(s, run)
    if pending:
        report.add(
            WARN,
            "waiting to be deleted by AWS",
            f"{len(pending)} keys and secrets, in AWS's waiting period (expected; no cost once deleted)",
        )
    if billable:
        report.add(
            FAIL,
            "left behind",
            f"{len(billable)}: {', '.join(billable[:20])}",
            f"Delete each in the AWS console after checking it carries {TAG}={s.deployment}, or ask us.",
        )
    else:
        report.add(
            PASS,
            "left behind",
            f"nothing carries {TAG}={s.deployment}, and the clusters left nothing",
        )


def teardown(
    s: Settings,
    run: Runner,
    ask: Callable[[str], str],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Report:
    report = Report("teardown")
    check_account(s, run, report)
    clusters_left = run(s.aws("eks", "list-clusters")).json().get("clusters", [])
    contexts = [
        (s.config[side]["context"], cluster)
        for side, cluster in (("server", s.server_cluster), ("boxes", s.boxes_cluster))
        if cluster in clusters_left
    ]
    if contexts:
        check_contexts(s, run, report, contexts)
    left = tagged(s, run)
    print(f"\n{len(left)} resources carry {TAG}={s.deployment}:")
    for kind, count in sorted(Counter(kind_of(a) for a in left).items()):
        print(f"  {count:>3}  {kind}")
    if not confirm(
        ask,
        f"\nThis deletes the Switch deployment {s.deployment} and everything above. Type its name to go on: ",
        s.deployment,
    ):
        raise Stop("Not confirmed. Nothing was changed.")
    if contexts:
        uninstall(s, run, report)
        wait_for_cluster_leftovers(s, run, report, clock, sleep)
    destroy(s, run, report, ask)
    leftovers(s, run, report)
    report.add(
        WARN,
        "records bucket",
        "kept on purpose (it holds no secret)",
        f"To remove it too: terraform -chdir={s.terraform_dir}/bootstrap destroy -var aws_account_id=<the account> -var region={s.region} -var deployment_name={s.deployment}",
    )
    return report


def main(
    argv: list[str] | None = None,
    run: Runner = run_command,
    ask: Callable[[str], str] = input,
) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--tfvars", default="terraform/switch.tfvars")
    parser.add_argument("--kubeconfig", default="./kubeconfig")
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent.parent / "selfcheck.json"),
    )
    parser.add_argument("--terraform-dir", default="terraform")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if ask is input and not sys.stdin.isatty():
        sys.stderr.write(
            "STOP  Teardown asks you to type the deployment's name: run it yourself, in a terminal.\n"
        )
        return 2
    try:
        s = load_settings(args)
        s.tfvars["_path"] = args.tfvars
        report = teardown(s, run, ask)
    except Stop as stop:
        sys.stderr.write(f"STOP  {stop}\n")
        return 2
    show(report, args.json)
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
