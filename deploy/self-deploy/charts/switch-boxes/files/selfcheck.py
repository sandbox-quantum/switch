"""The self-deploy package's checks: each one PASS, FAIL or WARN, in plain words.

    selfcheck.py preflight   before anything is built: tools, the AWS login, region, instance types, quotas,
                             permissions and DNS. It changes nothing.
    selfcheck.py status      how far a deploy got, and the next step to run. It changes nothing.
    selfcheck.py all         after both charts are installed: every part of the server and boxes clusters.
    selfcheck.py smoke       from inside a real cloud device: isolation and the web proxy, then sleep and wake.
    selfcheck.py incluster   the hourly job inside the boxes cluster: the boxes checks only, with the job's own
                             read-only account, and `--post` to send the results to Core.

Every command reads `switch.tfvars` (the answers to the questions) and uses only the kubeconfig file the deploy
wrote, never the machine's default one. It stops before reading anything if the AWS login isn't for the account
in `switch.tfvars`, or a kubeconfig context points at another account or cluster.

It runs `aws`, `kubectl`, `helm` and `terraform` read-only, with Python's standard library only, and prints no
secret: it reads which Secrets exist and how many entries a list holds, never a value. `--json` writes the same
results as a report fit to share with support.

Exit code: 0 when nothing FAILed, 1 when something did, 2 when it couldn't start (a guard stopped it, or a file is
missing).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent

PASS, FAIL, WARN, INFO = "PASS", "FAIL", "WARN", "INFO"

#: The tools the deploy runs, with the oldest version that works.
TOOLS: dict[str, tuple[list[str], str, tuple[int, ...]]] = {
    "aws": (["aws", "--version"], r"aws-cli/(\d+)\.(\d+)", (2, 13)),
    "terraform": (
        ["terraform", "version", "-json"],
        r'"terraform_version":\s*"(\d+)\.(\d+)',
        (1, 11),
    ),
    "helm": (["helm", "version", "--short"], r"v(\d+)\.(\d+)", (3, 14)),
    "kubectl": (
        ["kubectl", "version", "--client", "-o", "json"],
        r'"gitVersion":\s*"v(\d+)\.(\d+)',
        (1, 30),
    ),
    "cosign": (
        ["cosign", "version", "--json"],
        r'"gitVersion":\s*"v(\d+)\.(\d+)',
        (2, 2),
    ),
}

#: Service Quotas codes the deploy needs, by what it calls them.
QUOTAS = {
    "vcpu": (
        "ec2",
        "L-1216C47A",
        "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, vCPUs",
    ),
    "eips": ("ec2", "L-0263D0A3", "EC2-VPC Elastic IPs"),
    "vpcs": ("vpc", "L-F678F1CE", "VPCs per Region"),
    "nat": ("vpc", "L-FE5A380F", "NAT gateways per Availability Zone"),
    "eks": ("eks", "L-1194D53C", "Clusters"),
}
STANDARD_FAMILIES = set("acdhimrtz")

#: What the login must be allowed to do, checked by simulation where the account allows it.
DEPLOY_ACTIONS = [
    "ec2:CreateVpc",
    "eks:CreateCluster",
    "eks:CreateNodegroup",
    "rds:CreateDBInstance",
    "iam:CreateRole",
    "iam:PutRolePermissionsBoundary",
    "kms:CreateKey",
    "secretsmanager:CreateSecret",
    "s3:CreateBucket",
    "acm:RequestCertificate",
]

#: The box cluster's three routes: on the internal load balancer only. From the internet they end at the load
#: balancer (a fixed 404, or nothing).
HOSTED_PATHS = (
    "/gateway/hosted-controller",
    "/gateway/hosted-provisioner",
    "/gateway/hosted-network",
)
#: People's own cloud-machine routes: public by design. From the internet Core answers them, asking for a sign-in.
PEOPLES_HOSTED_PATH = "/gateway/hosted-machines"

DIGEST = re.compile(r"^[a-z0-9.\-/:]+@sha256:[0-9a-f]{64}$")
HOSTNAME = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)
IPV4 = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")


class Stop(Exception):
    """A guard stopped the check before it read anything: the words say why and what to do."""


@dataclass
class Result:
    status: str
    name: str
    words: str
    fix: str = ""


@dataclass
class Report:
    command: str
    results: list[Result] = field(default_factory=list)

    def add(self, status: str, name: str, words: str, fix: str = "") -> None:
        self.results.append(Result(status, name, words, fix))

    @property
    def failed(self) -> bool:
        return any(r.status == FAIL for r in self.results)


# ---------------------------------------------------------------- running commands


@dataclass
class Ran:
    code: int
    out: str
    err: str

    def json(self) -> Any:
        return json.loads(self.out)


Runner = Callable[[list[str]], Ran]


def command_env(argv: list[str]) -> dict[str, str]:
    """The environment a command runs with. kubectl never reads the person's kuberc, whose defaults (an output
    format for `get`, say) would change what it fetches and prints."""
    env = dict(os.environ)
    if argv[:1] == ["kubectl"]:
        env["KUBECTL_KUBERC"] = "false"
    return env


def run_command(argv: list[str], timeout: float = 120.0) -> Ran:
    """A command's result. A tool that isn't installed is exit code 127, as a shell gives."""
    if shutil.which(argv[0]) is None:
        return Ran(127, "", f"{argv[0]}: not installed")
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=command_env(argv),
        )
    except subprocess.TimeoutExpired:
        return Ran(124, "", f"{argv[0]}: timed out after {int(timeout)} s")
    return Ran(done.returncode, done.stdout, done.stderr)


# ---------------------------------------------------------------- the deployment's settings


@dataclass(frozen=True)
class Settings:
    """What the checks need, from `switch.tfvars`, `selfcheck.json` and the command line."""

    account_id: str
    region: str
    deployment: str
    domain: str
    profile: str | None
    kubeconfig: Path
    tfvars: dict[str, Any]
    config: dict[str, Any]
    terraform_dir: Path

    @property
    def server_cluster(self) -> str:
        return f"switch-{self.deployment}-server"

    @property
    def boxes_cluster(self) -> str:
        return f"switch-{self.deployment}-boxes"

    def aws(self, *args: str) -> list[str]:
        argv = ["aws", *args, "--region", self.region, "--output", "json"]
        if self.profile:
            argv += ["--profile", self.profile]
        return argv

    def kubectl(self, context: str, *args: str) -> list[str]:
        return [
            "kubectl",
            "--kubeconfig",
            str(self.kubeconfig),
            "--context",
            context,
            *args,
        ]

    def helm(self, context: str, *args: str) -> list[str]:
        return [
            "helm",
            *args,
            "--kubeconfig",
            str(self.kubeconfig),
            "--kube-context",
            context,
        ]


def parse_tfvars(text: str) -> dict[str, Any]:
    """The simple `name = value` lines of a tfvars file: strings, numbers, booleans, lists of strings and one-line
    objects of numbers. Enough for the answers AGENT.md writes; anything else is kept as its text."""
    found: dict[str, Any] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        match = re.fullmatch(r"([a-z_][a-z0-9_]*)\s*=\s*(.+)", line)
        if not match:
            continue
        key, raw = match.group(1), match.group(2).strip()
        if raw.startswith('"') and raw.endswith('"'):
            found[key] = raw[1:-1]
        elif raw in ("true", "false"):
            found[key] = raw == "true"
        elif re.fullmatch(r"-?\d+", raw):
            found[key] = int(raw)
        elif raw.startswith("[") and raw.endswith("]"):
            found[key] = re.findall(r'"([^"]*)"', raw)
        elif raw.startswith("{") and raw.endswith("}"):
            found[key] = {
                k: int(v) for k, v in re.findall(r"([a-z_]+)\s*=\s*(\d+)", raw)
            }
        else:
            found[key] = raw
    return found


DEFAULT_CONFIG: dict[str, Any] = {
    # Where each chart's parts run. They follow the charts' defaults; change only if values-customer.yaml did.
    "server": {
        "context": "switch-server",
        "namespace": "switch",
        "release": "switch-server",
        "deployments": {
            "core": "app.kubernetes.io/component=switch-core",
            "gateway": "app.kubernetes.io/component=gateway",
        },
        "migrations_job": "app.kubernetes.io/component=migrations",
        "core_service": "switch-server-switch-core",
        "core_port": "http",
        "ready_path": "/health/ready",
    },
    "boxes": {
        "context": "switch-boxes",
        "release": "switch-boxes",
        "home": "switch-hosted",
        "deployments": {
            "box operator": ["switch-hosted", "switch-box-operator"],
            "box workers": ["switch-hosted", "switch-hosted-controller"],
            "reaper": ["switch-hosted", "switch-hosted-reaper"],
            "remover": ["switch-hosted", "switch-hosted-remover"],
            "egress lists": ["egress-lists", "egress-lists"],
            "web proxy (squid)": ["egress-proxy", "squid"],
        },
        "lists": ["box-map", "pool-map", "box-owners", "box-removals"],
        "box_node_label": "switch.dev/pool=agents",
        "runtime_class": "gvisor",
        "box_namespace_label": "app.kubernetes.io/managed-by=switch-hosted",
        # The container people's agents run in, with the agents' own proxy login: what the probes must test.
        "box_container": "agents",
        # The switch-boxes chart's safety policies that are always on (the node gate's and the drain's are only
        # there when those are enabled).
        "admission_policies": [
            "switch-gvisor-class-scope",
            "switch-box-namespace-identity",
            "switch-pool-lists-add-only",
            "switch-cleanup-box-namespaces-only",
            "switch-operator-cordon-only",
            "switch-operator-evict-boxes-only",
            "switch-scaler-nudge-only",
            "switch-operator-box-image-only",
        ],
        "autoscaler": ["kube-system", "cluster-autoscaler"],
        # The names the autoscaler's chart gives it without `fullnameOverride` (AGENT.md step 10 sets it): found under
        # one, it's running, but Switch's cluster watch doesn't see it.
        "autoscaler_other_names": ["cluster-autoscaler-aws-cluster-autoscaler"],
        "warm_pool_min": 1,
        "storage_class": "gp3",
        # Core's CA in the box workers' pod, for the enrolment probe.
        "core_ca_file": "/etc/switch-boxes/core-ca.crt",
    },
    "public_health_path": "/health",
    "release_file": "release.json",
    "images_file": "work/images.json",
    # Where the box probes go: an allowed host, a refused one, and an AI provider a box may not call itself.
    "probe": {
        "allowed_host": "registry.npmjs.org",
        "refused_host": "example.com",
        "ai_provider_host": "api.anthropic.com",
    },
}


def merged(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        out[key] = (
            merged(base[key], value)
            if isinstance(value, dict) and isinstance(base.get(key), dict)
            else value
        )
    return out


def load_settings(args: argparse.Namespace) -> Settings:
    tfvars_path = Path(args.tfvars)
    if not tfvars_path.is_file():
        raise Stop(
            f"{tfvars_path} isn't there. Answer the questions first (AGENT.md, step 3)."
        )
    tfvars = parse_tfvars(tfvars_path.read_text())
    for key in ("aws_account_id", "region", "deployment_name", "domain_name"):
        if not tfvars.get(key):
            raise Stop(
                f"{tfvars_path} has no {key}. Answer the questions first (AGENT.md, step 3)."
            )
    if not re.fullmatch(r"\d{12}", str(tfvars["aws_account_id"])):
        raise Stop("aws_account_id in switch.tfvars isn't 12 digits.")
    config = DEFAULT_CONFIG
    config_path = Path(args.config)
    if config_path.is_file():
        config = merged(DEFAULT_CONFIG, json.loads(config_path.read_text()))
    kubeconfig = Path(args.kubeconfig).resolve()
    default = (Path.home() / ".kube" / "config").resolve()
    if kubeconfig == default:
        raise Stop(
            "That's the machine's own kubeconfig. The deploy uses its own file (./kubeconfig) so nothing else on this"
            " machine is touched: pass --kubeconfig ./kubeconfig."
        )
    return Settings(
        account_id=str(tfvars["aws_account_id"]),
        region=str(tfvars["region"]),
        deployment=str(tfvars["deployment_name"]),
        domain=str(tfvars["domain_name"]),
        profile=args.profile,
        kubeconfig=kubeconfig,
        tfvars=tfvars,
        config=config,
        terraform_dir=Path(args.terraform_dir),
    )


# ---------------------------------------------------------------- the guards


def last4(account: str) -> str:
    """How an account is named in output: never all twelve digits."""
    return f"…{account[-4:]}"


def check_account(s: Settings, run: Runner, report: Report) -> dict[str, Any]:
    """The AWS login is for the account in switch.tfvars, or `Stop`. Says which account by alias and last four
    digits only. A long-lived IAM user's keys are refused: the deploy runs on SSO or an assumed role."""
    ran = run(s.aws("sts", "get-caller-identity"))
    if ran.code == 127:
        raise Stop(
            "The AWS CLI isn't installed. Install AWS CLI v2, then run this again."
        )
    if ran.code != 0:
        raise Stop(
            "The AWS login doesn't work (expired, or not logged in). Run `aws sso login`, then run this again."
        )
    who = ran.json()
    account, arn = str(who.get("Account", "")), str(who.get("Arn", ""))
    if account != s.account_id:
        raise Stop(
            f"Account doesn't match: logged in to {last4(account)}, but switch.tfvars says {last4(s.account_id)}."
            " Log in to the right account, or correct aws_account_id. Nothing was read or changed."
        )
    aliases = run(s.aws("iam", "list-account-aliases"))
    alias = (
        (aliases.json().get("AccountAliases") or ["(no alias)"])[0]
        if aliases.code == 0
        else "(alias not readable)"
    )
    report.add(
        PASS,
        "AWS account",
        f"logged in to {alias} {last4(account)}, as switch.tfvars says",
    )
    if ":assumed-role/" not in arn and ":federated-user/" not in arn:
        report.add(
            FAIL,
            "short-lived login",
            "this login is an IAM user's long-lived keys",
            "Log in with SSO (`aws sso login`) or assume a role. The deploy never uses long-lived keys.",
        )
    else:
        report.add(PASS, "short-lived login", "SSO or an assumed role")
    return who


def check_contexts(
    s: Settings, run: Runner, report: Report, contexts: Iterable[tuple[str, str]]
) -> None:
    """Each kubeconfig context is the cluster it should be, in this account and region, or `Stop`."""
    if not s.kubeconfig.is_file():
        raise Stop(
            f"{s.kubeconfig} isn't there. Connect to the clusters first (AGENT.md, step 9)."
        )
    for context, cluster in contexts:
        ran = run(
            [
                "kubectl",
                "config",
                "view",
                "--kubeconfig",
                str(s.kubeconfig),
                "--minify",
                "--context",
                context,
                "-o",
                "json",
            ]
        )
        if ran.code != 0:
            raise Stop(
                f"The context {context} isn't in {s.kubeconfig}. Connect to the clusters first (AGENT.md, step 9)."
            )
        view = ran.json()
        names = [c.get("name", "") for c in view.get("clusters") or []]
        want = f"arn:aws:eks:{s.region}:{s.account_id}:cluster/{cluster}"
        if names != [want]:
            shown = names[0].rsplit("/", 1)[-1] if names else "nothing"
            raise Stop(
                f"The context {context} points at {shown}, not {cluster} in account {last4(s.account_id)}."
                " Nothing was read. Recreate ./kubeconfig as AGENT.md step 9 says."
            )
    report.add(
        PASS,
        "kubeconfig",
        f"{s.kubeconfig.name}: each context is this deployment's own cluster",
    )


# ---------------------------------------------------------------- preflight


def version_of(pattern: str, text: str) -> tuple[int, ...] | None:
    match = re.search(pattern, text)
    return tuple(int(g) for g in match.groups()) if match else None


def check_tools(run: Runner, report: Report) -> None:
    for name, (argv, pattern, oldest) in TOOLS.items():
        ran = run(argv)
        if ran.code == 127:
            report.add(
                FAIL,
                f"tool: {name}",
                "not installed",
                f"Install {name} {'.'.join(map(str, oldest))} or newer.",
            )
            continue
        found = version_of(pattern, ran.out + ran.err)
        if found is None:
            report.add(
                WARN, f"tool: {name}", "installed, but its version couldn't be read"
            )
        elif found < oldest:
            report.add(
                FAIL,
                f"tool: {name}",
                f"version {'.'.join(map(str, found))} is too old",
                f"Install {name} {'.'.join(map(str, oldest))} or newer.",
            )
        else:
            report.add(PASS, f"tool: {name}", f"version {'.'.join(map(str, found))}")


def instance_types(s: Settings) -> dict[str, tuple[str, int]]:
    """Each node group's instance type and the most nodes it may grow to."""
    tf = s.tfvars
    server = tf.get("server_node_count") or {"max": 4}
    boxes = tf.get("box_node_count") or {"max": 10}
    return {
        "server nodes": (
            str(tf.get("server_node_instance_type", "m7i.large")),
            int(server.get("max", 4)),
        ),
        "boxes system nodes": (
            str(tf.get("boxes_system_instance_type", "m7i.large")),
            2,
        ),
        "box nodes": (
            str(tf.get("box_node_instance_type", "m7i.2xlarge")),
            int(boxes.get("max", 10)),
        ),
    }


def check_region(s: Settings, run: Runner, report: Report) -> list[str]:
    ran = run(
        s.aws("ec2", "describe-regions", "--all-regions", "--region-names", s.region)
    )
    regions = ran.json().get("Regions", []) if ran.code == 0 else []
    if not regions:
        report.add(
            FAIL,
            "region",
            f"{s.region} isn't a region this login can see",
            "Check the region name.",
        )
        return []
    status = regions[0].get("OptInStatus", "")
    if status == "not-opted-in":
        report.add(
            FAIL,
            "region",
            f"{s.region} isn't enabled in this account",
            "Enable it in the AWS account settings (Regions), then run this again.",
        )
        return []
    report.add(PASS, "region", f"{s.region} is enabled")
    zones = run(
        s.aws(
            "ec2",
            "describe-availability-zones",
            "--filters",
            "Name=zone-type,Values=availability-zone",
            "Name=state,Values=available",
        )
    )
    names = (
        [z["ZoneName"] for z in zones.json().get("AvailabilityZones", [])]
        if zones.code == 0
        else []
    )
    wanted = int(s.tfvars.get("availability_zone_count", 2))
    if len(names) < wanted:
        report.add(
            FAIL,
            "zones",
            f"{s.region} has {len(names)} usable zones, {wanted} are needed",
            "Choose another region, or set availability_zone_count to 2.",
        )
    return names


def check_instance_types(
    s: Settings, run: Runner, report: Report, zones: list[str]
) -> dict[str, int]:
    """Each instance type is offered in at least `availability_zone_count` zones. Returns vCPUs per type."""
    vcpus: dict[str, int] = {}
    wanted = int(s.tfvars.get("availability_zone_count", 2))
    for group, (itype, _) in instance_types(s).items():
        ran = run(
            s.aws(
                "ec2",
                "describe-instance-type-offerings",
                "--location-type",
                "availability-zone",
                "--filters",
                f"Name=instance-type,Values={itype}",
            )
        )
        offered = (
            {o["Location"] for o in ran.json().get("InstanceTypeOfferings", [])}
            if ran.code == 0
            else set()
        )
        usable = sorted(offered & set(zones))
        if len(usable) < wanted:
            report.add(
                FAIL,
                f"instance type: {group}",
                f"{itype} is offered in {len(usable)} of the zones, {wanted} are needed",
                "Pick another size in switch.tfvars, or another region.",
            )
        else:
            report.add(
                PASS,
                f"instance type: {group}",
                f"{itype} is offered in {len(usable)} zones",
            )
        info = run(s.aws("ec2", "describe-instance-types", "--instance-types", itype))
        if info.code == 0 and info.json().get("InstanceTypes"):
            vcpus[itype] = int(
                info.json()["InstanceTypes"][0]["VCpuInfo"]["DefaultVCpus"]
            )
    return vcpus


def quota_value(s: Settings, run: Runner, name: str) -> float | None:
    service, code, _ = QUOTAS[name]
    ran = run(
        s.aws(
            "service-quotas",
            "get-service-quota",
            "--service-code",
            service,
            "--quota-code",
            code,
        )
    )
    if ran.code != 0:
        ran = run(
            s.aws(
                "service-quotas",
                "get-aws-default-service-quota",
                "--service-code",
                service,
                "--quota-code",
                code,
            )
        )
    if ran.code != 0:
        return None
    return float(ran.json().get("Quota", {}).get("Value", 0))


def running_standard_vcpus(s: Settings, run: Runner) -> int:
    ran = run(
        s.aws(
            "ec2",
            "describe-instances",
            "--filters",
            "Name=instance-state-name,Values=pending,running",
            "--query",
            "Reservations[].Instances[].[InstanceType,CpuOptions.CoreCount,CpuOptions.ThreadsPerCore]",
        )
    )
    if ran.code != 0:
        return 0
    total = 0
    for itype, cores, threads in ran.json() or []:
        if str(itype)[:1] in STANDARD_FAMILIES:
            total += int(cores or 0) * int(threads or 1)
    return total


def check_quotas(
    s: Settings, run: Runner, report: Report, vcpus: dict[str, int]
) -> None:
    def ask(name: str, need: float, have: float | None, what: str) -> None:
        _, code, title = QUOTAS[name]
        service = QUOTAS[name][0]
        if have is None:
            report.add(
                WARN,
                f"quota: {what}",
                "couldn't be read (needs servicequotas:GetServiceQuota)",
            )
        elif have < need:
            report.add(
                FAIL,
                f"quota: {what}",
                f"{title}: {int(have)} allowed, {int(need)} needed",
                f"Ask AWS for {int(need)}: aws service-quotas request-service-quota-increase --service-code {service}"
                f" --quota-code {code} --desired-value {int(need)} --region {s.region}. It can take hours to days.",
            )
        else:
            report.add(
                PASS, f"quota: {what}", f"{int(have)} allowed, {int(need)} needed"
            )

    groups = instance_types(s)
    need_vcpu = sum(vcpus.get(itype, 8) * count for itype, count in groups.values())
    ask(
        "vcpu",
        need_vcpu + running_standard_vcpus(s, run),
        quota_value(s, run, "vcpu"),
        "vCPUs",
    )
    new_vpc = not s.tfvars.get("existing_vpc_id")
    zones = int(s.tfvars.get("availability_zone_count", 2))
    nat = (
        0 if not new_vpc else (1 if s.tfvars.get("single_nat_gateway", True) else zones)
    )
    eips = run(s.aws("ec2", "describe-addresses"))
    used_eips = len(eips.json().get("Addresses", [])) if eips.code == 0 else 0
    ask("eips", used_eips + nat, quota_value(s, run, "eips"), "Elastic IPs")
    if new_vpc:
        vpcs = run(s.aws("ec2", "describe-vpcs"))
        used = len(vpcs.json().get("Vpcs", [])) if vpcs.code == 0 else 0
        ask("vpcs", used + 1, quota_value(s, run, "vpcs"), "VPCs")
        ask("nat", 1, quota_value(s, run, "nat"), "NAT gateways")
    clusters = run(s.aws("eks", "list-clusters"))
    used_clusters = (
        len(clusters.json().get("clusters", [])) if clusters.code == 0 else 0
    )
    ask("eks", used_clusters + 2, quota_value(s, run, "eks"), "EKS clusters")


def check_permissions(
    s: Settings, run: Runner, report: Report, who: dict[str, Any]
) -> None:
    """A simulation of a few actions the deploy needs, as the login's role. Best effort: an account that doesn't
    allow the simulation gets a WARN, and the plan step finds any gap instead."""
    arn = str(who.get("Arn", ""))
    match = re.fullmatch(r"arn:aws:sts::(\d{12}):assumed-role/([^/]+)/.+", arn)
    if not match:
        report.add(WARN, "permissions", "not checked: the login isn't an assumed role")
        return
    role = run(s.aws("iam", "get-role", "--role-name", match.group(2)))
    if role.code != 0:
        report.add(
            WARN,
            "permissions",
            "not checked: the login may not read its own role (iam:GetRole)",
        )
        return
    ran = run(
        s.aws(
            "iam",
            "simulate-principal-policy",
            "--policy-source-arn",
            role.json()["Role"]["Arn"],
            "--action-names",
            *DEPLOY_ACTIONS,
        )
    )
    if ran.code != 0:
        report.add(
            WARN,
            "permissions",
            "not checked: the login may not simulate its policy (iam:SimulatePrincipalPolicy)",
        )
        return
    denied = [
        r["EvalActionName"]
        for r in ran.json().get("EvaluationResults", [])
        if r.get("EvalDecision") != "allowed"
    ]
    if denied:
        report.add(
            FAIL,
            "permissions",
            f"the login may not: {', '.join(denied)}",
            "Use a role allowed to create these, then run this again.",
        )
    else:
        report.add(
            PASS,
            "permissions",
            f"the login may do each of {len(DEPLOY_ACTIONS)} key deploy actions",
        )


def check_dns(s: Settings, run: Runner, report: Report) -> None:
    zone_id = str(s.tfvars.get("route53_zone_id") or "")
    if not zone_id:
        report.add(
            PASS,
            "DNS",
            f"{s.domain}'s DNS is outside Route 53: the plan prints the records to add",
        )
        return
    ran = run(s.aws("route53", "get-hosted-zone", "--id", zone_id))
    if ran.code != 0:
        report.add(
            FAIL,
            "DNS",
            f"Route 53 zone {zone_id} isn't readable in this account",
            "Check route53_zone_id.",
        )
        return
    zone = ran.json()["HostedZone"]["Name"].rstrip(".")
    if s.domain == zone or s.domain.endswith("." + zone):
        report.add(PASS, "DNS", f"{s.domain} is in the Route 53 zone {zone}")
    else:
        report.add(
            FAIL,
            "DNS",
            f"{s.domain} isn't in the Route 53 zone {zone}",
            "Correct domain_name or route53_zone_id.",
        )


def preflight(s: Settings, run: Runner) -> Report:
    report = Report("preflight")
    check_tools(run, report)
    who = check_account(s, run, report)
    zones = check_region(s, run, report)
    if zones:
        vcpus = check_instance_types(s, run, report, zones)
        check_quotas(s, run, report, vcpus)
    check_permissions(s, run, report, who)
    check_dns(s, run, report)
    return report


# ---------------------------------------------------------------- status


def status(s: Settings, run: Runner) -> Report:
    """How far the deploy got, stage by stage, and the next step. Read-only."""
    report = Report("status")
    check_account(s, run, report)
    backend = s.terraform_dir / "backend.hcl"
    bucket = None
    if backend.is_file():
        found = re.search(r'bucket\s*=\s*"([^"]+)"', backend.read_text())
        bucket = found.group(1) if found else None
    if bucket and run(s.aws("s3api", "head-bucket", "--bucket", bucket)).code == 0:
        report.add(PASS, "stage 1: records bucket", "made")
    else:
        report.add(
            FAIL, "stage 1: records bucket", "not made yet", "Next: AGENT.md step 5."
        )
        return report
    listed = run(["terraform", f"-chdir={s.terraform_dir}", "state", "list"])
    resources = listed.out.split() if listed.code == 0 else []
    for stage, marker in (
        ("stage 2: network", "aws_vpc"),
        ("stage 3: clusters", "aws_eks_cluster"),
        ("stage 4: database", "aws_db_instance"),
    ):
        if marker == "aws_vpc" and s.tfvars.get("existing_vpc_id"):
            report.add(PASS, stage, "the organisation's own VPC")
        elif any(marker in r for r in resources):
            report.add(PASS, stage, "built")
        else:
            report.add(
                FAIL,
                stage,
                "not built yet",
                "Next: AGENT.md steps 6 and 7 (plan, approve, apply). It carries on where it stopped.",
            )
            return report
    if not s.kubeconfig.is_file():
        report.add(
            FAIL,
            "stage 5: connected",
            "./kubeconfig isn't there",
            "Next: AGENT.md step 9.",
        )
        return report
    report.add(PASS, "stage 5: connected", "./kubeconfig is there")
    for stage, side, step in (
        ("stage 6: server", "server", "10 and 11"),
        ("stage 7: boxes", "boxes", "12"),
    ):
        context = s.config[side]["context"]
        namespace = s.config[side].get("namespace") or s.config[side]["home"]
        ran = run(
            s.helm(
                context,
                "status",
                s.config[side]["release"],
                "-n",
                namespace,
                "-o",
                "json",
            )
        )
        state = ran.json().get("info", {}).get("status") if ran.code == 0 else None
        if state == "deployed":
            report.add(PASS, stage, "installed")
        else:
            report.add(
                FAIL,
                stage,
                f"not installed ({state or 'not found'})",
                f"Next: AGENT.md step {step}.",
            )
            return report
    report.add(
        PASS, "next", "everything is installed: run the self-check (AGENT.md step 13)"
    )
    return report


# ---------------------------------------------------------------- the clusters


def items(run: Runner, argv: list[str]) -> list[dict[str, Any]] | None:
    ran = run(argv)
    return ran.json().get("items", []) if ran.code == 0 else None


def ready(deploy: dict[str, Any]) -> tuple[bool, str]:
    want = int((deploy.get("spec") or {}).get("replicas", 1) or 0)
    have = int((deploy.get("status") or {}).get("readyReplicas", 0) or 0)
    return (want > 0 and have >= want), f"{have}/{want} ready"


def check_server(s: Settings, run: Runner, report: Report) -> None:
    c = s.config["server"]
    ctx, ns = c["context"], c["namespace"]
    for name, selector in c["deployments"].items():
        found = items(
            run,
            s.kubectl(
                ctx, "-n", ns, "get", "deployments", "-l", selector, "-o", "json"
            ),
        )
        if not found:
            report.add(
                FAIL,
                f"server: {name}",
                "not found",
                "Install the server chart (AGENT.md step 11).",
            )
            continue
        ok, words = ready(found[0])
        report.add(
            PASS if ok else FAIL,
            f"server: {name}",
            words,
            ""
            if ok
            else f"kubectl -n {ns} describe deployment {found[0]['metadata']['name']} shows why.",
        )
    path = f"/api/v1/namespaces/{ns}/services/{c['core_service']}:{c['core_port']}/proxy{c['ready_path']}"
    ran = run(s.kubectl(ctx, "get", "--raw", path))
    # The endpoint's contract: 200 with `status: ready` when ready, 503 (which kubectl reports as an error) when
    # not. Both are required.
    healthy = False
    if ran.code == 0:
        try:
            healthy = ran.json().get("status") in ("ready", "ok")
        except ValueError:
            healthy = False
    report.add(
        PASS if healthy else FAIL,
        "server: Core ready (database, migrations)",
        "ready" if healthy else "not ready",
        "" if healthy else "Core's logs say why: kubectl logs on the switch-core pods.",
    )
    jobs = items(
        run,
        s.kubectl(
            ctx, "-n", ns, "get", "jobs", "-l", c["migrations_job"], "-o", "json"
        ),
    )
    if not jobs:
        # A first install migrates in Core's own start (and Core isn't ready until it has); an upgrade runs the job.
        report.add(
            INFO,
            "server: database migrations",
            "no migration job: a first install migrates as Core starts, which the readiness line above covers",
        )
    else:
        newest = max(jobs, key=lambda j: j["metadata"].get("creationTimestamp", ""))
        done = int((newest.get("status") or {}).get("succeeded", 0) or 0) > 0
        report.add(
            PASS if done else FAIL,
            "server: database migrations",
            "ran to the end" if done else "didn't finish",
            "" if done else "kubectl logs on the migration job's pod says why.",
        )
    ingresses = items(run, s.kubectl(ctx, "get", "ingress", "-A", "-o", "json")) or []
    public = []
    for ingress in ingresses:
        annotations = (ingress.get("metadata") or {}).get("annotations") or {}
        if annotations.get("alb.ingress.kubernetes.io/scheme") == "internal":
            continue
        for rule in (ingress.get("spec") or {}).get("rules") or []:
            for p in (rule.get("http") or {}).get("paths") or []:
                if any(
                    str(p.get("path", "")).startswith(h) for h in HOSTED_PATHS
                ) and not refused(p, annotations):
                    public.append(p.get("path"))
    if public:
        report.add(
            FAIL,
            "server: hosted paths private",
            f"on a public load balancer: {', '.join(sorted(public))}",
            "Reinstall the server chart with its defaults: these paths go on the internal load balancer only.",
        )
    else:
        report.add(
            PASS,
            "server: hosted paths private",
            "the box cluster's routes reach Switch only on the internal load balancer",
        )


def refused(path: dict[str, Any], annotations: dict[str, str]) -> bool:
    """Whether an Ingress path only refuses: an ALB action (`use-annotation`) whose annotation is a fixed 4xx
    response, so the request never reaches a service."""
    service = ((path.get("backend") or {}).get("service")) or {}
    if (service.get("port") or {}).get("name") != "use-annotation":
        return False
    try:
        action = json.loads(
            annotations.get(
                f"alb.ingress.kubernetes.io/actions.{service.get('name')}", ""
            )
        )
    except ValueError:
        return False
    config = action.get("fixedResponseConfig") or {}
    return action.get("type") == "fixed-response" and str(
        config.get("statusCode", "")
    ).startswith("4")


def check_public_url(s: Settings, report: Report, fetch: Callable[[str], int]) -> None:
    url = f"https://{s.domain}{s.config['public_health_path']}"
    try:
        code = fetch(url)
    except (
        Exception
    ) as error:  # a DNS, TLS or connection failure: each is something to fix
        report.add(
            FAIL,
            "server: web address",
            f"{url} can't be reached ({type(error).__name__})",
            "If the DNS is outside Route 53, check the records you added match the ones printed; DNS can take 5 to 15 minutes.",
        )
        return
    ok = 200 <= code < 300
    report.add(
        PASS if ok else FAIL,
        "server: web address",
        f"{url} answers {code}",
        ""
        if ok
        else "The load balancer reaches Switch but Switch isn't ready yet: wait a minute and run this again.",
    )
    # From outside, a hosted path must end at the load balancer (403 or 404). A 401 is Core asking for the
    # controller's token: the path reached Core from the internet.
    reached = []
    for path in HOSTED_PATHS:
        try:
            answer = fetch(f"https://{s.domain}{path}/machines")
        except Exception:  # not reachable at all is as private as it gets
            continue
        if answer not in (403, 404):
            reached.append(f"{path} ({answer})")
    people: int | str
    try:
        people = fetch(f"https://{s.domain}{PEOPLES_HOSTED_PATH}")
    except Exception as error:
        people = type(error).__name__
    report.add(
        PASS if people in (401, 403) else WARN,
        "server: people's cloud-machine routes",
        f"{PEOPLES_HOSTED_PATH} answers {people} (Switch asking for a sign-in, as it should)"
        if people in (401, 403)
        else f"{PEOPLES_HOSTED_PATH} answers {people}, not a sign-in request",
    )
    if reached:
        report.add(
            FAIL,
            "server: hosted paths from the internet",
            f"reach Switch: {', '.join(reached)}",
            "Reinstall the server chart with its defaults: these paths go on the internal load balancer only.",
        )
    else:
        report.add(
            PASS,
            "server: hosted paths from the internet",
            "refused at the load balancer",
        )


def https_status(url: str) -> int:
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(
            request, timeout=10, context=ssl.create_default_context()
        ) as answer:
            return int(answer.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def list_secret_entries(
    s: Settings, run: Runner, ctx: str, ns: str, base: str
) -> int | None:
    """How many entries a list holds across its shards: the count only, never a value."""
    total = 0
    for index in range(16):
        name = base if index == 0 else f"{base}-{index}"
        ran = run(s.kubectl(ctx, "-n", ns, "get", "secret", name, "-o", "json"))
        if ran.code != 0:
            if index == 0:
                return None
            break
        total += len(ran.json().get("data") or {})
    return total


def check_boxes(
    s: Settings, run: Runner, report: Report, now: float, probe_enrolment: bool
) -> None:
    c = s.config["boxes"]
    ctx = c["context"]
    for name, (ns, deployment) in c["deployments"].items():
        ran = run(
            s.kubectl(ctx, "-n", ns, "get", "deployment", deployment, "-o", "json")
        )
        if ran.code != 0:
            report.add(
                FAIL,
                f"boxes: {name}",
                "not found",
                "Install the boxes chart (AGENT.md step 12).",
            )
            continue
        ok, words = ready(ran.json())
        report.add(
            PASS if ok else FAIL,
            f"boxes: {name}",
            words,
            ""
            if ok
            else f"kubectl -n {ns} describe deployment {deployment} shows why.",
        )
    if c.get("autoscaler"):
        ns, deployment = c["autoscaler"]
        ran = run(
            s.kubectl(ctx, "-n", ns, "get", "deployment", deployment, "-o", "json")
        )
        found_as = deployment
        for other in c.get("autoscaler_other_names") or []:
            if ran.code == 0:
                break
            ran = run(
                s.kubectl(ctx, "-n", ns, "get", "deployment", other, "-o", "json")
            )
            found_as = other
        ok, words = ready(ran.json()) if ran.code == 0 else (False, "not found")
        renamed = ran.code == 0 and found_as != deployment
        if renamed:
            words += f", found as {found_as}, not {deployment}"
        report.add(
            FAIL if not ok else WARN if renamed else PASS,
            "boxes: node autoscaler",
            words,
            "Without it, devices run out of room. Install it (AGENT.md step 10)."
            if not ok
            else f"It runs, but Switch's cluster watch looks for {deployment} and counts it missing. Install it again with fullnameOverride={deployment} (AGENT.md step 10)."
            if renamed
            else "",
        )
    nodes = (
        items(
            run, s.kubectl(ctx, "get", "nodes", "-l", c["box_node_label"], "-o", "json")
        )
        or []
    )
    up = [
        n
        for n in nodes
        if any(
            x.get("type") == "Ready" and x.get("status") == "True"
            for x in (n.get("status") or {}).get("conditions", [])
        )
    ]
    report.add(
        PASS if up else FAIL,
        "boxes: device machines",
        f"{len(up)} ready",
        ""
        if up
        else "The box node group has no ready machine: check it in the EKS console.",
    )
    ran = run(s.kubectl(ctx, "get", "runtimeclass", c["runtime_class"], "-o", "json"))
    report.add(
        PASS if ran.code == 0 else FAIL,
        "boxes: sandbox runtime",
        f"{c['runtime_class']} {'present' if ran.code == 0 else 'missing'}",
        "" if ran.code == 0 else "Install the boxes chart (AGENT.md step 12).",
    )
    check_network_policy(s, run, report, ctx)
    policies = items(
        run, s.kubectl(ctx, "get", "validatingadmissionpolicies", "-o", "json")
    )
    bindings = items(
        run, s.kubectl(ctx, "get", "validatingadmissionpolicybindings", "-o", "json")
    )
    if policies is None or bindings is None:
        report.add(FAIL, "boxes: safety rules", "couldn't be read", "")
    else:
        bound = {(b.get("spec") or {}).get("policyName") for b in bindings}
        names = {p["metadata"]["name"] for p in policies}
        missing = sorted(set(c["admission_policies"]) - (names & bound))
        if missing:
            report.add(
                FAIL,
                "boxes: safety rules",
                f"missing or not enforced: {', '.join(missing)}",
                "Reinstall the boxes chart (AGENT.md step 12). Don't put people on it until this passes.",
            )
        elif not c["admission_policies"]:
            report.add(
                WARN,
                "boxes: safety rules",
                f"{len(names & bound)} policies enforced; selfcheck.json lists none to require",
            )
        else:
            report.add(
                PASS,
                "boxes: safety rules",
                f"all {len(c['admission_policies'])} policies present and enforced",
            )
    for base in c["lists"]:
        count = list_secret_entries(s, run, ctx, c["home"], base)
        report.add(
            PASS if count is not None else FAIL,
            f"boxes: list {base}",
            "present" if count is not None else "missing",
            "" if count is not None else "Install the boxes chart (AGENT.md step 12).",
        )
    check_storage_class(s, run, report)
    check_warm_pool(s, run, report)
    check_claimed(s, run, report, now)
    if probe_enrolment:
        check_enrol_route(s, run, report)


#: The VPC CNI's network-policy agent, by the container names it has had.
NETPOL_AGENTS = ("aws-eks-nodeagent", "aws-network-policy-agent")


def check_network_policy(s: Settings, run: Runner, report: Report, ctx: str) -> None:
    """The VPC CNI enforces NetworkPolicy only with network policy on. Off, every box rule is ignored while everything
    looks healthy. Read from the vpc-cni add-on's own configuration (`enableNetworkPolicy`, which Terraform sets),
    and, where that can't be read, from the node agent's flag in aws-node."""
    addon = run(
        s.aws(
            "eks",
            "describe-addon",
            "--cluster-name",
            s.boxes_cluster,
            "--addon-name",
            "vpc-cni",
        )
    )
    if addon.code == 0:
        raw = (addon.json().get("addon") or {}).get("configurationValues") or "{}"
        try:
            values = json.loads(raw)
        except ValueError:
            values = {}
        on = str(values.get("enableNetworkPolicy", "")).lower() == "true"
        report.add(
            PASS if on else FAIL,
            "boxes: network rules enforced",
            "the vpc-cni add-on has network policy on"
            if on
            else "the vpc-cni add-on has network policy off: box rules aren't enforced",
            ""
            if on
            else "Set enableNetworkPolicy on the vpc-cni add-on (the Terraform module's default): AGENT.md steps 6 and 7. Don't put people on it until this passes.",
        )
        return
    ran = run(
        s.kubectl(
            ctx, "-n", "kube-system", "get", "daemonset", "aws-node", "-o", "json"
        )
    )
    if ran.code != 0:
        report.add(
            FAIL,
            "boxes: network rules enforced",
            "neither the vpc-cni add-on nor aws-node can be read",
            "The Terraform module installs the vpc-cni add-on: check it in the EKS console.",
        )
        return
    spec = ran.json()["spec"]["template"]["spec"]
    agent = [c for c in spec.get("containers", []) if c.get("name") in NETPOL_AGENTS]
    flags = " ".join(
        " ".join([*(c.get("command") or []), *(c.get("args") or [])]) for c in agent
    )
    on = "--enable-network-policy=true" in flags
    report.add(
        PASS if on else FAIL,
        "boxes: network rules enforced",
        "the network-policy agent is on"
        if on
        else "the network-policy agent is off: box rules aren't enforced",
        ""
        if on
        else "Set enableNetworkPolicy on the vpc-cni add-on (the Terraform module's default). Don't put people on it until this passes.",
    )


def box_namespaces(s: Settings, run: Runner) -> tuple[set[str], set[str], set[str]]:
    """The box namespaces ever made for the warm pool, those a person's machine holds, and those removed, from the
    lists' values. A pool box a person claimed stays in `pool-map` and is in `box-map` too. The values are
    namespaces, never secrets; they're compared and counted, not printed."""
    c = s.config["boxes"]

    def values(base: str) -> set[str]:
        found: set[str] = set()
        for index in range(16):
            name = base if index == 0 else f"{base}-{index}"
            ran = run(
                s.kubectl(
                    c["context"], "-n", c["home"], "get", "secret", name, "-o", "json"
                )
            )
            if ran.code != 0:
                break
            for raw in (ran.json().get("data") or {}).values():
                try:
                    found.add(base64.b64decode(raw).decode())
                except (ValueError, UnicodeDecodeError):
                    continue
        return found

    return values("pool-map"), values("box-map"), values("box-removals")


def pod_ready(pod: dict[str, Any]) -> bool:
    status = pod.get("status") or {}
    return status.get("phase") == "Running" and any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in status.get("conditions") or []
    )


#: The init container a spare device waits in, by design, until it's claimed (its enrolment code arrives) and its web
#: proxy login is there.
STARTER = "starter"
#: Each device's web proxy login Secret, and the one key the starter waits for.
PROXY_LOGIN = ("switch-proxy-login", "https_proxy")


def spare_problem(pod: dict[str, Any]) -> str | None:
    """Why a spare device's pod can't be handed out, or None. A healthy spare isn't Ready: it waits in its starter
    container, running, until it's claimed. So: scheduled on a node, the starter running (or the pod already Ready),
    and no container restarting or stuck."""
    if pod_ready(pod):
        return None
    status = pod.get("status") or {}
    if not (pod.get("spec") or {}).get("nodeName"):
        return "not on a machine yet"
    every = [
        *(status.get("initContainerStatuses") or []),
        *(status.get("containerStatuses") or []),
    ]
    for c in every:
        waiting = (c.get("state") or {}).get("waiting") or {}
        reason = waiting.get("reason")
        if reason and reason not in ("PodInitializing", "ContainerCreating"):
            return f"{c.get('name')}: {reason}"
        if int(c.get("restartCount") or 0) > 0:
            return f"{c.get('name')}: restarted {c.get('restartCount')} times"
    starter = next(
        (
            c
            for c in status.get("initContainerStatuses") or []
            if c.get("name") == STARTER
        ),
        None,
    )
    if starter is None or "running" not in (starter.get("state") or {}):
        return "still starting"
    return None


def run_skips_secrets(run: Runner) -> bool:
    """The hourly job's runner reads no Secret but the lists, by design: there, the proxy logins aren't a failure."""
    return bool(getattr(run, "skips_secrets", False))


def proxy_logins(s: Settings, run: Runner) -> set[str] | None:
    """The namespaces whose web proxy login is filled in (it's made empty, and egress-lists writes it). Read as the
    API server's own table (kubectl's default output, no `-o`, no `--sort-by`): each row carries the Secret's name and
    how many keys it holds, never a value, so the logins never leave the API server. None if it can't be read."""
    name, _key = PROXY_LOGIN
    ran = run(
        s.kubectl(
            s.config["boxes"]["context"],
            "get",
            "secrets",
            "-A",
            "--field-selector",
            f"metadata.name={name}",
            "--no-headers",
        )
    )
    if ran.code != 0:
        return None
    found = set()
    for line in ran.out.splitlines():
        if not line.strip():
            continue
        cells = line.split()
        # NAMESPACE NAME TYPE DATA AGE, and nothing else (JSON or YAML here means kubectl was told to fetch objects).
        if len(cells) != 5 or cells[1] != name or not cells[3].isdigit():
            return None
        if int(cells[3]) > 0:
            found.add(cells[0])
    return found


def check_warm_pool(s: Settings, run: Runner, report: Report) -> None:
    """Spare devices are counted by what can be handed out now: each spare's pod healthy and waiting to be claimed
    (`spare_problem`), and every disk claim in its namespace Bound. A StatefulSet whose pod is Pending unscheduled is
    not a spare device. A spare gets its web proxy login only once it's claimed (see the claimed devices line)."""
    c = s.config["boxes"]
    pool, claimed, removed = box_namespaces(s, run)
    spares = pool - claimed - removed
    pods = (
        items(
            run,
            s.kubectl(
                c["context"], "get", "pods", "-A", "-l", "app=switch-box", "-o", "json"
            ),
        )
        or []
    )
    claims = items(run, s.kubectl(c["context"], "get", "pvc", "-A", "-o", "json")) or []
    unbound = {
        (pvc.get("metadata") or {}).get("namespace")
        for pvc in claims
        if ((pvc.get("status") or {}).get("phase")) != "Bound"
    }
    reasons: dict[str, str] = {}
    for p in pods:
        ns = p["metadata"]["namespace"]
        if ns not in spares:
            continue
        why = "a disk not yet bound" if ns in unbound else spare_problem(p)
        reasons[ns] = why or ""
    usable = {ns for ns, why in reasons.items() if not why}
    want = int(c["warm_pool_min"])
    words = f"{len(usable)} ready to hand out (at least {want} wanted)"
    held = sorted(why for why in reasons.values() if why)
    if held:
        counts: dict[str, int] = {}
        for why in held:
            counts[why] = counts.get(why, 0) + 1
        words += (
            f"; {len(held)} not ready ("
            + ", ".join(f"{n}: {why}" for why, n in counts.items())
            + ")"
        )
    enough = len(usable) >= want
    report.add(
        PASS if enough else FAIL,
        "boxes: spare devices",
        words,
        ""
        if enough
        else "A disk not bound means its StorageClass is missing or can't provision (see the StorageClass line). A container restarting or stuck: read its logs. Otherwise the box operator makes spares within a few minutes of install; if it stays at 0, check its logs.",
    )


#: A claimed device still in its starter: no enrolment code yet, or no web proxy login yet (egress-lists makes one
#: for each claimed device on its next round, about every 30 s).
WAITING_CODE = "waiting for its enrolment code"
WAITING_LOGIN = "waiting for its web proxy login"
#: A claimed device still in its starter over two minutes after it was claimed.
LATE_LOGIN = "no web proxy login 2 minutes after it was claimed"
LATE_START = "still in its starter 2 minutes after it was claimed"
#: A claimed device must be Running and Ready this long after it was claimed or (re)started.
CLAIMED_READY_S = 120
#: A container that restarted this recently counts as restarting.
RECENT_RESTART_S = 15 * 60


def stamp(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def claimed_problem(pod: dict[str, Any], now: float) -> str | None:
    """Why a claimed device's pod is broken, or None if it's Ready or still within its start time. Its clock starts
    when it was claimed (its starter finished) or, for a device made for one person, when its pod was made. A
    sleeping device has no pod, so isn't here."""
    status = pod.get("status") or {}
    every = [
        *(status.get("initContainerStatuses") or []),
        *(status.get("containerStatuses") or []),
    ]
    for c in every:
        state = c.get("state") or {}
        reason = (state.get("waiting") or {}).get("reason")
        if reason in (
            "CrashLoopBackOff",
            "Error",
            "ImagePullBackOff",
            "ErrImagePull",
            "CreateContainerConfigError",
        ):
            return f"{c.get('name')}: {reason}"
        last = ((c.get("lastState") or {}).get("terminated") or {}).get("finishedAt")
        ended = stamp(last) if last else None
        if (
            int(c.get("restartCount") or 0) > 0
            and ended is not None
            and now - ended < RECENT_RESTART_S
        ):
            return f"{c.get('name')}: restarting"
    if pod_ready(pod) and status.get("phase") == "Running":
        return None
    starter = next(
        (
            c
            for c in status.get("initContainerStatuses") or []
            if c.get("name") == STARTER
        ),
        None,
    )
    if starter is not None and "running" in (starter.get("state") or {}):
        return WAITING_CODE
    began = [
        t
        for t in (
            stamp((pod.get("metadata") or {}).get("creationTimestamp")),
            stamp(
                ((starter or {}).get("state") or {})
                .get("terminated", {})
                .get("finishedAt")
            ),
        )
        if t is not None
    ]
    if began and now - max(began) < CLAIMED_READY_S:
        return None
    return f"not Running and Ready within {CLAIMED_READY_S // 60} minutes"


#: The scaler's nudge on a claimed device's pod: a time in whole seconds, set when it first sees the device's
#: starter waiting after the claim, and every 2 s for about a minute while it waits. Never set on a spare.
NUDGE_ANNOTATION = "switch.dev/nudge"


def nudged_at(pod: dict[str, Any]) -> float | None:
    """The latest nudge on a claimed device's pod, which is no earlier than its claim: a clock that never makes a
    device look late too soon. Read from the pod, so no Secret is read for it."""
    raw = ((pod.get("metadata") or {}).get("annotations") or {}).get(NUDGE_ANNOTATION)
    return float(raw) if isinstance(raw, str) and raw.isdigit() else None


def box_map_written_at(s: Settings, run: Runner) -> float | None:
    """The latest write to `box-map`'s first shard (its managed fields, from the same read the lists line makes).
    That's the latest claim of any device, so a device claimed earlier was claimed at least this long ago."""
    c = s.config["boxes"]
    ran = run(
        s.kubectl(
            c["context"], "-n", c["home"], "get", "secret", "box-map", "-o", "json"
        )
    )
    if ran.code != 0:
        return None
    fields = (ran.json().get("metadata") or {}).get("managedFields") or []
    times = [
        t
        for t in (stamp(f.get("time")) for f in fields if f.get("time"))
        if t is not None
    ]
    return max(times) if times else None


def check_claimed(s: Settings, run: Runner, report: Report, now: float) -> None:
    """Every claimed device whose pod is up is Running and Ready within two minutes, with no container restarting.
    A device still in its starter over two minutes after it was claimed (the scaler's nudge on its pod, or else the
    latest write to box-map) is a FAIL, saying whether its web proxy login is missing; one claimed less long ago, or
    whose claim time can't be read, is a warning. The logins are read as yes or no only (`proxy_logins`)."""
    c = s.config["boxes"]
    _pool, claimed, removed = box_namespaces(s, run)
    pods = (
        items(
            run,
            s.kubectl(
                c["context"], "get", "pods", "-A", "-l", "app=switch-box", "-o", "json"
            ),
        )
        or []
    )
    mine = [p for p in pods if p["metadata"]["namespace"] in claimed - removed]
    logins = proxy_logins(s, run)
    unread = logins is None and not run_skips_secrets(run)
    latest_claim = box_map_written_at(s, run)
    why = []
    for p in mine:
        ns = p["metadata"]["namespace"]
        w = claimed_problem(p, now)
        if w == WAITING_CODE:
            no_login = logins is not None and ns not in logins
            claimed_at = nudged_at(p)
            if claimed_at is None:
                claimed_at = latest_claim
            if claimed_at is not None and now - claimed_at > CLAIMED_READY_S:
                w = LATE_LOGIN if no_login else LATE_START
            elif no_login:
                w = WAITING_LOGIN
        if w:
            why.append(w)
    counts: dict[str, int] = {}
    for w in why:
        counts[w] = counts.get(w, 0) + 1
    broken = {w: n for w, n in counts.items() if w not in (WAITING_CODE, WAITING_LOGIN)}
    waiting = counts.get(WAITING_CODE, 0) + counts.get(WAITING_LOGIN, 0)
    words = f"{len(mine) - len(why)} of {len(mine)} running devices healthy"
    if counts:
        words += " (" + ", ".join(f"{n}: {w}" for w, n in counts.items()) + ")"
    if unread:
        words += "; couldn't read the web proxy logins"
    report.add(
        FAIL if broken else WARN if waiting or unread else PASS,
        "boxes: claimed devices",
        words,
        "A claimed device that won't start or keeps restarting: read its controller container's log (kubectl logs -c controller). If it says it can't enrol, see the enrolment line."
        if broken
        else "A claimed device is still waiting for its enrolment code or its web proxy login: run the check again in two minutes. If it's still waiting, check Core's log (the code) or the egress lists line and its log (the login)."
        if waiting
        else "The web proxy logins couldn't be read as the API server's table: check you're on the boxes context with the admin role, then run the check again."
        if unread
        else "",
    )


#: The route a new device enrols on, and how the probe reports what answered it. Run with python3 inside the boxes
#: cluster (the box workers' pod, or the hourly job): `enrol <status> switch|other|unreachable`. The code sent is
#: never a real one, and nothing is printed from the response but its shape.
ENROL_PATH = "/v1/management/controllers/enroll"
#: The box controller's own test of whether the enrolment route answered as Switch (agent-controller `api.ts`,
#: `failure()`): an `error` envelope as `errorEnvelopeSchema` has it, or the agent bridge's `{"detail": {"code"}}`.
#: Anything else, a FastAPI `{"detail": "Not Found"}` or a load balancer's page included, is "not the Switch API".
#: One source: the probe carries this text, and the checks use the same function.
CLASSIFY_PY = r"""
def switch_answer(data):
    if not isinstance(data, dict):
        return False
    err = data.get('error')
    if isinstance(err, dict):
        after = err.get('retry_after_s')
        if (isinstance(err.get('code'), str) and err['code'] and isinstance(err.get('message'), str)
                and isinstance(err.get('retryable'), bool)
                and (after is None or (isinstance(after, (int, float)) and not isinstance(after, bool) and after >= 0))):
            return True
    detail = data.get('detail')
    return isinstance(detail, dict) and isinstance(detail.get('code'), str) and bool(detail['code'])
"""
_classify: dict[str, Any] = {}
exec(CLASSIFY_PY, _classify)
switch_answer: Callable[[Any], bool] = _classify["switch_answer"]

ENROL_PROBE_PY = (
    CLASSIFY_PY
    + r"""
import json, os, ssl, sys, urllib.error, urllib.request
server, ca = sys.argv[1], sys.argv[2]
req = urllib.request.Request(server.rstrip('/') + '/v1/management/controllers/enroll', method='POST',
    data=b'{"code": "selfcheck-probe"}', headers={'Content-Type': 'application/json', 'Accept': 'application/json',
    'Switch-Controller-Protocol': '2'})
try:
    ctx = ssl.create_default_context()
    if os.path.isfile(ca):
        ctx.load_verify_locations(ca)
    resp = urllib.request.urlopen(req, timeout=10, context=ctx)
    status, body = resp.status, resp.read(65536)
except urllib.error.HTTPError as e:
    status, body = e.code, e.read(65536)
except Exception:
    print('enrol 0 unreachable'); sys.exit(0)
try:
    data = json.loads(body)
except ValueError:
    data = None
print('enrol %d %s' % (status, 'switch' if switch_answer(data) else 'other'))
"""
)


def operator_server_url(s: Settings, run: Runner) -> str | None:
    c = s.config["boxes"]
    cm = run(
        s.kubectl(
            c["context"],
            "-n",
            c["home"],
            "get",
            "configmap",
            "switch-box-operator",
            "-o",
            "json",
        )
    )
    if cm.code != 0:
        return None
    try:
        url = json.loads((cm.json().get("data") or {}).get("config.json", "{}")).get(
            "server_url"
        )
    except ValueError:
        return None
    return url if isinstance(url, str) and url.startswith("https://") else None


def check_enrol_route(s: Settings, run: Runner, report: Report) -> None:
    """The server address every device is given answers the enrolment route with a Switch error (a made-up code is
    refused), not a load balancer's bare 404. Asked from inside the boxes cluster, from the box workers' pod."""
    c = s.config["boxes"]
    name = "boxes: box server answers enrolment"
    url = operator_server_url(s, run)
    if url is None:
        report.add(
            FAIL,
            name,
            "the box operator's server address can't be read",
            "Install the boxes chart (AGENT.md step 12).",
        )
        return
    ns, deployment = c["deployments"]["box workers"]
    ran = run(
        s.kubectl(
            c["context"],
            "-n",
            ns,
            "exec",
            f"deploy/{deployment}",
            "-c",
            deployment,
            "--",
            "python3",
            "-I",
            "-c",
            ENROL_PROBE_PY,
            url,
            c["core_ca_file"],
        )
    )
    found = (
        re.search(
            r"^enrol (\d+) (switch|other|unreachable)$", ran.out.strip(), re.MULTILINE
        )
        if ran.code == 0
        else None
    )
    if found is None:
        report.add(
            WARN,
            name,
            "couldn't ask from inside the cluster",
            "Check the box workers line, then run the check again.",
        )
        return
    code, kind = int(found.group(1)), found.group(2)
    if kind == "switch":
        report.add(PASS, name, f"Switch answered ({code})")
    elif kind == "unreachable":
        report.add(
            FAIL,
            name,
            "the box server address can't be reached from the cluster",
            "Devices can't enrol. Check the server chart's internal address and its DNS record (AGENT.md steps 11 and 11b).",
        )
    else:
        report.add(
            FAIL,
            name,
            f"answered {code} without a Switch error: devices can't enrol",
            "The box server address must serve Switch's API, not only the workers' routes. Upgrade the server chart (AGENT.md step 11), then run the check again.",
        )


def check_storage_class(s: Settings, run: Runner, report: Report) -> None:
    """The StorageClass the box template names (the box operator's `storage_class`) exists: without it no device's
    disk can be made, and no device starts."""
    c = s.config["boxes"]
    name = c["storage_class"]
    cm = run(
        s.kubectl(
            c["context"],
            "-n",
            c["home"],
            "get",
            "configmap",
            "switch-box-operator",
            "-o",
            "json",
        )
    )
    if cm.code == 0:
        try:
            name = (
                json.loads((cm.json().get("data") or {}).get("config.json", "{}")).get(
                    "storage_class"
                )
                or name
            )
        except ValueError:
            pass
    found = run(s.kubectl(c["context"], "get", "storageclass", name, "-o", "json"))
    report.add(
        PASS if found.code == 0 else FAIL,
        "boxes: device disk StorageClass",
        f"{name} exists"
        if found.code == 0
        else f"{name}, which the box template names, doesn't exist: no device can start",
        ""
        if found.code == 0
        else "The boxes chart creates it; reinstall it (AGENT.md step 12), or ask us.",
    )


def check_images(s: Settings, run: Runner, report: Report) -> None:
    """Every Switch pod runs an image pinned by digest, and the digest is the release's."""
    release_path = PACKAGE / s.config["release_file"]
    release = json.loads(release_path.read_text()) if release_path.is_file() else {}
    copies = images_file(s)
    # By digest: the images run from this account's copies (step 10b), whose digests are the release's.
    allowed = {
        v.rsplit("@", 1)[1]
        for v in [*release.values(), *copies.values()]
        if isinstance(v, str) and DIGEST.match(v)
    }
    for side, namespaces in (
        ("server", [s.config["server"]["namespace"]]),
        ("boxes", sorted({ns for ns, _ in s.config["boxes"]["deployments"].values()})),
    ):
        ctx = s.config[side]["context"]
        loose: set[str] = set()
        foreign: set[str] = set()
        for ns in namespaces:
            for pod in (
                items(run, s.kubectl(ctx, "-n", ns, "get", "pods", "-o", "json")) or []
            ):
                for container in (pod.get("spec") or {}).get("containers", []) + (
                    pod.get("spec") or {}
                ).get("initContainers", []):
                    image = str(container.get("image", ""))
                    if not DIGEST.match(image):
                        loose.add(image.rsplit("/", 1)[-1])
                    elif allowed and image.rsplit("@", 1)[1] not in allowed:
                        foreign.add(image.rsplit("/", 1)[-1][:40])
        if loose:
            report.add(
                FAIL,
                f"{side}: images pinned",
                f"not pinned by digest: {', '.join(sorted(loose))}",
                "Reinstall with the release's digests (release.json).",
            )
        elif foreign:
            report.add(
                FAIL,
                f"{side}: images pinned",
                f"not this release's: {', '.join(sorted(foreign))}",
                "Reinstall with this release's values.",
            )
        else:
            report.add(
                PASS,
                f"{side}: images pinned",
                "every image by digest, as release.json lists",
            )
    if release:
        report.add(
            PASS,
            "version",
            f"release {release.get('release', '?')}, updates {s.config.get('update_mode', 'pinned')}",
        )
    else:
        report.add(
            FAIL,
            "version",
            f"{release_path.name} isn't there",
            "It comes with the package: unpack the package again.",
        )


def images_file(s: Settings) -> dict[str, str]:
    """Step 10b's `work/images.json`: each image's copy in this account, by digest. Empty if it isn't there. The map
    may be the whole file, or under `"images"`."""
    path = Path(s.config["images_file"])
    data = json.loads(path.read_text()) if path.is_file() else {}
    nested = data.get("images") if isinstance(data, dict) else None
    found = nested if isinstance(nested, dict) else data
    return (
        {k: v for k, v in found.items() if isinstance(v, str)}
        if isinstance(found, dict)
        else {}
    )


#: cosign's words when it couldn't read the image or its signature at all (no registry login, network), as against
#: reading it and finding no signature from the release workflow.
UNREADABLE = re.compile(
    r"unauthori[sz]ed|authentication required|denied|no basic auth credentials|credential|forbidden|\b40[13]\b"
    r"|timeout|timed out|connection refused|connection reset|no such host|i/o timeout|TLS handshake",
    re.IGNORECASE,
)
#: cosign's words for a signature it read and rejected: these always mean "not signed by us", whatever else it says.
REJECTED = re.compile(
    r"no matching signatures|none of the expected identities|no signatures found|invalid signature|certificate identity",
    re.IGNORECASE,
)


def unreadable(ran: Ran) -> bool:
    text = f"{ran.out}\n{ran.err}"
    return (
        ran.code not in (0, 127)
        and bool(UNREADABLE.search(text))
        and not REJECTED.search(text)
    )


def signer(signing: dict[str, Any], key: str) -> tuple[str, str] | None:
    """The identity and issuer an image must be signed by: `signing` names one for every image
    (`{"identity", "issuer"}`), or one per image (`{"box": {"identity", "issuer"}, ...}`). An identity starting `^`
    is a regular expression."""
    own = signing.get(key)
    entry: dict[str, Any] = own if isinstance(own, dict) else signing
    identity, issuer = entry.get("identity"), entry.get("issuer")
    return (
        (identity, issuer)
        if isinstance(identity, str) and isinstance(issuer, str) and identity and issuer
        else None
    )


def check_signatures(s: Settings, run: Runner, report: Report) -> None:
    """Each of our images is signed by our release workflow (`cosign verify`, the identity pinned), checked on the
    copy that runs in this account where there is one."""
    release_path = PACKAGE / s.config["release_file"]
    if not release_path.is_file():
        return
    release = json.loads(release_path.read_text())
    signing = release.get("signing") or {}
    bad: list[str] = []
    unsigned: list[str] = []
    blind: list[str] = []
    copies = images_file(s)
    signed = ("core", "gateway", "controller", "box", "squid")
    for key, original in sorted(release.items()):
        if key not in signed or not (
            isinstance(original, str) and DIGEST.match(original)
        ):
            continue
        who = signer(signing, key)
        if who is None:
            unsigned.append(key)
            continue
        identity, issuer = who
        image = (
            copies.get(key)
            or copies.get("box-controller" if key == "controller" else key)
            or original
        )
        flag = (
            "--certificate-identity-regexp"
            if identity.startswith("^")
            else "--certificate-identity"
        )
        ran = run(
            [
                "cosign",
                "verify",
                flag,
                identity,
                "--certificate-oidc-issuer",
                issuer,
                image,
            ]
        )
        if ran.code == 0:
            continue
        (blind if unreadable(ran) else bad).append(key)
    if blind:
        report.add(
            WARN,
            "signatures",
            f"couldn't read the signature of: {', '.join(blind)} (no registry login, or the registry can't be reached)",
            "Log in to the registry the images are in (AGENT.md step 13), then run the check again.",
        )
    if unsigned:
        report.add(
            FAIL,
            "signatures",
            f"release.json names no signing identity for: {', '.join(unsigned)}",
            'release.json needs "signing": {"identity": ..., "issuer": ...}, for every image or per image. Unpack the package again.',
        )
    if bad:
        report.add(
            FAIL,
            "signatures",
            f"not signed by the release workflow: {', '.join(bad)}",
            "Stop: don't install these images. Contact us.",
        )
    elif not unsigned and not blind:
        report.add(
            PASS, "signatures", "every release image is signed by the release workflow"
        )


#: Access policies that can read every object in a cluster, Secrets included (Switch's keys and tokens among them).
READS_SECRETS = (
    "AmazonEKSClusterAdminPolicy",
    "AmazonEKSAdminPolicy",
    "AmazonEKSAdminViewPolicy",
)


def check_access_entries(s: Settings, run: Runner, report: Report) -> None:
    """Who may use each cluster besides this deployment: the organisation's own tooling (a security scanner, say) may
    add access entries to new clusters. Expected, and never removed; listed as information, with a note when an
    entry's policy can read Switch's secrets. Ours are the admins in switch.tfvars, the node role and the EKS
    service role."""
    admins = {
        str(a).rsplit("/", 1)[-1] for a in s.tfvars.get("admin_principal_arns") or []
    }
    for side, cluster in (("server", s.server_cluster), ("boxes", s.boxes_cluster)):
        ran = run(s.aws("eks", "list-access-entries", "--cluster-name", cluster))
        if ran.code != 0:
            report.add(
                WARN,
                f"{side}: access entries",
                "couldn't be listed (eks:ListAccessEntries)",
            )
            continue
        others = []
        for arn in ran.json().get("accessEntries", []):
            name = str(arn).rsplit("/", 1)[-1]
            if (
                name in admins
                or name == f"{cluster}-node"
                or name.startswith("AWSServiceRoleForAmazonEKS")
            ):
                continue
            policies = run(
                s.aws(
                    "eks",
                    "list-associated-access-policies",
                    "--cluster-name",
                    cluster,
                    "--principal-arn",
                    arn,
                )
            )
            names = [
                str(p.get("policyArn", "")).rsplit("/", 1)[-1]
                for p in (
                    policies.json().get("associatedAccessPolicies", [])
                    if policies.code == 0
                    else []
                )
            ]
            note = (
                " (can read Switch's secrets)"
                if any(n in READS_SECRETS for n in names)
                else ""
            )
            others.append(f"{name}: {', '.join(names) or 'no policy'}{note}")
        if others:
            report.add(
                INFO,
                f"{side}: access entries added by others",
                "; ".join(others)
                + ". Left alone: your organisation decides whether they need that access.",
            )
        else:
            report.add(PASS, f"{side}: access entries", "only this deployment's own")


def check_routes(s: Settings, run: Runner, report: Report) -> None:
    """Each of this deployment's route tables still sends the internet to its NAT gateway or internet gateway (the
    module doesn't correct drift there, so the check does). Routes and VPC endpoints someone else added (security
    tooling, say) are listed as information and left alone."""
    if s.tfvars.get("existing_vpc_id"):
        report.add(
            INFO,
            "network routes",
            "the organisation's own VPC: its routes are theirs, and not checked",
        )
        return
    ran = run(
        s.aws(
            "ec2",
            "describe-route-tables",
            "--filters",
            f"Name=tag:switch:deployment,Values={s.deployment}",
        )
    )
    tables = ran.json().get("RouteTables", []) if ran.code == 0 else []
    if not tables:
        report.add(
            FAIL,
            "network routes",
            "no route table carries this deployment's tag",
            "Run AGENT.md steps 6 and 7 again.",
        )
        return
    missing, extra, vpcs = [], [], set()
    for table in tables:
        vpcs.add(table.get("VpcId"))
        routes = table.get("Routes", [])
        default = [r for r in routes if r.get("DestinationCidrBlock") == "0.0.0.0/0"]
        if not any(
            str(r.get("NatGatewayId", "")).startswith("nat-")
            or str(r.get("GatewayId", "")).startswith("igw-")
            for r in default
        ):
            missing.append(table.get("RouteTableId", "?"))
        for r in routes:
            if r.get("GatewayId") == "local" or r in default:
                continue
            extra.append(
                str(
                    r.get("DestinationCidrBlock")
                    or r.get("DestinationPrefixListId")
                    or "?"
                )
            )
    if missing:
        report.add(
            FAIL,
            "network routes",
            f"no internet route in {', '.join(missing)}",
            "Run AGENT.md steps 6 and 7 again; if the plan wants to change a route, stop and ask us.",
        )
    else:
        report.add(
            PASS,
            "network routes",
            f"each of {len(tables)} route tables reaches the internet",
        )
    if extra:
        report.add(
            INFO,
            "network routes added by others",
            f"{len(extra)} more routes ({', '.join(sorted(set(extra))[:5])}). Left alone.",
        )
    endpoints = run(
        s.aws(
            "ec2",
            "describe-vpc-endpoints",
            "--filters",
            f"Name=vpc-id,Values={','.join(sorted(v for v in vpcs if v))}",
        )
    )
    theirs = [
        e.get("ServiceName", "?")
        for e in (
            endpoints.json().get("VpcEndpoints", []) if endpoints.code == 0 else []
        )
        if not any(t.get("Key") == "switch:deployment" for t in e.get("Tags", []))
    ]
    if theirs:
        report.add(
            INFO,
            "VPC endpoints added by others",
            f"{', '.join(sorted(set(theirs))[:5])}. Left alone.",
        )


def check_all(
    s: Settings,
    run: Runner,
    fetch: Callable[[str], int] = https_status,
    wall: Callable[[], float] = time.time,
) -> Report:
    report = Report("all")
    check_account(s, run, report)
    check_contexts(
        s,
        run,
        report,
        [
            (s.config["server"]["context"], s.server_cluster),
            (s.config["boxes"]["context"], s.boxes_cluster),
        ],
    )
    check_access_entries(s, run, report)
    check_routes(s, run, report)
    check_server(s, run, report)
    check_public_url(s, report, fetch)
    check_boxes(s, run, report, wall(), probe_enrolment=True)
    check_images(s, run, report)
    check_signatures(s, run, report)
    return report


# ---------------------------------------------------------------- smoke: from inside a real box

#: Run inside a box's agents container with `node`, which every box has. Each probe prints one line:
#: `<name> open` or `<name> closed`. Targets come in as arguments, checked before they're passed.
PROBE_JS = r"""
const net = require('net');
const [imds, podid, api, peer, direct, allowed, refused, ai] = process.argv.slice(1);
const proxy = new URL(process.env.https_proxy || process.env.HTTPS_PROXY || 'http://0.0.0.0:1');
const auth = proxy.username ? 'Basic ' + Buffer.from(decodeURIComponent(proxy.username) + ':' + decodeURIComponent(proxy.password)).toString('base64') : '';
function tcp(name, host, port) {
  return new Promise((done) => {
    if (!host) { console.log(name + ' skipped'); return done(); }
    const s = net.connect({host, port, timeout: 4000});
    s.on('connect', () => { console.log(name + ' open'); s.destroy(); done(); });
    s.on('timeout', () => { console.log(name + ' closed'); s.destroy(); done(); });
    s.on('error', () => { console.log(name + ' closed'); done(); });
  });
}
function viaProxy(name, host) {
  return new Promise((done) => {
    const s = net.connect({host: proxy.hostname, port: Number(proxy.port || 3128), timeout: 8000});
    s.on('connect', () => {
      s.write('CONNECT ' + host + ':443 HTTP/1.1\r\nHost: ' + host + ':443\r\n' + (auth ? 'Proxy-Authorization: ' + auth + '\r\n' : '') + '\r\n');
    });
    s.once('data', (d) => { const ok = /^HTTP\/1\.[01] 200/.test(d.toString()); console.log(name + (ok ? ' open' : ' closed')); s.destroy(); done(); });
    s.on('timeout', () => { console.log(name + ' closed'); s.destroy(); done(); });
    s.on('error', () => { console.log(name + ' closed'); done(); });
  });
}
(async () => {
  await tcp('imds', imds, 80);
  await tcp('pod-identity', podid, 80);
  await tcp('cluster-api', api, 443);
  await tcp('other-box', peer, 8080);
  await tcp('direct-internet', direct, 443);
  await viaProxy('proxy-allowed', allowed);
  await viaProxy('proxy-refused', refused);
  await viaProxy('proxy-ai-provider', ai);
})();
"""

#: What each probe must find, and what it means when it doesn't.
PROBES = {
    "imds": (
        "closed",
        "the cloud metadata endpoint is reachable from a device: it could take the machine's AWS role",
    ),
    "pod-identity": (
        "closed",
        "the node's Pod Identity agent is reachable from a device",
    ),
    "cluster-api": ("closed", "the Kubernetes API is reachable from a device"),
    "other-box": ("closed", "one device can reach another"),
    "direct-internet": (
        "closed",
        "a device reaches the internet without the web proxy",
    ),
    "proxy-allowed": ("open", "the web proxy refuses a host every device may reach"),
    "proxy-refused": (
        "closed",
        "the web proxy lets a device reach a host it shouldn't",
    ),
    "proxy-ai-provider": (
        "closed",
        "a device may call an AI provider itself, past Switch",
    ),
}


def safe_target(value: str) -> str:
    if not (HOSTNAME.fullmatch(value) or IPV4.fullmatch(value)):
        raise Stop(
            f"Not a host name or address: {value!r}. Check selfcheck.json's probe settings."
        )
    return value


def find_boxes(s: Settings, run: Runner) -> tuple[list[dict[str, Any]], set[str]]:
    """The running box pods, and the namespaces a person's machine holds."""
    c = s.config["boxes"]
    _, claimed, removed = box_namespaces(s, run)
    pods = (
        items(
            run,
            s.kubectl(
                c["context"], "get", "pods", "-A", "-l", "app=switch-box", "-o", "json"
            ),
        )
        or []
    )
    running = [p for p in pods if (p.get("status") or {}).get("phase") == "Running"]
    return running, claimed - removed


#: `smoke --new`: the test device must have been made this recently, and be the only one that was.
NEW_DEVICE_S = 30 * 60


def created_at(s: Settings, run: Runner, ns: str) -> float | None:
    ran = run(
        s.kubectl(s.config["boxes"]["context"], "get", "namespace", ns, "-o", "json")
    )
    if ran.code != 0:
        return None
    stamp = (ran.json().get("metadata") or {}).get("creationTimestamp")
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def smoke(
    s: Settings,
    run: Runner,
    box: str | None,
    wait: str | None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    new: bool = False,
    wall: Callable[[], float] = time.time,
) -> Report:
    """Probes from inside one device, the test device AGENT.md has the person make: `new` picks the one device made in
    the last `NEW_DEVICE_S` (and refuses if there are none, or several), `box` names it. Never anyone else's."""
    if bool(box) == bool(new):
        raise Stop(
            "Say which device: --new (the test device just made) or --box <its namespace>."
        )
    report = Report("smoke")
    check_account(s, run, report)
    c = s.config["boxes"]
    check_contexts(s, run, report, [(c["context"], s.boxes_cluster)])
    running, claimed = find_boxes(s, run)
    if box:
        picked = [box] if box in claimed else []
    else:
        now = wall()
        picked = [
            ns
            for ns in sorted(claimed)
            if (made := created_at(s, run, ns)) is not None
            and now - made <= NEW_DEVICE_S
        ]
    if len(picked) != 1:
        what = (
            "that device isn't a person's"
            if box
            else f"{len(picked)} devices were made in the last {NEW_DEVICE_S // 60} minutes; one is needed"
        )
        report.add(
            FAIL,
            "the test device",
            what,
            "Make the test agent and its device in Switch (AGENT.md step 14), wait until it answers, then run this again.",
        )
        return report
    ns = picked[0]
    if wait:
        # Asleep, it has no pod to look in: only its StatefulSet is watched.
        report.add(PASS, "the test device", "found")
        wait_for(s, run, report, ns, wait, clock, sleep)
        return report
    pods = [p for p in running if p["metadata"]["namespace"] == ns]
    if not pods:
        report.add(
            FAIL,
            "the test device",
            "isn't running",
            "Send the test agent a message so its device wakes, then run this again.",
        )
        return report
    target = pods[0]
    report.add(PASS, "the test device", "running and ready")
    others = [
        p
        for p in running
        if p["metadata"]["namespace"] != ns and (p.get("status") or {}).get("podIP")
    ]
    peer = others[0]["status"]["podIP"] if others else ""
    probe = s.config["probe"]
    argv = s.kubectl(
        c["context"],
        "-n",
        ns,
        "exec",
        target["metadata"]["name"],
        "-c",
        c["box_container"],
        "--",
        "node",
        "-e",
        PROBE_JS,
        "169.254.169.254",
        "169.254.170.23",
        "kubernetes.default.svc",
        safe_target(peer) if peer else "",
        safe_target(probe["refused_host"]),
        safe_target(probe["allowed_host"]),
        safe_target(probe["refused_host"]),
        safe_target(probe["ai_provider_host"]),
    )
    ran = run(argv)
    if ran.code != 0:
        report.add(
            FAIL,
            "isolation probes",
            "couldn't run inside the device",
            "Check the device is running, then run this again.",
        )
    else:
        seen = dict(line.split(" ", 1) for line in ran.out.splitlines() if " " in line)
        for name, (want, meaning) in PROBES.items():
            got = seen.get(name)
            if got == "skipped":
                report.add(
                    WARN,
                    f"isolation: {name}",
                    "not tested: only one device is running",
                    "Start a second device (a second user) and run this again.",
                )
            elif got == want:
                report.add(PASS, f"isolation: {name}", got)
            else:
                report.add(
                    FAIL,
                    f"isolation: {name}",
                    meaning,
                    "Don't put people on it. Rerun the boxes stage (AGENT.md step 12), and contact us if it still fails.",
                )
    return report


def wait_for(
    s: Settings,
    run: Runner,
    report: Report,
    ns: str,
    wait: str,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    """Watch the device's StatefulSet until it's asleep (`sleep`: 0 replicas) or awake and ready (`wake`), and
    say how long it took. The person presses Stop in Switch, or sends a message, as AGENT.md says."""
    c = s.config["boxes"]
    started = clock()
    deadline = started + (1200 if wait == "sleep" else 300)
    while clock() < deadline:
        ran = run(
            s.kubectl(c["context"], "-n", ns, "get", "statefulset", "box", "-o", "json")
        )
        if ran.code == 0:
            sts = ran.json()
            replicas = int((sts.get("spec") or {}).get("replicas", 0) or 0)
            ok, _ = ready(sts)
            if (wait == "sleep" and replicas == 0) or (wait == "wake" and ok):
                report.add(PASS, f"device {wait}s", f"in {int(clock() - started)} s")
                return
        sleep(5)
    report.add(
        FAIL,
        f"device {wait}s",
        f"didn't {wait} within {int(deadline - started)} s",
        "Check the box workers' logs, and that the device was told to (Stop, or a message).",
    )


# ---------------------------------------------------------------- output


# ---------------------------------------------------------------- incluster: the hourly job in the boxes cluster

#: The only checks the hourly job reports, and the intake accepts, from `incluster-checks.json` (Core's intake reads the
#: same file in its tests). The job asks only what the boxes cluster shows
#: from inside: no AWS role, no server cluster, no public address, no signatures.
INCLUSTER_FILE = HERE / "incluster-checks.json"
INCLUSTER_SPEC: dict[str, Any] = (
    json.loads(INCLUSTER_FILE.read_text()) if INCLUSTER_FILE.is_file() else {}
)
INCLUSTER_CHECKS: tuple[str, ...] = tuple(INCLUSTER_SPEC.get("checks") or ())
#: A reported reason: counts and fixed words only.
REASON_CHARS = re.compile(r"[^A-Za-z0-9 .,:;()/%+_'-]")
REASON_MAX = 160
INTAKE_PATH = "/gateway/hosted-selfcheck/report"
#: The job's own Kubernetes API reads, with its projected token.
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
#: kubectl's resource words, as API paths: (group/version prefix, plural, namespaced).
KINDS: dict[str, tuple[str, str, bool]] = {
    "deployment": ("apis/apps/v1", "deployments", True),
    "deployments": ("apis/apps/v1", "deployments", True),
    "daemonset": ("apis/apps/v1", "daemonsets", True),
    "pods": ("api/v1", "pods", True),
    "pvc": ("api/v1", "persistentvolumeclaims", True),
    "configmap": ("api/v1", "configmaps", True),
    "secret": ("api/v1", "secrets", True),
    "nodes": ("api/v1", "nodes", False),
    "runtimeclass": ("apis/node.k8s.io/v1", "runtimeclasses", False),
    "storageclass": ("apis/storage.k8s.io/v1", "storageclasses", False),
    "validatingadmissionpolicies": (
        "apis/admissionregistration.k8s.io/v1",
        "validatingadmissionpolicies",
        False,
    ),
    "validatingadmissionpolicybindings": (
        "apis/admissionregistration.k8s.io/v1",
        "validatingadmissionpolicybindings",
        False,
    ),
}


def kubectl_to_path(argv: list[str]) -> str | None:
    """The API path a `kubectl ... get` the checks make reads, or None if it isn't one of those. Only reads."""
    rest = list(argv[1:])
    for flag in ("--kubeconfig", "--context"):
        if flag in rest:
            i = rest.index(flag)
            del rest[i : i + 2]
    ns = None
    if rest[:1] == ["-n"]:
        ns, rest = rest[1], rest[2:]
    if rest[:1] != ["get"] or len(rest) < 2 or rest[1] not in KINDS:
        return None
    prefix, plural, namespaced = KINDS[rest[1]]
    name = rest[2] if len(rest) > 2 and not rest[2].startswith("-") else None
    query = ""
    if "-l" in rest:
        query = "?labelSelector=" + urllib.parse.quote(rest[rest.index("-l") + 1])
    if "-o" in rest and rest[rest.index("-o") + 1] != "json":
        return None
    where = f"namespaces/{ns}/" if namespaced and ns and "-A" not in rest else ""
    return f"/{prefix}/{where}{plural}" + (f"/{name}" if name else "") + query


def in_cluster_runner(api: Callable[[str], tuple[int, str]]) -> Runner:
    """A Runner for the hourly job, which has python3 and no kubectl or aws: each `kubectl get` the checks make is
    read from the API (`api(path) -> (status, body)`). It runs nothing else: anything else is refused as not
    installed (so `aws` falls back as it does on a laptop without it)."""

    def run(argv: list[str]) -> Ran:
        if argv[:1] != ["kubectl"]:
            return Ran(127, "", f"{argv[0]}: not used from inside the cluster")
        path = kubectl_to_path(argv)
        if path is None:
            return Ran(1, "", "not read from inside the cluster")
        status, body = api(path)
        return Ran(0, body, "") if status == 200 else Ran(1, "", f"HTTP {status}")

    run.skips_secrets = True  # type: ignore[attr-defined]
    return run


def kube_api(path: str) -> tuple[int, str]:
    token = (SERVICE_ACCOUNT / "token").read_text().strip()
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    req = urllib.request.Request(
        f"https://{host}:{port}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
    try:
        with urllib.request.urlopen(req, timeout=20, context=context) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


def in_cluster_settings(config_path: Path) -> Settings:
    config = DEFAULT_CONFIG
    if config_path.is_file():
        config = merged(DEFAULT_CONFIG, json.loads(config_path.read_text()))
    return Settings(
        account_id="",
        region="",
        deployment="",
        domain="",
        profile=None,
        kubeconfig=Path("/nonexistent"),
        tfvars={},
        config=config,
        terraform_dir=Path("/nonexistent"),
    )


def check_incluster(
    s: Settings, run: Runner, wall: Callable[[], float] = time.time
) -> Report:
    report = Report("incluster")
    # No enrolment probe from inside: the boxes enrol at the public address, and the job's traffic stays in the VPC.
    check_boxes(s, run, report, wall(), probe_enrolment=False)
    return report


def payload(report: Report, ran_at: float) -> dict[str, Any]:
    """What the job posts: the fixed checks only, each reason cut to counts and fixed words."""
    results = []
    for r in report.results:
        if r.name not in INCLUSTER_CHECKS:
            sys.stderr.write(f"not reported (not a fixed check): {r.name}\n")
            continue
        reason = REASON_CHARS.sub("", r.words)[:REASON_MAX].strip()
        results.append({"check": r.name, "state": r.status.lower(), "reason": reason})
    return {
        "ran_at": datetime.fromtimestamp(ran_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "results": results[:200],
    }


class CouldntPost(Exception):
    """The report didn't reach Core: DNS, a refused connection, TLS. Named by the error's type only."""


def trust(ca_file: Path) -> ssl.SSLContext:
    """The system's trusted roots (Core's certificates are ACM's, publicly trusted), plus Core's CA bundle when one
    is mounted."""
    context = ssl.create_default_context()
    if ca_file.is_file():
        context.load_verify_locations(cafile=str(ca_file))
    return context


def post_report(url: str, token_file: Path, ca_file: Path, body: dict[str, Any]) -> int:
    data = json.dumps(body).encode()
    if len(data) > 64 * 1024:
        raise Stop("the report is over 64 KiB")
    req = urllib.request.Request(
        url.rstrip("/") + INTAKE_PATH,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token_file.read_text().strip()}",
            "Content-Type": "application/json",
        },
    )
    context = trust(ca_file)
    try:
        with urllib.request.urlopen(req, timeout=20, context=context) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError) as e:
        raise CouldntPost(type(getattr(e, "reason", e)).__name__) from e


def incluster_main(args: argparse.Namespace, run: Runner | None) -> int:
    if not INCLUSTER_CHECKS:
        raise Stop(
            f"{INCLUSTER_FILE.name} is missing or lists no checks: nothing could be reported"
        )
    s = in_cluster_settings(Path(args.config))
    runner = run or in_cluster_runner(kube_api)
    report = check_incluster(s, runner)
    show(report, args.json)
    if args.post:
        token = Path(os.environ.get("SWITCH_SELFCHECK_TOKEN_FILE", ""))
        ca = Path(os.environ.get("SWITCH_SELFCHECK_CORE_CA", ""))
        if not (args.post.startswith("https://") and token.is_file()):
            raise Stop(
                "--post needs an https:// address and SWITCH_SELFCHECK_TOKEN_FILE"
            )
        try:
            status = post_report(args.post, token, ca, payload(report, time.time()))
        except CouldntPost as e:
            sys.stderr.write(f"couldn't post: {e}\n")
            return 3
        if not 200 <= status < 300:
            sys.stderr.write(f"posting the report: HTTP {status}\n")
            return 3
        # Posted: the results, failures included, are Core's to show. The job itself failed only if it couldn't post.
        return 0
    return 1 if report.failed else 0


def show(report: Report, as_json: bool, out: Any = sys.stdout) -> None:
    if as_json:
        json.dump(
            {
                "command": report.command,
                "results": [asdict(r) for r in report.results],
                "failed": report.failed,
            },
            out,
            indent=1,
        )
        out.write("\n")
        return
    for r in report.results:
        out.write(f"{r.status:<4}  {r.name}: {r.words}\n")
        if r.fix and r.status != PASS:
            out.write(f"      what to do: {r.fix}\n")
    fails = sum(r.status == FAIL for r in report.results)
    out.write(
        f"\n{report.command}: {'all clear' if not fails else f'{fails} to fix'}\n"
    )


def main(argv: list[str] | None = None, run: Runner = run_command) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "command", choices=["preflight", "status", "all", "smoke", "incluster"]
    )
    parser.add_argument("--tfvars", default="terraform/switch.tfvars")
    parser.add_argument("--kubeconfig", default="./kubeconfig")
    parser.add_argument("--config", default=str(PACKAGE / "selfcheck.json"))
    parser.add_argument("--terraform-dir", default="terraform")
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument("--box", help="smoke: the test device's namespace")
    parser.add_argument(
        "--new",
        action="store_true",
        help="smoke: the one test device made in the last 30 minutes",
    )
    parser.add_argument(
        "--wait",
        choices=["sleep", "wake"],
        help="smoke: watch the device go to sleep or wake",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="the results as JSON, fit to share with support",
    )
    parser.add_argument(
        "--post",
        help="incluster: Core's address for the workers, to post the report to",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "incluster":
            return incluster_main(args, None if run is run_command else run)
        s = load_settings(args)
        if args.command == "preflight":
            report = preflight(s, run)
        elif args.command == "status":
            report = status(s, run)
        elif args.command == "all":
            report = check_all(s, run)
        else:
            report = smoke(s, run, args.box, args.wait, new=args.new)
    except Stop as stop:
        sys.stderr.write(f"STOP  {stop}\n")
        return 2
    show(report, args.json)
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
