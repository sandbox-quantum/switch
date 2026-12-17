"""The system lane's workloads: Core behind TLS, its Postgres, the hosted services and what they read.

    uv run --project core python deploy/hosted/system-lane/manifests.py STATE_DIR apply   # kubectl apply
    uv run --project core python deploy/hosted/system-lane/manifests.py STATE_DIR seed    # kubectl create, once

STATE_DIR holds what one lane keeps between runs, made here on first use: a throwaway CA and Core's certificate under
it, every token and key, and `images.json` (`{"core", "controller", "stub_box", "nginx", "postgres", "squid"}`, each pinned by
digest; `stub_box_next` is the same stub built as a second image, the target of a rollout), which `lane.sh` writes
after pushing. With `rollout.json` there too (`{"urgency", "published_at", "canary"}`, written by `lane.sh rollout`),
the box operator's `image` is `stub_box_next`, `stub_box` stays allowed for the boxes made before, and Core's
`HOSTED_BOX_UPDATE` names the update. Everything is placeholder material for a local cluster and never leaves
it. The RBAC comes from `lane_rbac.py`; this adds the namespaces' contents.

Core runs as a pod (`switch-core` namespace) with an nginx sidecar terminating TLS, at a fixed ClusterIP so the box
operator's `server_cidrs` can name it. Its Secrets are mounted file by file (Core opens them without following a link), 0440 for its fsGroup, the form Core accepts for a
mounted Secret. The hosted services run from the controller image, each on its own account and command.
"""

from __future__ import annotations

import base64
import datetime
import ipaddress
import json
import secrets
import sys
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HOME = "switch-hosted"
CORE_NS = "switch-core"
# The services reach Core by its Service name. A box has no DNS and reaches Core through squid, by a name outside
# its NO_PROXY (`.svc`, `.cluster.local`), as a deployment's public name is: squid resolves it from its hosts file.
CORE_HOST = f"switch-core.{CORE_NS}.svc.cluster.local"
CORE_URL = f"https://{CORE_HOST}"
BOX_CORE_HOST = "switch.lane.test"
BOX_CORE_URL = f"https://{BOX_CORE_HOST}"
CORE_IP = "10.96.200.10"
SQUID_IP = "10.96.200.20"
SQUID_PORT = 3128
ZONE = "xx-lane-1a"
# Room for the `people`, `faults` and `rollout` scenarios in one run (nine boxes), the pool's one, and spare.
CEILING = 12
POOL = 1
DB_NAME = "switch"
CORE_UID = 10001
TOKENS = (
    "token",
    "provisioner_token",
    "reaper_token",
    "remover_token",
    "box_controller_token",
    "operator_token",
)
HARDENED = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}


def _b64(text: str | bytes) -> str:
    return base64.b64encode(text.encode() if isinstance(text, str) else text).decode()


def _secret(
    name: str,
    namespace: str,
    data: dict[str, str | bytes],
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"name": name, "namespace": namespace}
    if labels:
        metadata["labels"] = labels
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": metadata,
        "type": "Opaque",
        "data": {k: _b64(v) for k, v in data.items()},
    }


def _configmap(name: str, namespace: str, data: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace},
        "data": data,
    }


def _deployment(
    name: str, namespace: str, pod: dict[str, Any], labels: dict[str, str] | None = None
) -> dict[str, Any]:
    match = {"app": name}
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace, "labels": labels or match},
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": match},
            "template": {"metadata": {"labels": match}, "spec": pod},
        },
    }


def _ca_and_cert(state: Path) -> None:
    """A CA valid for the lane's lifetime and Core's certificate under it, for both of its names."""
    if (state / "ca.crt").exists():
        return
    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "switch system lane CA")]
    )
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CORE_HOST)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(CORE_HOST),
                    x509.DNSName(BOX_CORE_HOST),
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    (state / "ca.crt").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (state / "tls.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (state / "tls.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (state / "tls.key").chmod(0o600)


def _secrets(state: Path) -> dict[str, str]:
    path = state / "secrets.json"
    if path.exists():
        return dict(json.loads(path.read_text()))
    keyed_id_key = secrets.token_bytes(32)
    while keyed_id_key[-1:] in (b"\n", b"\r", b" ", b"\t"):
        keyed_id_key = secrets.token_bytes(32)
    made = {name: secrets.token_hex(24) for name in TOKENS}
    made |= {
        "db_owner_password": secrets.token_hex(16),
        "db_password": secrets.token_hex(16),
        "agent_registration_token": secrets.token_hex(24),
        "secret_key": secrets.token_hex(32),
        "controller_token_secret": secrets.token_hex(24),
        "admin_password": secrets.token_urlsafe(18),
        "keyed_id_key": keyed_id_key.hex(),
    }
    path.write_text(json.dumps(made, indent=1))
    path.chmod(0o600)
    return made


def _postgres(images: dict[str, str], s: dict[str, str]) -> list[dict[str, Any]]:
    init = (
        "#!/bin/sh\nset -eu\n"
        'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c '
        "\"CREATE ROLE switch_runtime LOGIN PASSWORD '$RUNTIME_PASSWORD' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;\"\n"
    )
    pod = {
        "containers": [
            {
                "name": "postgres",
                "image": images["postgres"],
                "args": ["-c", "fsync=off", "-c", "max_connections=200"],
                "env": [
                    {"name": "POSTGRES_USER", "value": "switch_owner"},
                    {"name": "POSTGRES_DB", "value": DB_NAME},
                    {
                        "name": "POSTGRES_PASSWORD",
                        "valueFrom": {
                            "secretKeyRef": {"name": "postgres", "key": "owner"}
                        },
                    },
                    {
                        "name": "RUNTIME_PASSWORD",
                        "valueFrom": {
                            "secretKeyRef": {"name": "postgres", "key": "runtime"}
                        },
                    },
                ],
                "ports": [{"containerPort": 5432}],
                "readinessProbe": {
                    "exec": {
                        "command": ["pg_isready", "-U", "switch_owner", "-d", DB_NAME]
                    },
                    "periodSeconds": 2,
                },
                "volumeMounts": [
                    {"name": "init", "mountPath": "/docker-entrypoint-initdb.d"},
                    {"name": "data", "mountPath": "/var/lib/postgresql/data"},
                ],
            }
        ],
        "volumes": [
            {"name": "init", "configMap": {"name": "postgres-init"}},
            {"name": "data", "emptyDir": {}},
        ],
    }
    return [
        _secret(
            "postgres",
            CORE_NS,
            {"owner": s["db_owner_password"], "runtime": s["db_password"]},
        ),
        _configmap("postgres-init", CORE_NS, {"runtime-role.sh": init}),
        _deployment("postgres", CORE_NS, pod),
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "postgres", "namespace": CORE_NS},
            "spec": {"selector": {"app": "postgres"}, "ports": [{"port": 5432}]},
        },
    ]


NGINX_CONF = """\
pid /tmp/nginx.pid;
events {}
http {
  client_body_temp_path /tmp/body;
  proxy_temp_path /tmp/proxy;
  fastcgi_temp_path /tmp/fastcgi;
  uwsgi_temp_path /tmp/uwsgi;
  scgi_temp_path /tmp/scgi;
  access_log off;
  map $http_upgrade $connection_upgrade { default upgrade; '' close; }
  server {
    listen 8443 ssl;
    ssl_certificate /etc/lane-tls/tls.crt;
    ssl_certificate_key /etc/lane-tls/tls.key;
    client_max_body_size 64m;
    location / {
      proxy_pass http://127.0.0.1:8000;
      proxy_http_version 1.1;
      proxy_set_header Host $host;
      proxy_set_header X-Forwarded-Proto https;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection $connection_upgrade;
      proxy_read_timeout 3600s;
    }
  }
}
"""


def _rollout(state: Path) -> dict[str, Any] | None:
    path = state / "rollout.json"
    return json.loads(path.read_text()) if path.exists() else None


def _core(
    images: dict[str, str], s: dict[str, str], state: Path
) -> list[dict[str, Any]]:
    controller_config = {
        "allowed_tenant_ids": ["*"],
        "allowed_user_ids": ["*"],
        **{name: s[name] for name in TOKENS},
        "agent_api_endpoint": BOX_CORE_URL,
    }
    env = {
        "DB_HOST": "postgres",
        "DB_PORT": "5432",
        "DB_NAME": DB_NAME,
        "DB_USER": "switch_runtime",
        "DB_OWNER_USER": "switch_owner",
        "ID_SERVER_NAME": "lane.invalid",
        "GATEWAY_ADMIN_EMAIL": "admin@lane.invalid",
        "FRONTEND_BASE_URL": BOX_CORE_URL,
        "GATEWAY_COOKIE_SECURE": "true",
        "GATEWAY_ALLOW_ACCOUNT_DELETION": "true",
        "FEATURE_FLAGS_ENABLED": "hosted_agents",
        "HOSTED_LAUNCH_CAPACITY": str(CEILING - 1),
        "HOSTED_BOX_CEILING": str(CEILING),
        "HOSTED_POOL_SIZE": str(POOL),
        "HOSTED_CONTROLLER_CONFIG_PATH": "/etc/switch-core-secrets/controller.json",
        "VISIBILITY_KEYED_ID_KEY_PATH": "/etc/switch-core-secrets/keyed-id.key",
        "LOG_FORMAT": "text",
    }
    rollout = _rollout(state)
    if rollout is not None:
        env["HOSTED_BOX_UPDATE"] = json.dumps(
            {
                "image": images["stub_box_next"],
                "urgency": rollout["urgency"],
                "published_at": rollout["published_at"],
            }
        )
    from_secret = {
        "DB_PASSWORD": "db_password",
        "DB_OWNER_PASSWORD": "db_owner_password",
        "AGENT_REGISTRATION_TOKEN": "agent_registration_token",
        "CONTROLLER_TOKEN_SECRET": "controller_token_secret",
        "GATEWAY_ADMIN_PASSWORD": "admin_password",
    }
    pod = {
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": CORE_UID,
            "runAsGroup": CORE_UID,
            "fsGroup": CORE_UID,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "enableServiceLinks": False,
        "containers": [
            {
                "name": "core",
                "image": images["core"],
                "env": [{"name": k, "value": v} for k, v in env.items()]
                + [
                    {
                        "name": k,
                        "valueFrom": {
                            "secretKeyRef": {"name": "switch-core-env", "key": v}
                        },
                    }
                    for k, v in from_secret.items()
                ]
                + [
                    {
                        "name": "SECRET_KEYS",
                        "valueFrom": {
                            "secretKeyRef": {
                                "name": "switch-core-env",
                                "key": "secret_keys",
                            }
                        },
                    }
                ],
                "ports": [{"containerPort": 8000}],
                "readinessProbe": {
                    "httpGet": {"path": "/health/ready", "port": 8000},
                    "periodSeconds": 3,
                    "failureThreshold": 100,
                },
                "securityContext": HARDENED,
                "volumeMounts": [
                    *(
                        {
                            "name": "secrets",
                            "mountPath": f"/etc/switch-core-secrets/{f}",
                            "subPath": f,
                            "readOnly": True,
                        }
                        for f in ("controller.json", "keyed-id.key")
                    ),
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            },
            {
                "name": "tls",
                "image": images["nginx"],
                "securityContext": HARDENED,
                "ports": [{"containerPort": 8443}],
                "volumeMounts": [
                    {
                        "name": "nginx",
                        "mountPath": "/etc/nginx/nginx.conf",
                        "subPath": "nginx.conf",
                    },
                    {"name": "tls", "mountPath": "/etc/lane-tls", "readOnly": True},
                    {"name": "nginx-tmp", "mountPath": "/tmp"},
                ],
            },
        ],
        "volumes": [
            {
                "name": "secrets",
                "secret": {"secretName": "switch-core-files", "defaultMode": 0o440},
            },
            {
                "name": "tls",
                "secret": {"secretName": "switch-core-tls", "defaultMode": 0o440},
            },
            {"name": "nginx", "configMap": {"name": "switch-core-nginx"}},
            {"name": "tmp", "emptyDir": {}},
            {"name": "nginx-tmp", "emptyDir": {}},
        ],
    }
    return [
        _secret(
            "switch-core-env",
            CORE_NS,
            {
                **{v: s[v] for v in from_secret.values()},
                "secret_keys": f"lane:{s['secret_key']}",
            },
        ),
        _secret(
            "switch-core-files",
            CORE_NS,
            {
                "controller.json": json.dumps(controller_config),
                "keyed-id.key": bytes.fromhex(s["keyed_id_key"]),
            },
        ),
        _secret(
            "switch-core-tls",
            CORE_NS,
            {
                "tls.crt": (state / "tls.crt").read_bytes(),
                "tls.key": (state / "tls.key").read_bytes(),
            },
        ),
        _configmap("switch-core-nginx", CORE_NS, {"nginx.conf": NGINX_CONF}),
        _deployment("switch-core", CORE_NS, pod),
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "switch-core", "namespace": CORE_NS},
            "spec": {
                "clusterIP": CORE_IP,
                "selector": {"app": "switch-core"},
                "ports": [
                    {"name": "https", "port": 443, "targetPort": 8443},
                    {"name": "http", "port": 8000, "targetPort": 8000},
                ],
            },
        },
    ]


def operator_config(
    images: dict[str, str], rollout: dict[str, Any] | None
) -> dict[str, Any]:
    if rollout is not None:
        return {
            **operator_config(images, None),
            "image": images["stub_box_next"],
            "allowed_images": [images["stub_box"]],
            "rollout": {"canary": rollout["canary"], "ready_within_s": 60},
        }
    return {
        "server_host": BOX_CORE_HOST,
        "server_cidrs": [f"{CORE_IP}/32"],
        "server_url": BOX_CORE_URL,
        "image": images["stub_box"],
        "storage_class": "standard",
        "proxy_host": SQUID_IP,
        "proxy_port": SQUID_PORT,
        "zones": [ZONE],
        "sizes": {
            "standard": {
                "disk": "1Gi",
                "cpu_request": "50m",
                "cpu_limit": "500m",
                "memory_request": "64Mi",
                "memory_limit": "256Mi",
            }
        },
        "ceiling": CEILING,
        "default_size": "standard",
    }


def _service(
    name: str,
    namespace: str,
    account: str,
    command: str,
    images: dict[str, str],
    env: dict[str, str],
    files: str | None,
) -> dict[str, Any]:
    mounts: list[dict[str, Any]] = [{"name": "tmp", "mountPath": "/tmp"}]
    volumes: list[dict[str, Any]] = [{"name": "tmp", "emptyDir": {}}]
    if files is not None:
        mounts.append({"name": "files", "mountPath": "/etc/lane", "readOnly": True})
        volumes.append(
            {"name": "files", "secret": {"secretName": files, "defaultMode": 0o440}}
        )
    pod = {
        "serviceAccountName": account,
        "enableServiceLinks": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "fsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": name,
                "image": images["controller"],
                "command": [command],
                "env": [{"name": k, "value": v} for k, v in env.items()],
                "securityContext": HARDENED,
                "volumeMounts": mounts,
            }
        ],
        "volumes": volumes,
    }
    return _deployment(name, namespace, pod)


SQUID_CONF = f"""\
http_port {SQUID_PORT}
pid_filename /tmp/squid.pid
# Without a cap squid sizes its tables to the container's open-file limit and runs out of memory.
max_filedescriptors 4096
cache deny all
access_log stdio:/tmp/squid-access.log
cache_log /tmp/squid-cache.log
auth_param basic program /usr/lib/squid/basic_ncsa_auth /etc/squid/passwd/passwd
auth_param basic realm switch-lane
acl SSL_ports port 443
acl CONNECT method CONNECT
acl switch_core dstdomain {BOX_CORE_HOST}
http_access deny CONNECT !SSL_ports
http_access allow CONNECT switch_core
include /tmp/lane-includes.conf
http_access deny all
"""
# squid refuses an `include` glob that matches nothing, and the boxes' files come and go: so the includes are
# listed in a file of their own, remade (and squid reconfigured) whenever what egress-lists wrote changes.
SQUID_RUN = """\
#!/bin/sh
set -u
includes() {
  : > /tmp/lane-includes.new
  for f in /etc/squid/boxes/*.conf; do [ -e "$f" ] && echo "include $f" >> /tmp/lane-includes.new; done
  mv /tmp/lane-includes.new /tmp/lane-includes.conf
}
seen() { cat /etc/squid/boxes/* /etc/squid/passwd/* 2>/dev/null | md5sum; }
includes
last=$(seen)
# squid writes its logs as its own user, who can't reopen the container's output: they're followed here.
touch /tmp/squid-access.log /tmp/squid-cache.log && chmod 666 /tmp/squid-access.log /tmp/squid-cache.log
tail -F /tmp/squid-access.log /tmp/squid-cache.log &
squid -N -f /etc/squid-lane/squid.conf &
pid=$!
while kill -0 "$pid" 2>/dev/null; do
  sleep 3
  now=$(seen)
  if [ "$now" != "$last" ]; then
    includes
    squid -k reconfigure -f /etc/squid-lane/squid.conf && echo "lane-squid: reconfigured"
    last=$now
  fi
done
wait "$pid"
"""


def _squid(images: dict[str, str]) -> list[dict[str, Any]]:
    """squid for the boxes, configured from what egress-lists writes: each box's login and allow-list, and Core's
    box-facing name open to every box, as a deployment's base configuration has it."""
    pod = {
        "hostAliases": [{"ip": CORE_IP, "hostnames": [BOX_CORE_HOST]}],
        "containers": [
            {
                "name": "squid",
                "image": images["squid"],
                "command": ["sh", "/etc/squid-lane/run.sh"],
                "ports": [{"containerPort": SQUID_PORT}],
                "volumeMounts": [
                    {"name": "lane", "mountPath": "/etc/squid-lane", "readOnly": True},
                    {
                        "name": "boxes",
                        "mountPath": "/etc/squid/boxes",
                        "readOnly": True,
                    },
                    {
                        "name": "passwd",
                        "mountPath": "/etc/squid/passwd",
                        "readOnly": True,
                    },
                ],
            }
        ],
        "volumes": [
            {"name": "lane", "configMap": {"name": "lane-squid"}},
            {"name": "boxes", "configMap": {"name": "squid-boxes"}},
            {"name": "passwd", "secret": {"secretName": "squid-passwd"}},
        ],
    }
    return [
        _configmap(
            "lane-squid",
            "egress-proxy",
            {"squid.conf": SQUID_CONF, "run.sh": SQUID_RUN},
        ),
        _deployment("squid", "egress-proxy", pod),
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "squid", "namespace": "egress-proxy"},
            "spec": {
                "clusterIP": SQUID_IP,
                "selector": {"app": "squid"},
                "ports": [{"port": SQUID_PORT, "targetPort": SQUID_PORT}],
            },
        },
    ]


def _hosted(
    images: dict[str, str], s: dict[str, str], state: Path
) -> list[dict[str, Any]]:
    ca = (state / "ca.crt").read_text()
    objects: list[dict[str, Any]] = [
        {
            "apiVersion": "node.k8s.io/v1",
            "kind": "RuntimeClass",
            "metadata": {"name": "gvisor"},
            "handler": "runc",
        },
    ]
    objects.append(_secret("egress-settings", "egress-lists", {"egress.json": "{}"}))
    objects.extend(_squid(images))
    files = {
        "operator": {
            "config.json": json.dumps(operator_config(images, _rollout(state))),
            "box-ca.crt": ca,
            "managed-settings.json": "{}",
            "core-ca.crt": ca,
            "token": s["provisioner_token"],
        },
        "reaper": {"core-ca.crt": ca, "token": s["reaper_token"]},
        "remover": {"core-ca.crt": ca, "token": s["remover_token"]},
        "workers": {"core-ca.crt": ca, "token": s["box_controller_token"]},
    }
    for name, data in files.items():
        objects.append(_secret(f"lane-{name}", HOME, dict(data)))
    objects.append(
        _service(
            "switch-box-operator",
            HOME,
            "switch-hosted-provisioner",
            "switch-box-operator",
            images,
            {
                "SWITCH_BOX_OPERATOR_CONFIG": "/etc/lane/config.json",
                "SWITCH_BOX_OPERATOR_BOX_CA": "/etc/lane/box-ca.crt",
                "SWITCH_BOX_OPERATOR_MANAGED_SETTINGS": "/etc/lane/managed-settings.json",
                "SWITCH_BOX_OPERATOR_CORE_URL": CORE_URL,
                "SWITCH_BOX_OPERATOR_CORE_TOKEN_FILE": "/etc/lane/token",
                "SWITCH_BOX_OPERATOR_CORE_CA": "/etc/lane/core-ca.crt",
            },
            "lane-operator",
        )
    )
    for name, prefix in (("reaper", "SWITCH_REAPER_"), ("remover", "SWITCH_REMOVER_")):
        objects.append(
            _service(
                f"switch-hosted-{name}",
                HOME,
                f"switch-hosted-{name}",
                f"switch-hosted-{name}",
                images,
                {
                    f"{prefix}CORE_URL": CORE_URL,
                    f"{prefix}TOKEN_FILE": "/etc/lane/token",
                    f"{prefix}CORE_CA": "/etc/lane/core-ca.crt",
                },
                f"lane-{name}",
            )
        )
    objects.append(
        _service(
            "switch-hosted-controller",
            HOME,
            "switch-hosted-controller",
            "switch-hosted-workers",
            images,
            {
                "SWITCH_HOSTED_WORKERS_CORE_URL": CORE_URL,
                "SWITCH_HOSTED_WORKERS_CORE_TOKEN_FILE": "/etc/lane/token",
                "SWITCH_HOSTED_WORKERS_CORE_CA": "/etc/lane/core-ca.crt",
                "SWITCH_HOSTED_WORKERS_SCALER": "1",
                "SWITCH_HOSTED_WORKERS_INTERVAL_SECONDS": "5",
                # Each box's image digest in its facts, which Core's update sweep reads.
                "SWITCH_HOSTED_WORKERS_EVICTIONS": "1",
                "SWITCH_SCALER_REPORT_BOX_FACTS": "1",
            },
            "lane-workers",
        )
    )
    objects.append(
        _service(
            "egress-lists",
            "egress-lists",
            "egress-lists",
            "switch-egress-lists",
            images,
            {"SWITCH_EGRESS_PROXY": f"{SQUID_IP}:{SQUID_PORT}"},
            None,
        )
    )
    return objects


def seeds() -> list[dict[str, Any]]:
    """The lists the services write, empty: created once, never applied again, so a refresh keeps what they hold."""
    managed = {"app.kubernetes.io/managed-by": "switch-hosted"}
    return [
        *(
            _secret(name, HOME, {}, managed)
            for name in ("box-map", "pool-map", "box-owners", "box-removals")
        ),
        _configmap("egress-held", HOME, {}),
        _configmap("squid-boxes", "egress-proxy", {}),
        _secret("squid-passwd", "egress-proxy", {}),
    ]


def manifests(state: Path) -> list[dict[str, Any]]:
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    images = json.loads((state / "images.json").read_text())
    _ca_and_cert(state)
    s = _secrets(state)
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": CORE_NS}},
        *_postgres(images, s),
        *_core(images, s, state),
        *_hosted(images, s, state),
    ]


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[2] not in ("apply", "seed"):
        print(__doc__, file=sys.stderr)
        return 2
    items = manifests(Path(sys.argv[1])) if sys.argv[2] == "apply" else seeds()
    json.dump(
        {"apiVersion": "v1", "kind": "List", "items": items},
        sys.stdout,
        indent=1,
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
