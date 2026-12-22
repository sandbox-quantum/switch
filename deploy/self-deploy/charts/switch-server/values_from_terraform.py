#!/usr/bin/env python3
"""switch-server's values for one install, from the Terraform module's outputs, the release's release.json and the
first admin's e-mail address. Writes JSON (which Helm reads as YAML). Nothing secret goes in or comes out: the outputs
are non-secret, and every credential reaches the cluster through External Secrets.

    terraform output -json > tf.json
    python3 values_from_terraform.py --terraform tf.json --release release.json \
        --admin-email admin@example.com --image-registry <account>.dkr.ecr.<region>.amazonaws.com \
        --internal-alb-security-group sg-... > switch-server.values.json
    helm install switch-server ./switch-server -n switch -f switch-server.values.json

Images: the release's digests, in the install's own ECR (`<registry>/switch-<deployment>/<name>`), where AGENT.md
copies them by digest. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

DIGEST = re.compile(r"@(sha256:[0-9a-f]{64})$")


def output(tf: dict[str, Any], name: str) -> Any:
    """One output's value from `terraform output -json` (`{name: {value, type, sensitive}}`)."""
    if name not in tf:
        raise SystemExit(
            f"terraform output has no {name!r}: is this the Switch module's state?"
        )
    entry = tf[name]
    if entry.get("sensitive"):
        raise SystemExit(
            f"terraform output {name!r} is sensitive: switch-server never takes a secret"
        )
    return entry["value"]


def image(
    registry: str, deployment: str, name: str, release: dict[str, Any], key: str
) -> str:
    found = DIGEST.search(str(release.get(key) or ""))
    if found is None:
        raise SystemExit(f"release.json's {key!r} isn't pinned by digest")
    return f"{registry.rstrip('/')}/switch-{deployment}/{name}@{found.group(1)}"


def values(
    tf: dict[str, Any],
    release: dict[str, Any],
    admin_email: str,
    registry: str,
    security_group: str | None,
    selfcheck: bool = False,
    update_mode: str = "pinned",
) -> dict[str, Any]:
    deployment = output(tf, "deployment_name")
    url = output(tf, "server_url")
    host = url.removeprefix("https://")
    db = output(tf, "db_endpoint")
    internal: dict[str, Any] = {"host": output(tf, "boxes_api_host")}
    if security_group:
        internal["securityGroupId"] = security_group
    else:
        internal["openToVpc"] = True
    # The internal load balancer in its own subnets (Terraform's internal_alb_subnet_ids), so the box cluster's
    # NetworkPolicies can name its addresses by those subnets' ranges.
    subnets = tf.get("internal_alb_subnet_ids", {}).get("value")
    if subnets:
        if tf["internal_alb_subnet_ids"].get("sensitive"):
            raise SystemExit(
                "terraform output 'internal_alb_subnet_ids' is sensitive: switch-server never takes a secret"
            )
        if not all(isinstance(s, str) and s.startswith("subnet-") for s in subnets):
            raise SystemExit(
                "terraform output 'internal_alb_subnet_ids' isn't a list of subnet ids"
            )
        internal["annotations"] = {
            "alb.ingress.kubernetes.io/subnets": ",".join(subnets)
        }
    # The cluster page's account line: the alias and the id's last 4 digits only, never the full id.
    hosted_more: dict[str, str] = {}
    last4 = tf.get("aws_account_last4", {}).get("value")
    if last4 is not None:
        if not (isinstance(last4, str) and len(last4) == 4 and last4.isdigit()):
            raise SystemExit("terraform output 'aws_account_last4' must be 4 digits")
        hosted_more["awsAccountLast4"] = last4
    alias = tf.get("account_alias", {}).get("value")
    if alias:
        hosted_more["awsAccountAlias"] = alias
    hosted_more["awsRegion"] = output(tf, "region")
    # The cost card reads Cost Explorer filtered on the deployment's own tag (switch:deployment = its name).
    hosted_more["costDeploymentTag"] = deployment
    # Whether an alert e-mail is set, never the address; without the output, not set.
    alert = tf.get("alert_target_set", {}).get("value", False)
    if not isinstance(alert, bool):
        raise SystemExit("terraform output 'alert_target_set' must be true or false")
    hosted_more["alertTargetSet"] = "true" if alert else "false"
    hosted_more["boxUpdateMode"] = update_mode
    keys: dict[str, str] = {}
    if selfcheck:
        # The cluster dashboard's self-check report: only with a Core that has the intake (it refuses an unknown
        # controller.json key), and only once Terraform has made the token.
        names = output(tf, "secret_names")
        if "shared/selfcheck-token" not in names:
            raise SystemExit(
                "--selfcheck: terraform's secret_names has no shared/selfcheck-token yet"
            )
        keys["selfcheckToken"] = "shared/selfcheck-token"
    return {
        "release": release["release"],
        "deployment": deployment,
        "adminEmail": admin_email,
        "externalSecrets": {
            "store": {"region": output(tf, "region")},
            "dbOwner": {"key": output(tf, "db_master_secret_arn")},
            **({"keys": keys} if keys else {}),
        },
        "ingress": {
            "certificateArn": output(tf, "certificate_arn"),
            "internal": internal,
        },
        "switch": {
            "switchCore": {
                "image": image(registry, deployment, "switch-core", release, "core"),
                "gatewayPublicUrl": url,
                **({"hostedMore": hosted_more} if hosted_more else {}),
            },
            "gateway": {
                "image": image(registry, deployment, "gateway", release, "gateway")
            },
            "clientIdentity": {"serverName": host},
            "postgresql": {
                "owner": {"username": output(tf, "db_owner_username")},
                "external": {"host": db["host"], "port": int(db["port"])},
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--terraform", type=Path, required=True, help="`terraform output -json`, saved"
    )
    parser.add_argument(
        "--release", type=Path, required=True, help="the release's release.json"
    )
    parser.add_argument("--admin-email", required=True)
    parser.add_argument(
        "--image-registry",
        required=True,
        help="<account>.dkr.ecr.<region>.amazonaws.com",
    )
    parser.add_argument(
        "--internal-alb-security-group",
        help="the security group admitting only the box cluster's system nodes; without it, the whole VPC may reach "
        "the internal load balancer",
    )
    parser.add_argument(
        "--selfcheck",
        action="store_true",
        help="turn on the self-check report's token (controller.json selfcheck_token): only with a Core that has the "
        "intake, and once Terraform's secret_names has shared/selfcheck-token",
    )
    parser.add_argument(
        "--box-update-mode",
        choices=("pinned", "automatic"),
        default="pinned",
        help="how box images are updated, shown on the cluster page (default pinned)",
    )
    args = parser.parse_args(argv)
    result = values(
        json.loads(args.terraform.read_text()),
        json.loads(args.release.read_text()),
        args.admin_email,
        args.image_registry,
        args.internal_alb_security_group,
        args.selfcheck,
        args.box_update_mode,
    )
    json.dump(result, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
