"""A pretend AWS account with two healthy Switch clusters, answering the commands the self-check and teardown run.

`World` holds the state; each test breaks one thing and checks the self-check names it. Every command is recorded,
so a test can also prove what was never run (a delete, or anything after a guard stopped).
"""

from __future__ import annotations

import base64
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "selfcheck"))
sys.path.insert(0, str(HERE.parent / "tools"))

import selfcheck  # noqa: E402

ACCOUNT = "000000000000"
OTHER = "000000009999"
REGION = "us-east-2"
NAME = "test-switch"
SECRET_VALUE = "never-printed-secret-value"
NOW = 1_800_000_000.0
DIGEST = "registry.example.com/switch/{}@sha256:" + "a" * 64


def deployment(
    ns: str, name: str, ready: int = 1, replicas: int = 1, labels: dict | None = None
) -> dict:
    return {
        "metadata": {"name": name, "namespace": ns, "labels": labels or {}},
        "spec": {"replicas": replicas},
        "status": {"readyReplicas": ready},
    }


def encoded(values: dict[str, str]) -> dict[str, str]:
    return {k: base64.b64encode(v.encode()).decode() for k, v in values.items()}


@dataclass
class World:
    account: str = ACCOUNT
    arn: str = f"arn:aws:sts::{ACCOUNT}:assumed-role/Admin/session"
    tools_missing: set[str] = field(default_factory=set)
    vcpu_quota: float = 512
    region_status: str = "opt-in-not-required"
    contexts: dict[str, str] = field(
        default_factory=lambda: {
            "switch-server": f"switch-{NAME}-server",
            "switch-boxes": f"switch-{NAME}-boxes",
        }
    )
    context_account: str = ACCOUNT
    deployments: dict[tuple[str, str], dict] = field(default_factory=dict)
    netpol_agent: bool = True
    policies: list[str] = field(
        default_factory=lambda: list(
            selfcheck.DEFAULT_CONFIG["boxes"]["admission_policies"]
        )
    )
    bindings: list[str] = field(
        default_factory=lambda: list(
            selfcheck.DEFAULT_CONFIG["boxes"]["admission_policies"]
        )
    )
    ingresses: list[dict] = field(default_factory=list)
    pool_boxes: int = 2
    person_box: bool = True
    images_pinned: bool = True
    probe_out: str = ""
    probe_code: int = 0
    sts_replicas: list[int] = field(default_factory=lambda: [1])
    tagged: list[str] = field(default_factory=list)
    leftover_volumes: list[list[str]] = field(default_factory=lambda: [[]])
    destroy_actions: list[str] = field(default_factory=lambda: ["delete"])
    eks_clusters: list[str] = field(
        default_factory=lambda: [f"switch-{NAME}-server", f"switch-{NAME}-boxes"]
    )
    access_entries: list[str] = field(default_factory=list)
    storage_class_exists: bool = True
    pvc_bound: bool = True
    pods_ready: bool = True
    spares_waiting: bool = False
    spares_scheduled: bool = True
    starter_restarts: int = 0
    starter_waiting: str | None = None
    proxy_login: bool | None = True
    enrol_answer: str | None = "422 switch"
    #: Seconds since the scaler last nudged the claimed device's pod, and since box-map was last written.
    mine_nudged_ago: float | None = None
    boxmap_written_ago: float | None = None
    #: The person's own (claimed) device's pod status, in place of a Ready one.
    mine_status: dict | None = None
    mine_created: str = "2026-01-01T00:00:00Z"
    addon_netpol: str | None = "true"
    route_tables: list[dict] = field(
        default_factory=lambda: [
            {
                "RouteTableId": "rtb-1",
                "VpcId": "vpc-1",
                "Routes": [
                    {"GatewayId": "local", "DestinationCidrBlock": "10.40.0.0/16"},
                    {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"},
                ],
            }
        ]
    )
    endpoints: list[dict] = field(default_factory=list)
    device_age_s: dict[str, float] = field(
        default_factory=lambda: {"agents-box-k1-mine": 120.0}
    )
    calls: list[list[str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        core = {"app.kubernetes.io/component": "switch-core"}
        self.deployments.update(
            {
                ("switch", "core"): deployment(
                    "switch", "switch-server-switch-core", labels=core
                ),
                ("switch", "gateway"): deployment("switch", "switch-server-gateway"),
                ("switch-hosted", "switch-box-operator"): deployment(
                    "switch-hosted", "switch-box-operator"
                ),
                ("switch-hosted", "switch-hosted-controller"): deployment(
                    "switch-hosted", "switch-hosted-controller"
                ),
                ("switch-hosted", "switch-hosted-reaper"): deployment(
                    "switch-hosted", "switch-hosted-reaper"
                ),
                ("switch-hosted", "switch-hosted-remover"): deployment(
                    "switch-hosted", "switch-hosted-remover"
                ),
                ("egress-lists", "egress-lists"): deployment(
                    "egress-lists", "egress-lists"
                ),
                ("egress-proxy", "squid"): deployment("egress-proxy", "squid"),
                ("kube-system", "cluster-autoscaler"): deployment(
                    "kube-system", "cluster-autoscaler"
                ),
            }
        )
        if not self.probe_out:
            self.probe_out = (
                "\n".join(
                    f"{name} {want}" for name, (want, _) in selfcheck.PROBES.items()
                )
                + "\n"
            )
        self.ingresses = [
            {
                "metadata": {"name": "switch-server", "annotations": {}},
                "spec": {"rules": [{"http": {"paths": [{"path": "/"}]}}]},
            },
            {
                "metadata": {
                    "name": "switch-server-internal",
                    "annotations": {"alb.ingress.kubernetes.io/scheme": "internal"},
                },
                "spec": {
                    "rules": [
                        {
                            "http": {
                                "paths": [{"path": p} for p in selfcheck.HOSTED_PATHS]
                            }
                        }
                    ]
                },
            },
        ]

    # ---- answering commands

    def run(self, argv: list[str]) -> selfcheck.Ran:
        self.calls.append(argv)
        tool = argv[0]
        if tool in self.tools_missing:
            return selfcheck.Ran(127, "", f"{tool}: not installed")
        handler = getattr(self, f"_{tool}", None)
        if handler is None:
            return selfcheck.Ran(1, "", "unknown command")
        return handler(argv)

    @staticmethod
    def ok(value: Any) -> selfcheck.Ran:
        return selfcheck.Ran(
            0, value if isinstance(value, str) else json.dumps(value), ""
        )

    @staticmethod
    def missing() -> selfcheck.Ran:
        return selfcheck.Ran(1, "", "Error from server (NotFound): not found")

    def _terraform(self, argv: list[str]) -> selfcheck.Ran:
        if "version" in argv:
            return self.ok('{"terraform_version": "1.11.2"}')
        if "state" in argv:
            return self.ok(
                "aws_vpc.this\nmodule.server_cluster.aws_eks_cluster.this\naws_db_instance.this\n"
            )
        if "show" in argv:
            return self.ok(
                {
                    "resource_changes": [
                        {"type": "aws_vpc", "change": {"actions": [a]}}
                        for a in self.destroy_actions
                    ]
                }
            )
        return self.ok("")

    def _spare_status(self, i: int) -> dict:
        if self.spares_waiting:
            starter: dict = {
                "name": "starter",
                "restartCount": self.starter_restarts,
                "state": {"waiting": {"reason": self.starter_waiting}}
                if self.starter_waiting
                else {"running": {"startedAt": "2026-12-22T10:00:00Z"}},
            }
            return {
                "phase": "Pending",
                "podIP": f"10.0.0.{i + 10}",
                "conditions": [{"type": "Ready", "status": "False"}],
                "initContainerStatuses": [starter],
                "containerStatuses": [
                    {
                        "name": n,
                        "restartCount": 0,
                        "state": {"waiting": {"reason": "PodInitializing"}},
                    }
                    for n in ("controller", "agents")
                ],
            }
        return {
            "phase": "Running" if self.pods_ready else "Pending",
            "podIP": f"10.0.0.{i + 10}",
            "conditions": [
                {"type": "Ready", "status": "True" if self.pods_ready else "False"}
            ],
        }

    def _helm(self, argv: list[str]) -> selfcheck.Ran:
        if "version" in argv:
            return self.ok("v3.16.1+gabc")
        if "status" in argv:
            return self.ok({"info": {"status": "deployed"}})
        return self.ok("")

    def _cosign(self, argv: list[str]) -> selfcheck.Ran:
        if "version" in argv:
            return self.ok('{"gitVersion": "v2.4.1"}')
        return self.ok("")

    def _aws(self, argv: list[str]) -> selfcheck.Ran:
        cmd = argv[1:3]
        if argv[1] == "--version":
            return self.ok("aws-cli/2.17.0 Python/3.11")
        if cmd == ["sts", "get-caller-identity"]:
            return self.ok({"Account": self.account, "Arn": self.arn})
        if cmd == ["iam", "list-account-aliases"]:
            return self.ok({"AccountAliases": ["test-alias"]})
        if cmd == ["iam", "get-role"]:
            return self.ok({"Role": {"Arn": f"arn:aws:iam::{ACCOUNT}:role/Admin"}})
        if cmd == ["iam", "simulate-principal-policy"]:
            return self.ok(
                {
                    "EvaluationResults": [
                        {"EvalActionName": a, "EvalDecision": "allowed"}
                        for a in selfcheck.DEPLOY_ACTIONS
                    ]
                }
            )
        if cmd == ["iam", "list-roles"]:
            return self.ok([])
        if cmd == ["ec2", "describe-regions"]:
            return self.ok(
                {"Regions": [{"RegionName": REGION, "OptInStatus": self.region_status}]}
            )
        if cmd == ["ec2", "describe-availability-zones"]:
            return self.ok(
                {"AvailabilityZones": [{"ZoneName": f"{REGION}{z}"} for z in "abc"]}
            )
        if cmd == ["ec2", "describe-instance-type-offerings"]:
            return self.ok(
                {"InstanceTypeOfferings": [{"Location": f"{REGION}{z}"} for z in "abc"]}
            )
        if cmd == ["ec2", "describe-instance-types"]:
            itype = argv[argv.index("--instance-types") + 1]
            return self.ok(
                {
                    "InstanceTypes": [
                        {"VCpuInfo": {"DefaultVCpus": 8 if "2xlarge" in itype else 2}}
                    ]
                }
            )
        if cmd == ["service-quotas", "get-service-quota"]:
            code = argv[argv.index("--quota-code") + 1]
            return self.ok(
                {"Quota": {"Value": self.vcpu_quota if code == "L-1216C47A" else 100}}
            )
        if cmd == ["ec2", "describe-instances"]:
            return self.ok([])
        if cmd in (["ec2", "describe-addresses"], ["ec2", "describe-vpcs"]):
            return self.ok({"Addresses": [], "Vpcs": []})
        if cmd == ["eks", "describe-addon"]:
            if self.addon_netpol is None:
                return selfcheck.Ran(1, "", "AccessDenied")
            return self.ok(
                {
                    "addon": {
                        "configurationValues": json.dumps(
                            {"enableNetworkPolicy": self.addon_netpol}
                        )
                    }
                }
            )
        if cmd == ["eks", "list-clusters"]:
            return self.ok({"clusters": self.eks_clusters})
        if cmd == ["eks", "list-access-entries"]:
            cluster = argv[argv.index("--cluster-name") + 1]
            ours = [
                f"arn:aws:iam::{ACCOUNT}:role/Admin",
                f"arn:aws:iam::{ACCOUNT}:role/{cluster}-node",
                f"arn:aws:iam::{ACCOUNT}:role/aws-service-role/eks.amazonaws.com/AWSServiceRoleForAmazonEKS",
            ]
            return self.ok({"accessEntries": ours + self.access_entries})
        if cmd == ["eks", "list-associated-access-policies"]:
            return self.ok(
                {
                    "associatedAccessPolicies": [
                        {
                            "policyArn": "arn:aws:eks::aws:cluster-access-policy/AmazonEKSAdminViewPolicy"
                        }
                    ]
                }
            )
        if cmd == ["ec2", "describe-route-tables"]:
            return self.ok({"RouteTables": self.route_tables})
        if cmd == ["ec2", "describe-vpc-endpoints"]:
            return self.ok({"VpcEndpoints": self.endpoints})
        if cmd == ["s3api", "head-bucket"]:
            return self.ok("")
        if cmd == ["resourcegroupstaggingapi", "get-resources"]:
            if "--resource-type-filters" in argv:
                return self.ok({"ResourceTagMappingList": []})
            return self.ok(
                {"ResourceTagMappingList": [{"ResourceARN": a} for a in self.tagged]}
            )
        if cmd == ["ec2", "describe-volumes"]:
            current = (
                self.leftover_volumes[0]
                if len(self.leftover_volumes) == 1
                else self.leftover_volumes.pop(0)
            )
            return self.ok({"Volumes": [{"VolumeId": v} for v in current]})
        return selfcheck.Ran(1, "", f"unexpected: {' '.join(argv)}")

    def _kubectl(self, argv: list[str]) -> selfcheck.Ran:
        if "version" in argv and "--client" in argv:
            return self.ok('{"clientVersion": {"gitVersion": "v1.31.0"}}')
        if argv[1:3] == ["config", "view"]:
            context = argv[argv.index("--context") + 1]
            if context not in self.contexts:
                return selfcheck.Ran(1, "", "context not found")
            return self.ok(
                {
                    "clusters": [
                        {
                            "name": f"arn:aws:eks:{REGION}:{self.context_account}:cluster/{self.contexts[context]}"
                        }
                    ]
                }
            )
        rest = argv[argv.index("--context") + 2 :]
        ns = rest[rest.index("-n") + 1] if "-n" in rest else None
        if rest[:1] == ["get"] or (ns and rest[2:3] == ["get"]):
            what = rest[rest.index("get") + 1]
            name = (
                rest[rest.index("get") + 2]
                if len(rest) > rest.index("get") + 2
                and not rest[rest.index("get") + 2].startswith("-")
                else None
            )
            return self._get(ns, what, name, rest)
        if "exec" in rest and selfcheck.ENROL_PROBE_PY in rest:
            return (
                self.ok(f"enrol {self.enrol_answer}\n")
                if self.enrol_answer
                else selfcheck.Ran(1, "", "error: unable to upgrade connection")
            )
        if "exec" in rest:
            return selfcheck.Ran(self.probe_code, self.probe_out, "")
        return self.ok("")

    def _get(
        self, ns: str | None, what: str, name: str | None, rest: list[str]
    ) -> selfcheck.Ran:
        if what == "namespace":
            age = self.device_age_s.get(name or "")
            if age is None:
                return self.missing()
            stamp = datetime.fromtimestamp(NOW - age, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            return self.ok({"metadata": {"creationTimestamp": stamp}})
        if what == "--raw":
            return self.ok({"status": "ok"})
        if what == "deployments":
            selector = rest[rest.index("-l") + 1]
            component = selector.split("=", 1)[1]
            key = (ns, "core" if component == "switch-core" else component)
            found = [self.deployments[key]] if key in self.deployments else []
            return self.ok({"items": found})
        if what == "deployment":
            found = self.deployments.get((ns, name))
            return self.ok(found) if found else self.missing()
        if what == "jobs":
            return self.ok(
                {
                    "items": [
                        {
                            "metadata": {"creationTimestamp": "2026-01-01T00:00:00Z"},
                            "status": {"succeeded": 1},
                        }
                    ]
                }
            )
        if what == "ingress":
            return self.ok({"items": self.ingresses})
        if what == "nodes":
            return self.ok(
                {
                    "items": [
                        {
                            "status": {
                                "conditions": [{"type": "Ready", "status": "True"}]
                            }
                        }
                    ]
                }
            )
        if what == "storageclass":
            return self.ok({}) if self.storage_class_exists else self.missing()
        if what == "pvc":
            phase = "Bound" if self.pvc_bound else "Pending"
            return self.ok(
                {
                    "items": [
                        {
                            "metadata": {"namespace": f"agents-box-k1-pool{i}"},
                            "status": {"phase": phase},
                        }
                        for i in range(self.pool_boxes)
                    ]
                }
            )
        if what == "configmap":
            return self.ok(
                {
                    "data": {
                        "config.json": json.dumps(
                            {
                                "storage_class": "gp3",
                                "server_url": "https://boxes-api.switch.example.com",
                            }
                        )
                    }
                }
            )
        if what == "runtimeclass":
            return self.ok({})
        if what == "daemonset":
            containers = [{"name": "aws-node"}]
            if self.netpol_agent:
                containers.append(
                    {
                        "name": "aws-eks-nodeagent",
                        "command": ["/controller", "--enable-network-policy=true"],
                    }
                )
            return self.ok({"spec": {"template": {"spec": {"containers": containers}}}})
        if what == "validatingadmissionpolicies":
            return self.ok(
                {"items": [{"metadata": {"name": p}} for p in self.policies]}
            )
        if what == "validatingadmissionpolicybindings":
            return self.ok(
                {"items": [{"spec": {"policyName": p}} for p in self.bindings]}
            )
        if what == "secrets" and "--no-headers" in rest:
            if self.proxy_login is None:
                return selfcheck.Ran(1, "", "forbidden")
            return self.ok(
                "".join(
                    f"{ns}   switch-proxy-login   Opaque   {1 if self.proxy_login else 0}   3h\n"
                    for ns in [
                        *(f"agents-box-k1-pool{i}" for i in range(self.pool_boxes)),
                        "agents-box-k1-mine",
                    ]
                )
            )
        if what == "secret":
            if name == "pool-map":
                return self.ok(
                    {
                        "data": encoded(
                            {
                                f"pool-{i}": f"agents-box-k1-pool{i}"
                                for i in range(self.pool_boxes)
                            }
                            | {"pool-x": "agents-box-k1-mine"}
                        )
                    }
                )
            if name == "box-map":
                written = (
                    []
                    if self.boxmap_written_ago is None
                    else [
                        {
                            "manager": "switch-box-operator",
                            "time": datetime.fromtimestamp(
                                NOW - self.boxmap_written_ago, tz=UTC
                            ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    ]
                )
                return self.ok(
                    {
                        "metadata": {"managedFields": written},
                        "data": encoded({"machine-1": "agents-box-k1-mine"}),
                    }
                )
            if name == "box-owners":
                return self.ok({"data": encoded({"agents-box-k1-mine": SECRET_VALUE})})
            if name == "box-removals":
                return self.ok({"data": {}})
            return self.missing()
        if what == "statefulsets":
            boxes = [
                {"metadata": {"namespace": f"agents-box-k1-pool{i}"}}
                for i in range(self.pool_boxes)
            ]
            boxes.append(
                {"metadata": {"namespace": "agents-box-k1-mine"}}
            )  # a pool box a person claimed
            return self.ok({"items": boxes})
        if what == "statefulset":
            replicas = (
                self.sts_replicas.pop(0)
                if len(self.sts_replicas) > 1
                else self.sts_replicas[0]
            )
            return self.ok(
                {"spec": {"replicas": replicas}, "status": {"readyReplicas": replicas}}
            )
        if what == "pods":
            if "app=switch-box" in rest:
                pods = [
                    {
                        "metadata": {
                            "name": "box-0",
                            "namespace": f"agents-box-k1-pool{i}",
                        },
                        "spec": {"nodeName": "node-1"} if self.spares_scheduled else {},
                        "status": self._spare_status(i),
                    }
                    for i in range(self.pool_boxes)
                ]
                if self.person_box:
                    pods.append(
                        {
                            "metadata": {
                                "name": "box-0",
                                "namespace": "agents-box-k1-mine",
                                "creationTimestamp": self.mine_created,
                                "annotations": {}
                                if self.mine_nudged_ago is None
                                else {
                                    "switch.dev/nudge": str(
                                        int(NOW - self.mine_nudged_ago)
                                    )
                                },
                            },
                            "status": self.mine_status
                            or {
                                "phase": "Running",
                                "podIP": "10.0.0.5",
                                "conditions": [{"type": "Ready", "status": "True"}],
                            },
                        }
                    )
                return self.ok({"items": pods})
            image = (
                DIGEST.format("core")
                if self.images_pinned
                else "registry.example.com/switch/core:latest"
            )
            return self.ok({"items": [{"spec": {"containers": [{"image": image}]}}]})
        if what == "services":
            return self.ok(
                {
                    "items": [
                        {
                            "metadata": {"name": "lb", "namespace": "switch"},
                            "spec": {"type": "LoadBalancer"},
                        }
                    ]
                }
            )
        return self.missing()


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working folder as AGENT.md leaves it: switch.tfvars, a kubeconfig file and a release.json."""
    (tmp_path / "terraform").mkdir()
    (tmp_path / "terraform" / "switch.tfvars").write_text(
        f'aws_account_id = "{ACCOUNT}"\nadmin_principal_arns = ["arn:aws:iam::{ACCOUNT}:role/Admin"]\nregion = "{REGION}"\ndeployment_name = "{NAME}"\ndomain_name = "switch.example.com"\n'
        "deletion_protection = false\nbox_node_count = { min = 1, desired = 2, max = 10 }\n"
    )
    (tmp_path / "terraform" / "backend.hcl").write_text(
        'bucket = "test-switch-state"\n'
    )
    (tmp_path / "kubeconfig").write_text("apiVersion: v1\n")
    release = {
        k: DIGEST.format(k) for k in ("core", "gateway", "controller", "box", "squid")
    }
    release |= {
        "release": "2027.01.0",
        "signing": {
            "identity": "https://example.com/release",
            "issuer": "https://issuer.example.com",
        },
    }
    (tmp_path / "release.json").write_text(json.dumps(release))
    monkeypatch.setattr(selfcheck, "PACKAGE", tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def settings(package: Path) -> selfcheck.Settings:
    args = type(
        "Args",
        (),
        {
            "tfvars": str(package / "terraform" / "switch.tfvars"),
            "config": str(package / "selfcheck.json"),
            "kubeconfig": str(package / "kubeconfig"),
            "profile": None,
            "terraform_dir": str(package / "terraform"),
        },
    )()
    return selfcheck.load_settings(args)
