#!/usr/bin/env python3
"""Writes the switch-boxes values for one deployment from Terraform's outputs and release.json: nothing typed by hand,
nothing secret (Terraform's outputs are non-secret; the tokens stay in Secrets Manager).

    terraform output -json > outputs.json        # in the deployment's Terraform folder
    python3 -I tools/values_from_terraform.py outputs.json release.json images.json core-ca.pem > values-<dep>.yaml
    # -n kube-system holds only Helm's release record: the chart makes switch-hosted (and its other namespaces) itself.
    helm upgrade --install switch-boxes <chart> -n kube-system -f values-<dep>.yaml --kubeconfig "$KC"

- `release.json`: `{release, core, gateway, controller (or box-controller), box, squid, ...}`, each repo@sha256.
- `images.json`: where each image was copied in this account's ECR, by digest: `{"controller": "<ecr>/...@sha256:...",
  "box": ..., "squid": ..., "pause": ...}`. (The node gate stays off: see below.) Each digest must equal
  release.json's for that image, so a copy can't swap an image.
- `core-ca.pem`: the public CA bundle that signs Core's box-facing certificate (Amazon's roots for ACM).

Refuses, rather than guesses, when an output is missing or doesn't match what the chart and the controller fix
(the box machines' label and taint).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

DIGEST = re.compile(r"^[a-z0-9][a-z0-9./_:-]*@sha256:([0-9a-f]{64})$")
FIXED_SELECTOR = {"switch.dev/pool": "agents"}
FIXED_TAINT = {"key": "switch.dev/pool", "value": "agents", "effect": "NoSchedule"}
SECRET_NAME = re.compile(r"^switch/([a-z0-9-]+)/shared/[a-z0-9-]+$")


class Refused(Exception):
    pass


def output(outputs: dict, *names: str, required: bool = True):
    for name in names:
        if name in outputs:
            return (
                outputs[name]["value"]
                if isinstance(outputs[name], dict) and "value" in outputs[name]
                else outputs[name]
            )
    if required:
        raise Refused(f"Terraform output {' or '.join(names)} is missing")
    return None


def as_list(value) -> list[str]:
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


def digest_of(image: str, what: str) -> str:
    m = DIGEST.match(image or "")
    if not m:
        raise Refused(f"{what} must be an image pinned by digest, got {image!r}")
    return m.group(1)


def values(outputs: dict, release: dict, images: dict, ca: str) -> dict:
    # The release's name: the operator names each box's image by it (config `releases`), which Core shows as the box
    # version on the cluster page and in device facts. Without it every box's version reads as unknown.
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,32}", str(release.get("release", ""))):
        raise Refused(
            'release.json needs its release name ("release": letters, digits and . _ + -, at most 32)'
        )
    if not ca.strip().startswith("-----BEGIN CERTIFICATE-----"):
        raise Refused("core-ca.pem must be a PEM certificate bundle")
    # Images: this account's copies, each the same digest as the release's.
    names = {
        "controller": release.get("controller") or release.get("box-controller"),
        "box": release.get("box"),
        "squid": release.get("squid"),
    }
    for key, original in names.items():
        if digest_of(images.get(key, ""), f"images.json {key}") != digest_of(
            original or "", f"release.json {key}"
        ):
            raise Refused(f"images.json {key} is not release.json's digest")
    digest_of(images.get("pause", ""), "images.json pause")
    selector = output(outputs, "box_node_selector")
    toleration = output(outputs, "box_node_toleration", "box_node_taint")
    # The box machines' labels must include the operator's (other labels, such as the node gate's level, are fine:
    # the chart still selects on switch.dev/pool=agents alone).
    if not isinstance(selector, dict) or any(
        selector.get(k) != v for k, v in FIXED_SELECTOR.items()
    ):
        raise Refused(
            f"box_node_selector must include {FIXED_SELECTOR} (the operator schedules boxes there), got {selector}"
        )
    if {k: toleration.get(k) for k in FIXED_TAINT} != FIXED_TAINT:
        raise Refused(f"box_node_toleration must match {FIXED_TAINT}, got {toleration}")
    host = output(outputs, "boxes_api_host")
    box_url = output(outputs, "server_url")
    if (
        not re.fullmatch(r"https://[a-z0-9.-]{1,253}", box_url or "")
        or box_url == f"https://{host}"
    ):
        raise Refused(
            f"server_url must be Core's public https URL, not boxes-api, got {box_url!r}"
        )
    if not re.fullmatch(r"[a-z0-9.-]{1,253}", host or ""):
        raise Refused(f"boxes_api_host must be a host name, got {host!r}")
    secret_names = output(outputs, "secret_names")
    deployments = {
        m.group(1) for n in secret_names.values() if (m := SECRET_NAME.match(n))
    }
    if len(deployments) != 1:
        raise Refused(
            f"secret_names must name exactly one deployment under switch/<d>/shared/, found {sorted(deployments)}"
        )
    keys = {
        "controllerToken": "shared/controller-token",
        "provisionerToken": "shared/provisioner-token",
        "reaperToken": "shared/reaper-token",
        "removerToken": "shared/remover-token",
    }
    for value in keys.values():
        if value not in secret_names:
            raise Refused(f"secret_names has no {value}")
    operator_token = (
        "shared/operator-token" if "shared/operator-token" in secret_names else ""
    )
    # The node gate stays off until it has its own test on our squid: box machines started with its taint would then
    # never be untainted, and no box would ever start.
    if output(outputs, "box_node_gate_taint", required=False):
        raise Refused(
            "Terraform starts box machines tainted switch.dev/gate1=pending, but the node gate is off: "
            "drop the taint in Terraform for this run (never by hand)"
        )
    gate = False
    out = {
        "release": {
            k: release.get(k, "")
            for k in (
                "release",
                "core",
                "gateway",
                "box",
                "squid",
                "min_core_for_operator",
            )
        }
        | {
            "controller": images["controller"],
            "box": images["box"],
            "squid": images["squid"],
        },
        "extra_images": {"pause": images["pause"]},
        "region": output(outputs, "region"),
        "boxes_cluster_name": output(outputs, "boxes_cluster_name"),
        "server_url": f"https://{host}",
        # Each box enrols against Core's full API on its public name, through squid; never boxes-api.
        "box": {"serverUrl": box_url},
        "image_registry": output(outputs, "image_registry", required=False) or "",
        "pod_identity_roles": output(outputs, "pod_identity_roles", required=False)
        or {},
        "deployment": deployments.pop(),
        "externalSecrets": {
            "keys": keys
            | {
                "operatorToken": operator_token,
                # The hourly self-check, once Terraform has made its token (and Core has the intake that takes it).
                "selfcheckToken": "shared/selfcheck-token"
                if "shared/selfcheck-token" in secret_names
                else "",
            }
        },
        "selfcheck": {
            "enabled": "shared/selfcheck-token" in secret_names,
            # Where the hourly job may go on 443: the VPC's private subnets (the Kubernetes API's private endpoint)
            # and the internal ALB's subnets (Core's address for the workers). Nothing public.
            "egressCidrs": as_list(
                output(outputs, "private_subnet_cidrs", required=False)
            )
            + as_list(output(outputs, "internal_alb_subnet_cidrs", "boxes_api_cidrs")),
        },
        "coreCA": {"bundle": ca},
        "operator": {
            "server_host": host,
            "server_cidrs": output(
                outputs, "internal_alb_subnet_cidrs", "boxes_api_cidrs"
            ),
            "zones": output(outputs, "box_zones", "availability_zones"),
        },
        "squid": {"cluster_ip": output(outputs, "squid_cluster_ip")},
        "workers": {"restart": bool(operator_token)},
        "drain": {"enabled": bool(operator_token)},
        "nodeGate": {"enabled": gate},
    }
    if gate:
        out["extra_images"]["gate_alpine"] = images["alpine"]
    # The boxes' disks on the deployment's own KMS key (Terraform v6.10+, which also lets the EBS CSI role use it).
    # Without the output: the account's default EBS key. A StorageClass's parameters never change once made, so this
    # must be the same on every upgrade.
    kms = output(
        outputs, "volume_kms_key_arn", "gp3_storage_class_kms_key_arn", required=False
    )
    if kms:
        if not re.fullmatch(
            r"arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]{36}", kms
        ):
            raise Refused(f"volume_kms_key_arn must be a KMS key ARN, got {kms!r}")
        out["storageClass"] = {"kmsKeyId": kms}
    if isinstance(out["operator"]["server_cidrs"], str):
        out["operator"]["server_cidrs"] = [out["operator"]["server_cidrs"]]
    # The operator's own rule (server_endpoint.server_cidrs): 1 to 4 private ranges, each /24 or narrower.
    cidrs = out["operator"]["server_cidrs"]
    if not 1 <= len(cidrs) <= 4 or any(int(c.split("/")[1]) < 24 for c in cidrs):
        raise Refused(
            f"server_cidrs must be 1 to 4 ranges of /24 or narrower (what boxes_api_host resolves to), got "
            f"{cidrs}: Terraform's internal_alb_subnet_cidrs (the internal ALB's own subnets)"
        )
    if out["selfcheck"]["enabled"] and not output(
        outputs, "private_subnet_cidrs", required=False
    ):
        raise Refused(
            "private_subnet_cidrs is missing from the Terraform outputs: the self-check job's traffic is held to the VPC "
            "with it (the Kubernetes API's private endpoint is in those subnets). Update the Terraform module."
        )
    return out


def main() -> int:
    if len(sys.argv) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    outputs, release, images = (json.loads(Path(p).read_text()) for p in sys.argv[1:4])
    try:
        result = values(outputs, release, images, Path(sys.argv[4]).read_text())
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    # JSON is YAML: helm reads it with -f.
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
