"""Per-box internet allow-lists: each box gets its own proxy login, and squid lets each login reach only that
box's list. Design v3.

This module is the generator. It reads the operator's egress settings (which parts each box has switched on),
makes sure every box has its proxy login in its own `switch-proxy-login` Secret, and writes two things squid
reads: the per-box include files (ConfigMap `squid-boxes`) and the password hashes (Secret `squid-passwd`).
Squid notices the changed files and reloads itself; nothing here ever touches squid's pods.

**In the cluster (step 2, before A1):** it reads the box map (`box-map` in `switch-hosted`) and its settings
(`egress-settings` in its own namespace) through the API, by name, with its account's token read fresh on every
call. A box's `switch-proxy-login` holds only what admission policy P7 lets it write: `https_proxy`, and
`ctl_https_proxy` on a split box, each the box's proxy URL with its login in it. The hash of each login lives only
in `squid-passwd`. A box keeps its login while its URL names the expected user and `squid-passwd` holds a hash that
the URL's password matches, so its `HTTPS_PROXY` never changes under it.

Passwords never appear in a log line, an error or an event: only box ids and counts do.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError
from uuid import UUID

from .box_names import (
    KEYED_ID_RE,
    REMOVALS_SECRET,
    identity,
    is_box_keyed,
    live_boxes,
    user_namespace,
)
from .box_scaler import EGRESS_HELD_CONFIGMAP, NAMESPACE_RE, ScalerConfigError, removals_from_secret

logger = logging.getLogger(__name__)

LOGIN_SECRET = "switch-proxy-login"  # in each box namespace; created empty by the provisioner
# The only keys P7 lets the generator write there (rights v1.14, security).
URL_KEY, CTL_URL_KEY = "https_proxy", "ctl_https_proxy"
BOX_MAP_SECRET = (
    "box-map"  # in switch-hosted: one key per machine id, the value the box's namespace
)
BOX_OWNERS_SECRET = (
    "box-owners"  # in switch-hosted: box-keyed namespace -> owner's keyed id (add-only)
)
SETTINGS_SECRET = "egress-settings"  # in the generator's own namespace
SETTINGS_KEY = "egress.json"
BOXES_CONFIGMAP = "squid-boxes"  # in egress-proxy
PASSWD_SECRET = "squid-passwd"  # in egress-proxy
PASSWD_KEY = "passwd"
SQUID_BOXES_DIR = "/etc/squid/boxes"

# The named parts a box's list is built from. `base` is on for every box.
PARTS: dict[str, tuple[str, ...]] = {
    "base": ("registry.npmjs.org",),
    "python": ("pypi.org", "files.pythonhosted.org"),
    "github": ("github.com", "api.github.com", "codeload.github.com"),
    # Off and opt-in on its own: both serve files straight to a shell.
    "github-downloads": ("raw.githubusercontent.com", "objects.githubusercontent.com"),
    # The hosts the controller's provider gateway forwards to (`provider-gateway.ts`: Anthropic, OpenAI and Vertex,
    # with Google's token host for Vertex, and Codex's ChatGPT backend with OpenAI's sign-in, where a ChatGPT
    # sign-in's refresh token is renewed and Codex's browser sign-in runs), and OpenCode Go (opencode.ai), which
    # OpenCode signs in with; DeepSeek's API, for DeepSeek Harness; xAI, OpenRouter, Groq and the Gemini API; and the
    # regional hosts of Bedrock (its runtime and its Mantle API) and Vertex (its regions and its us and eu
    # multi-regions), one for each region in the gateway's lists (`cloud-regions.ts`, which a test holds equal to
    # these). Claude
    # Code's browser sign-in (`claude setup-token`) gets its token from platform.claude.com. On a split box only the
    # controller's login may reach them, so every AI call goes through the gateway, which holds the key, so the key
    # never reaches the agents. A provider the gateway doesn't forward stays off this list. Squid reads them from one
    # shared list (`AI_PROVIDERS_LIST`), not each box's own.
    "ai-providers": (
        "aiplatform.googleapis.com",
        "api.anthropic.com",
        "api.openai.com",
        "oauth2.googleapis.com",
        "chatgpt.com",
        "auth.openai.com",
        "platform.claude.com",
        "opencode.ai",
        "api.deepseek.com",
        "api.x.ai",
        "openrouter.ai",
        "api.groq.com",
        "generativelanguage.googleapis.com",
        "bedrock-runtime.us-east-1.amazonaws.com",
        "bedrock-runtime.us-east-2.amazonaws.com",
        "bedrock-runtime.us-west-1.amazonaws.com",
        "bedrock-runtime.us-west-2.amazonaws.com",
        "bedrock-runtime.ca-central-1.amazonaws.com",
        "bedrock-runtime.ca-west-1.amazonaws.com",
        "bedrock-runtime.mx-central-1.amazonaws.com",
        "bedrock-runtime.sa-east-1.amazonaws.com",
        "bedrock-runtime.eu-central-1.amazonaws.com",
        "bedrock-runtime.eu-central-2.amazonaws.com",
        "bedrock-runtime.eu-north-1.amazonaws.com",
        "bedrock-runtime.eu-south-1.amazonaws.com",
        "bedrock-runtime.eu-south-2.amazonaws.com",
        "bedrock-runtime.eu-west-1.amazonaws.com",
        "bedrock-runtime.eu-west-2.amazonaws.com",
        "bedrock-runtime.eu-west-3.amazonaws.com",
        "bedrock-runtime.il-central-1.amazonaws.com",
        "bedrock-runtime.me-central-1.amazonaws.com",
        "bedrock-runtime.me-south-1.amazonaws.com",
        "bedrock-runtime.af-south-1.amazonaws.com",
        "bedrock-runtime.ap-east-2.amazonaws.com",
        "bedrock-runtime.ap-northeast-1.amazonaws.com",
        "bedrock-runtime.ap-northeast-2.amazonaws.com",
        "bedrock-runtime.ap-northeast-3.amazonaws.com",
        "bedrock-runtime.ap-south-1.amazonaws.com",
        "bedrock-runtime.ap-south-2.amazonaws.com",
        "bedrock-runtime.ap-southeast-1.amazonaws.com",
        "bedrock-runtime.ap-southeast-2.amazonaws.com",
        "bedrock-runtime.ap-southeast-3.amazonaws.com",
        "bedrock-runtime.ap-southeast-4.amazonaws.com",
        "bedrock-runtime.ap-southeast-5.amazonaws.com",
        "bedrock-runtime.ap-southeast-6.amazonaws.com",
        "bedrock-runtime.ap-southeast-7.amazonaws.com",
        "bedrock-mantle.us-east-1.api.aws",
        "bedrock-mantle.us-east-2.api.aws",
        "bedrock-mantle.us-west-2.api.aws",
        "bedrock-mantle.sa-east-1.api.aws",
        "bedrock-mantle.eu-central-1.api.aws",
        "bedrock-mantle.eu-north-1.api.aws",
        "bedrock-mantle.eu-south-1.api.aws",
        "bedrock-mantle.eu-west-1.api.aws",
        "bedrock-mantle.eu-west-2.api.aws",
        "bedrock-mantle.ap-northeast-1.api.aws",
        "bedrock-mantle.ap-south-1.api.aws",
        "bedrock-mantle.ap-southeast-2.api.aws",
        "bedrock-mantle.ap-southeast-3.api.aws",
        "us-central1-aiplatform.googleapis.com",
        "us-east1-aiplatform.googleapis.com",
        "us-east4-aiplatform.googleapis.com",
        "us-east5-aiplatform.googleapis.com",
        "us-south1-aiplatform.googleapis.com",
        "us-west1-aiplatform.googleapis.com",
        "us-west4-aiplatform.googleapis.com",
        "northamerica-northeast1-aiplatform.googleapis.com",
        "southamerica-east1-aiplatform.googleapis.com",
        "europe-central2-aiplatform.googleapis.com",
        "europe-north1-aiplatform.googleapis.com",
        "europe-southwest1-aiplatform.googleapis.com",
        "europe-west1-aiplatform.googleapis.com",
        "europe-west2-aiplatform.googleapis.com",
        "europe-west3-aiplatform.googleapis.com",
        "europe-west4-aiplatform.googleapis.com",
        "europe-west6-aiplatform.googleapis.com",
        "europe-west8-aiplatform.googleapis.com",
        "europe-west9-aiplatform.googleapis.com",
        "me-central1-aiplatform.googleapis.com",
        "me-central2-aiplatform.googleapis.com",
        "me-west1-aiplatform.googleapis.com",
        "asia-east1-aiplatform.googleapis.com",
        "asia-east2-aiplatform.googleapis.com",
        "asia-northeast1-aiplatform.googleapis.com",
        "asia-northeast3-aiplatform.googleapis.com",
        "asia-south1-aiplatform.googleapis.com",
        "asia-southeast1-aiplatform.googleapis.com",
        "australia-southeast1-aiplatform.googleapis.com",
        "aiplatform.us.rep.googleapis.com",
        "aiplatform.eu.rep.googleapis.com",
    ),
    # What the agents' own Cursor and Antigravity CLIs call: those two keep their login on the box and talk to their
    # providers directly (`kept-logins.ts` in the controller's box mode). Cursor: its API (sign-in poll, token
    # renewal and chat) and the agent stream hosts its server names. Antigravity: Google's token endpoint, its
    # user info, and its chat backend. On every box's agents' login, and so on the controller's, which runs their
    # browser sign-in.
    "provider-clis": (
        "api2.cursor.sh",
        "api5.cursor.sh",
        "agent.api5.cursor.sh",
        "agentn.api5.cursor.sh",
        "agent.us.api5.cursor.sh",
        "agentn.us.api5.cursor.sh",
        "agent.global.api5.cursor.sh",
        "agentn.global.api5.cursor.sh",
        "oauth2.googleapis.com",
        "www.googleapis.com",
        "cloudcode-pa.googleapis.com",
    ),
    # One part per provider whose agents call it with their own API key, kept on the box (`kept-logins.ts`, a given
    # key in the agents' environment): the gateway doesn't speak its API. Each names only the hosts its CLI reaches
    # with that key, as switch-core's `cloud.egress_hosts` for the provider (a core test holds the two together). They
    # are switch-core's flagged providers (`additional_agent_providers`), which a box offers only where the server
    # turns that flag on, so each part is on for every box's agents (and so the controller's) only where this
    # deployment names the flag too (`FEATURE_FLAGS_ENABLED`, `BoxEgress.flagged_providers`), and never otherwise.
    "provider-copilot": (
        "api.github.com",
        "api.githubcopilot.com",
        "api.individual.githubcopilot.com",
        "api.business.githubcopilot.com",
        "api.enterprise.githubcopilot.com",
        "copilot-proxy.githubusercontent.com",
        "origin-tracker.githubusercontent.com",
    ),
    "provider-droid": (
        "app.factory.ai",
        "api.factory.ai",
        "prem.factory.ai",
        "app.eu.factory.ai",
        "api.eu.factory.ai",
        "prem.eu.factory.ai",
    ),
    "provider-cline": ("api.cline.bot", "app.cline.bot"),
    "provider-junie": (
        "junie.jetbrains.com",
        "ingrazzio-cloud-prod.labs.jb.gg",
        "ingrazzio-junie-prod.labs.jb.gg",
        "api.jetbrains.ai",
        "api.jetbrains.cloud",
        "account.jetbrains.com",
        "oauth.account.jetbrains.com",
    ),
    "provider-muse": (
        "api.meta.ai",
        "auth.meta.com",
        "dev.meta.ai",
    ),
    # Qwen Code on the Qwen subscription sign-in a box keeps (Qwen OAuth, `qwen serve`'s sign-in in the controller):
    # Qwen's sign-in and renewal host, and the API its sessions call with that sign-in (checked with Qwen Code 0.29.7
    # behind a logging proxy). A model provider's key for it is fronted by the gateway, on `ai-providers`.
    "provider-qwen": ("auth.qwen.ai", "api.qwen.ai"),
    # What a flagged provider's browser sign-in needs that its agents never call, run by the controller: Copilot's
    # device sign-in (`copilot login --device-code`), which asks github.com for a device code and then for the token
    # (`/login/device/code`, `/login/oauth/access_token`). On a split box's controller login only, where the flagged
    # providers are on (`CONTROLLER_PROVIDER_PARTS`): squid can't tell those paths from the rest of github.com, so the
    # agents never get it, which stays the operator's `github` part. An unsplit box doesn't get it either, as its
    # agents share its one login; there Copilot signs in with a pasted token unless the box has the `github` part.
    "provider-copilot-sign-in": ("github.com",),
    # Mistral Vibe with a Mistral API key: Mistral's API, and the chat, console and sign-in hosts Vibe 3.2.2 reaches.
    "provider-mistral-vibe": (
        "api.mistral.ai",
        "chat.mistral.ai",
        "console.mistral.ai",
        "auth.mistral.ai",
    ),
}
# The `ai-providers` part, written once beside the boxes' files rather than into each box's list, which would put
# every regional Bedrock and Vertex host into `squid-boxes` once per box. A box that may reach the part names this
# list in its acl. The underscore keeps it apart from every box's files, as `_gate` and `_rules-*` are.
AI_PROVIDERS_LIST = "_ai-providers.list"
# What an open-web split box's agents are refused: the part, but the hosts their own CLIs reach (`provider-clis`).
AI_REFUSED_LIST = "_ai-refused.list"
# The per-provider parts every box has where the flagged providers are on (`BoxEgress.flagged_providers`).
PROVIDER_PARTS = (
    "provider-copilot",
    "provider-droid",
    "provider-cline",
    "provider-junie",
    "provider-muse",
    "provider-qwen",
    "provider-mistral-vibe",
)
# The flagged providers' parts on a split box's controller login alone (`BoxEgress.ctl_hosts`), where they are on.
CONTROLLER_PROVIDER_PARTS = ("provider-copilot-sign-in",)
# Copilot with a token made in a GitHub Enterprise Cloud with data residency (GHE.com) tenant: its CLI signs in to the
# tenant (`COPILOT_GH_HOST`) and calls the tenant's API and Copilot API, `api.<tenant>.ghe.com` and
# `copilot-api.<tenant>.ghe.com`. Tenants can't be listed, so these two shapes, and nothing else under ghe.com, are
# one squid regex acl (`box_files`), on every box's agents' and controller's logins where the flagged providers are
# on, as `provider-copilot` is. It opens no new way out: `provider-copilot` already has api.github.com, which takes
# any account's token. One DNS label for the tenant; squid matches the host alone, never its port.
GHE_COPILOT_HOST_RE = r"^(api|copilot-api)\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.ghe\.com$"
# switch-core's flag for the providers `PROVIDER_PARTS` serve, read from the same list it reads (`ENV_FEATURE_FLAGS`).
FLAGGED_PROVIDERS_FLAG = "additional_agent_providers"
OPTIONAL_PARTS = (
    frozenset(PARTS)
    - {
        "base",
        "ai-providers",
        "provider-clis",
        "provider-copilot",
        "provider-droid",
        "provider-cline",
        "provider-junie",
        "provider-muse",
        "provider-qwen",
        "provider-copilot-sign-in",
        "provider-mistral-vibe",
    }
)  # ai-providers follows the split rule, provider-clis is on for every box, and each provider's part for every box
# where the flagged providers are on (`flagged_providers`): none is an operator's choice
MAX_EXTRAS = 10
HOST_RE = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
BOX_ID_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,49}[a-z0-9])?")
# The node gate's own login: a fixed short list, only the hosts its proxy check must reach.
GATE_NAMESPACE = "switch-node-gate"
GATE_ID = "_gate"  # an underscore no box id can have, so it can never collide with a box's files
GATE_USER = "gate-check"


class EgressConfigError(ValueError):
    pass


@dataclass(frozen=True)
class BoxEgress:
    namespace: str
    parts: tuple[str, ...]  # optional parts switched on, sorted
    extras: tuple[str, ...] = ()  # box-only hosts, the exception
    split: bool = (
        False  # agents in their own container: provider hosts move to the controller's login
    )
    fixed_hosts: tuple[str, ...] | None = None  # the gate only: exactly these hosts, no parts
    # The open web (`SWITCH_EGRESS_OPEN`): the box's agents may reach any public host (CONNECT to 443, GET or HEAD
    # on 80), the proxy's block list still first. On a split box the AI provider hosts stay the controller's.
    open_web: bool = False
    # switch-core's flagged providers (`additional_agent_providers` in `FEATURE_FLAGS_ENABLED`): the box's agents may
    # reach the hosts of each provider whose key they hold (`PROVIDER_PARTS`). Off, the lists are as before them.
    flagged_providers: bool = False

    @property
    def box_id(self) -> str:
        """The box's id in squid (its users and files): `k1-…` for a person-keyed box, as before, and the box's own
        identity, `box-k1-…`, for a box-keyed one, so a person's id never appears in squid for a new box."""
        if self.namespace == GATE_NAMESPACE:
            return GATE_ID
        if is_box_keyed(self.namespace):
            return identity(self.namespace)
        return self.namespace.removeprefix("agents-user-")

    @property
    def user(self) -> str:
        return GATE_USER if self.namespace == GATE_NAMESPACE else f"box-{self.box_id}"

    @property
    def ctl_user(self) -> str:
        return f"box-{self.box_id}-ctl"

    def agent_hosts(self) -> list[str]:
        """The box's own login's list. On an unsplit box the provider hosts stay on it, as today."""
        if self.fixed_hosts is not None:
            return sorted(self.fixed_hosts)
        names = [
            "base",
            "provider-clis",
            *(PROVIDER_PARTS if self.flagged_providers else ()),
            *self.parts,
        ] + ([] if self.split else ["ai-providers"])
        return sorted({h for n in names for h in PARTS[n]} | set(self.extras))

    def ctl_hosts(self) -> list[str]:
        """The controller's login's list, on a split box only: the box's list plus the provider hosts, and where the
        flagged providers are on, the hosts only their browser sign-ins reach (`CONTROLLER_PROVIDER_PARTS`)."""
        sign_in = (
            {h for n in CONTROLLER_PROVIDER_PARTS for h in PARTS[n]}
            if self.flagged_providers and self.fixed_hosts is None
            else set()
        )
        return sorted(set(self.agent_hosts()) | set(PARTS["ai-providers"]) | sign_in)


def load_egress(
    path: Path,
    boxes: Mapping[str, str],
    default_parts: tuple[str, ...],
    default_split: bool = False,
) -> list[BoxEgress]:
    """The operator's egress file, on a machine that keeps it as a file. Others may not read or write it."""
    if path.stat().st_mode & 0o077:
        raise EgressConfigError("the egress file must be readable by its owner only (0600)")
    return parse_egress(path.read_text(), boxes, default_parts, default_split)


def parse_egress(
    text: str,
    boxes: Mapping[str, str],
    default_parts: tuple[str, ...],
    default_split: bool = False,
    open_web: bool = False,
    owners: Mapping[str, str] | None = None,
    flagged_providers: bool = False,
) -> list[BoxEgress]:
    """The operator's egress settings: `{namespace: {"parts": [...], "extras": [...], "split": bool}}`.

    Refused whole if anything is off: not JSON, a namespace that isn't in the box map, an unknown part, a bad host.
    Boxes in the box map but not in the settings get `default_parts` and `default_split`; an entry without `split`
    gets `default_split` too, so a provisioned box (always split) gets its controller's login with no entry of its own.

    `open_web` (`SWITCH_EGRESS_OPEN`): every box with a login gets the open web (`BoxEgress.open_web`). Its parts are
    still parsed and checked, so nothing that's valid today breaks, but don't limit its agents. The gate never gets
    it: it keeps exactly its listed hosts.

    `flagged_providers` (`FEATURE_FLAGS_ENABLED` naming `additional_agent_providers`): every box with a login gets
    the hosts of switch-core's flagged providers whose keys its agents hold (`PROVIDER_PARTS`). Off, no box does.

    A box-keyed box (`agents-box-…`) takes its owner's settings, from `owners` (`box-owners`, namespace to person):
    the entry named after the person (`agents-user-<their keyed id>`), the same one their person-keyed box would
    use, so a setting follows the person across boxes. An owner with no entry gets the defaults. **A box-keyed box
    with no owner gets no login at all** (so no egress): never the defaults, which can include optional parts.
    With `open_web`, a box-keyed box that has an owner gets the open web like every other box with a login; with no
    owner it still gets no login.
    """
    owners = owners or {}
    try:
        raw = json.loads(text)
    except ValueError:
        raise EgressConfigError("the egress settings are not JSON") from None
    if not isinstance(raw, dict):
        raise EgressConfigError("the egress file must be an object of namespace to settings")
    known = set(boxes.values())
    for part in default_parts:
        if part not in OPTIONAL_PARTS:
            raise EgressConfigError(f"not a part a box can switch on: {part!r}")
    result: dict[str, BoxEgress] = {}
    gate = raw.pop("_gate", None)
    raw.pop(HOST_RULES_KEY, None)  # read by parse_host_rules
    raw.pop(HOST_POLICY_KEY, None)
    if gate is not None:
        hosts = gate.get("hosts") if isinstance(gate, dict) and set(gate) == {"hosts"} else None
        if not isinstance(hosts, list) or not 1 <= len(hosts) <= MAX_EXTRAS:
            raise EgressConfigError(
                f'_gate must be {{"hosts": [...]}}, with 1 to {MAX_EXTRAS} hosts'
            )
        if not all(isinstance(h, str) and HOST_RE.fullmatch(h) for h in hosts):
            raise EgressConfigError("_gate: a host is not a host name")
        result[GATE_NAMESPACE] = BoxEgress(
            GATE_NAMESPACE, (), fixed_hosts=tuple(sorted(set(hosts)))
        )
    # The person-named keys a box-keyed box's owner can have: settings may be keyed by these too.
    owner_keys = {
        user_namespace(owner)
        for namespace, owner in owners.items()
        if namespace in known and is_box_keyed(namespace) and KEYED_ID_RE.fullmatch(owner)
    }
    parsed: dict[str, tuple[tuple[str, ...], tuple[str, ...], bool]] = {}
    for namespace, settings in raw.items():
        if is_box_keyed(str(namespace)):
            # A box-keyed box's settings follow its owner (`box-owners`), never its name.
            raise EgressConfigError(f"settings for a box-keyed box go by its owner: {namespace!r}")
        if (
            not isinstance(namespace, str)
            or not NAMESPACE_RE.fullmatch(namespace)
            or (namespace not in known and namespace not in owner_keys)
        ):
            raise EgressConfigError(f"not a box in the box map: {namespace!r}")
        if not BOX_ID_RE.fullmatch(namespace.removeprefix("agents-user-")):
            raise EgressConfigError(f"box id too long or malformed: {namespace!r}")
        if not isinstance(settings, dict) or set(settings) - {"parts", "extras", "split"}:
            raise EgressConfigError(f"{namespace}: settings may hold only parts, extras and split")
        parts = settings.get("parts", list(default_parts))
        extras = settings.get("extras", [])
        split = settings.get("split", default_split)
        if not isinstance(parts, list) or not all(
            isinstance(p, str) and p in OPTIONAL_PARTS for p in parts
        ):
            raise EgressConfigError(f"{namespace}: parts must be some of {sorted(OPTIONAL_PARTS)}")
        if not isinstance(extras, list) or len(extras) > MAX_EXTRAS:
            raise EgressConfigError(
                f"{namespace}: extras must be a list of at most {MAX_EXTRAS} hosts"
            )
        if not all(isinstance(h, str) and HOST_RE.fullmatch(h) for h in extras):
            raise EgressConfigError(f"{namespace}: an extra is not a host name")
        if not isinstance(split, bool):
            raise EgressConfigError(f"{namespace}: split must be true or false")
        parsed[namespace] = (tuple(sorted(set(parts))), tuple(sorted(set(extras))), split)
    for namespace, (parts_, extras_, split_) in parsed.items():
        if namespace in known:
            result[namespace] = BoxEgress(namespace, parts_, extras_, split_)
    for namespace in known - set(result) - {GATE_NAMESPACE}:
        if is_box_keyed(namespace):
            owner = owners.get(namespace)
            if owner is None or not KEYED_ID_RE.fullmatch(owner):
                continue  # fail closed: no owner, no login (a box isn't the person's until its owner entry)
            mine = parsed.get(user_namespace(owner))
            if mine is None:
                result[namespace] = BoxEgress(
                    namespace, tuple(sorted(set(default_parts))), split=default_split
                )
            else:
                result[namespace] = BoxEgress(namespace, *mine)
            continue
        if BOX_ID_RE.fullmatch(namespace.removeprefix("agents-user-")):
            result[namespace] = BoxEgress(
                namespace, tuple(sorted(set(default_parts))), split=default_split
            )
        else:
            raise EgressConfigError(f"box id too long or malformed: {namespace!r}")
    if open_web:
        result = {
            n: (b if b.fixed_hosts is not None else replace(b, open_web=True))
            for n, b in result.items()
        }
    if flagged_providers:
        result = {
            n: (b if b.fixed_hosts is not None else replace(b, flagged_providers=True))
            for n, b in result.items()
        }
    return [result[n] for n in sorted(result)]


# ---- host rules: one ordered list of hosts and addresses by category, and what each category gets ----

HOST_RULES_KEY = "_host_rules"  # [[host or address, category], ...], first match wins
HOST_POLICY_KEY = "_host_policy"  # {category: "block" | "halt" | "watch" | "allow"}; a category it doesn't name is blocked
HOST_RULES_CONF = (
    "_categories.conf"  # sorts before every box's file (and `_gate`, `_none`), so it applies first
)
CATEGORY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# `halt` is `block` for a threat list: refused the same, and each hit also halts the box (the network reporter posts it
# to Core, which suspends the box's owner as the operator and stops the box).
POLICIES = ("block", "halt", "watch", "allow")
REFUSING_POLICIES = ("block", "halt")
MAX_HOST_RULES = 20_000  # squid-boxes is one ConfigMap, at most 1 MiB with every box's files
MAX_RULE_RUNS = 64  # each run is an acl excluding every earlier one


@dataclass(frozen=True)
class HostRules:
    entries: tuple[
        tuple[str, str], ...
    ] = ()  # (squid's form of the host or address, category), in order
    policy: tuple[tuple[str, str], ...] = ()  # (category, policy), sorted

    def policy_of(self, category: str) -> str:
        return dict(self.policy).get(category, "block")


NO_RULES = HostRules()


def _rule_target(value: object) -> str | None:
    """A rule's host or address, as squid reads it: `example.com` (that host), `.example.com` (it and its
    subdomains), or an address or range (`203.0.113.7`, `198.51.100.0/24`)."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    host = text[1:] if text.startswith(".") else text
    if HOST_RE.fullmatch(host):
        return text
    try:
        return str(ipaddress.ip_network(text, strict=False))
    except ValueError:
        return None


def parse_host_rules(text: str) -> HostRules:
    """`_host_rules` and `_host_policy` from the operator's egress settings. Repeats and overlaps are fine: a request
    takes the category of the first entry that matches it. Refused whole if an entry isn't a host or address with a
    category, or a policy isn't block, halt, watch or allow, like the rest of the settings."""
    try:
        raw = json.loads(text)
    except ValueError:
        raise EgressConfigError("the egress settings are not JSON") from None
    if not isinstance(raw, dict):
        raise EgressConfigError("the egress file must be an object of namespace to settings")
    rules = raw.get(HOST_RULES_KEY, [])
    policy = raw.get(HOST_POLICY_KEY, {})
    if not isinstance(rules, list) or len(rules) > MAX_HOST_RULES:
        raise EgressConfigError(
            f"{HOST_RULES_KEY} must be a list of at most {MAX_HOST_RULES} [host, category] pairs"
        )
    entries: list[tuple[str, str]] = []
    for n, rule in enumerate(rules, 1):
        target = _rule_target(rule[0]) if isinstance(rule, list) and len(rule) == 2 else None
        category = rule[1] if isinstance(rule, list) and len(rule) == 2 else None
        if target is None or not isinstance(category, str) or not CATEGORY_RE.fullmatch(category):
            raise EgressConfigError(
                f"{HOST_RULES_KEY}: entry {n} isn't [host or address, category] (a category is lowercase "
                "letters, digits and dashes)"
            )
        entries.append((target, category))
    if not isinstance(policy, dict) or not all(
        isinstance(c, str) and CATEGORY_RE.fullmatch(c) and p in POLICIES for c, p in policy.items()
    ):
        raise EgressConfigError(
            f"{HOST_POLICY_KEY} must map categories to one of {', '.join(POLICIES)}"
        )
    return HostRules(tuple(entries), tuple(sorted(policy.items())))


def _is_address(target: str) -> bool:
    try:
        ipaddress.ip_network(target, strict=False)
        return True
    except ValueError:
        return False


def _squid_hosts(hosts: list[str]) -> list[str]:
    """A run's hosts as one squid list: repeats dropped, and what a `.domain` entry covers (`example.com` or
    `a.example.com` beside `.example.com`), which squid refuses in the same list."""
    unique = list(dict.fromkeys(hosts))
    wild = {h for h in unique if h.startswith(".")}
    kept = []
    for h in unique:
        name = h.lstrip(".")
        parents = [name.split(".", i)[-1] for i in range(name.count(".") + 1)]
        if any("." + p in wild and "." + p != h for p in parents):
            continue
        kept.append(h)
    return kept


def host_rule_files(rules: HostRules) -> dict[str, str]:
    """squid's rules for the host rules, as `squid-boxes` keys: `_categories.conf` and one list per run of
    consecutive entries with the same category and kind (hosts or addresses). Each run's acl excludes every
    earlier run's, so a request has the category of its first matching entry; squid tags it
    `<policy>:<category>` (`switch_category`, the last field of its box log) and refuses it where the policy
    says block or halt. Only a request with a box's login is tagged or refused by them. They apply after a box's
    login and before any box's own rules. Nothing without rules."""
    if not rules.entries:
        return {}
    runs: list[tuple[str, bool, list[str]]] = []
    for target, category in rules.entries:
        address = _is_address(target)
        if runs and runs[-1][0] == category and runs[-1][1] == address:
            runs[-1][2].append(target)
        else:
            runs.append((category, address, [target]))
    if len(runs) > MAX_RULE_RUNS:
        raise EgressConfigError(
            f"{HOST_RULES_KEY}: more than {MAX_RULE_RUNS} runs of one category; group entries by category"
        )
    conf = [
        "# host rules, from the egress settings: generated by the hosted controller, do not edit",
        "acl switch_box_login proxy_auth REQUIRED",
    ]
    files: dict[str, str] = {}
    earlier = ""
    for n, (category, address, targets) in enumerate(runs, 1):
        name = f"_rules-{n}.list"
        listed = list(dict.fromkeys(targets)) if address else _squid_hosts(targets)
        files[name] = "\n".join(listed) + "\n"
        kind = "dst" if address else "dstdomain -n"
        policy = rules.policy_of(category)
        conf += [
            f'acl switch_rule_{n} {kind} "{SQUID_BOXES_DIR}/{name}"',
            # Only a request with a box's login is tagged: one refused before it (squid's login challenge, or an
            # earlier rule) names no box, and a `halt` tag on it would page for nothing to halt.
            f"note switch_category {policy}:{category} switch_box_login switch_rule_{n}{earlier}",
        ]
        if policy in REFUSING_POLICIES:
            conf.append(f"http_access deny switch_box_login switch_rule_{n}{earlier}")
        earlier += f" !switch_rule_{n}"
    files[HOST_RULES_CONF] = "\n".join(conf) + "\n"
    return files


# ---- SHA-512 crypt ($6$), as squid's basic_ncsa_auth reads it ----
# Python 3.13 removed the crypt module, so this follows Ulrich Drepper's published algorithm directly. The tests
# check it against the specification's own test vectors.

_ITOA64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ORDER = (
    (0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26), (6, 27, 48),
    (28, 49, 7), (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32), (12, 33, 54), (34, 55, 13),
    (56, 14, 35), (15, 36, 57), (37, 58, 16), (59, 17, 38), (18, 39, 60), (40, 61, 19), (62, 20, 41),
)  # fmt: skip


def _b64(b2: int, b1: int, b0: int, n: int) -> str:
    w = (b2 << 16) | (b1 << 8) | b0
    out = []
    for _ in range(n):
        out.append(_ITOA64[w & 0x3F])
        w >>= 6
    return "".join(out)


def sha512_crypt(password: str, salt: str, rounds: int | None = None) -> str:
    key = password.encode()
    salt_b = salt.encode()[:16]
    r = 5000 if rounds is None else max(1000, min(999_999_999, rounds))
    b = hashlib.sha512(key + salt_b + key).digest()
    a = hashlib.sha512(key + salt_b)
    n = len(key)
    while n > 64:
        a.update(b)
        n -= 64
    a.update(b[:n])
    n = len(key)
    while n > 0:
        a.update(b if n & 1 else key)
        n >>= 1
    a_d = a.digest()
    dp = hashlib.sha512(key * len(key)).digest()
    p = (dp * (len(key) // 64 + 1))[: len(key)]
    ds = hashlib.sha512(salt_b * (16 + a_d[0])).digest()
    s = (ds * (len(salt_b) // 64 + 1))[: len(salt_b)]
    c = a_d
    for i in range(r):
        h = hashlib.sha512(p if i & 1 else c)
        if i % 3:
            h.update(s)
        if i % 7:
            h.update(p)
        h.update(c if i & 1 else p)
        c = h.digest()
    encoded = "".join(_b64(c[x], c[y], c[z], 4) for x, y, z in _ORDER) + _b64(0, 0, c[63], 2)
    prefix = "$6$" if rounds is None else f"$6$rounds={r}$"
    return f"{prefix}{salt_b.decode()}${encoded}"


def new_password() -> str:
    """32 random bytes, URL-safe, so it goes into `HTTPS_PROXY` without escaping."""
    return secrets.token_urlsafe(32)


def new_salt() -> str:
    return "".join(secrets.choice(_ITOA64) for _ in range(16))


def hash_matches(password: str, line_hash: str) -> bool:
    """Whether `password` is the one a `$6$` hash was made from, re-hashed with that hash's own salt, compared in
    constant time. Only the default cost (no rounds=, or rounds=5000) is read; anything else matches nothing, so the
    box gets a new login."""
    parts = line_hash.split("$")
    if len(parts) == 4 and parts[:2] == ["", "6"]:
        salt, rounds = parts[2], None
    elif len(parts) == 5 and parts[:2] == ["", "6"] and parts[2] == "rounds=5000":
        # Only the generator's own cost: a hand-written rounds= value could make every pass hash for minutes.
        salt, rounds = parts[3], 5000
    else:
        return False
    return hmac.compare_digest(sha512_crypt(password, salt, rounds), line_hash)


class MatchedLogins:
    """`hash_matches` that remembers the logins it has matched, so a full pass hashes a box's password once and
    not again on every pass: `sha512_crypt` is 5000 rounds in Python, and a pass over hundreds of boxes ran it
    hundreds of times on the pod's small CPU share. Only a keyed SHA-256 of each matched password and hash is kept, under a key made when the process
    starts, never the password. A login that doesn't match is hashed again each time it is asked about."""

    def __init__(self, limit: int = 20_000):
        self._key = secrets.token_bytes(32)
        self._matched: set[bytes] = set()
        self._limit = limit

    def __call__(self, password: str, line_hash: str) -> bool:
        mark = hmac.new(self._key, f"{line_hash}\0{password}".encode(), hashlib.sha256).digest()
        if mark in self._matched:
            return True
        if not hash_matches(password, line_hash):
            return False
        if len(self._matched) >= self._limit:
            self._matched.clear()  # logins of boxes long gone: start again rather than grow for ever
        self._matched.add(mark)
        return True


def login_from_url(url: object, user: str, proxy: str) -> str | None:
    """The password in a box's proxy URL, when the URL is exactly the form this generator writes for `user` and
    `proxy`; None otherwise (another user, another proxy, anything hand-edited)."""
    if not isinstance(url, str):
        return None
    prefix, suffix = f"http://{user}:", f"@{proxy}"
    if not (url.startswith(prefix) and url.endswith(suffix)):
        return None
    password = url[len(prefix) : len(url) - len(suffix)]
    if not password or not all(c.isalnum() or c in "-_" for c in password):
        return None
    return password


def passwd_hashes(text: str) -> dict[str, str]:
    """`squid-passwd`'s lines as user to hash."""
    out = {}
    for line in text.splitlines():
        user, sep, line_hash = line.partition(":")
        if sep and user:
            out[user] = line_hash
    return out


# ---- what squid reads ----


def shared_files() -> dict[str, str]:
    """The lists every box's include may name, as ConfigMap keys: the `ai-providers` part, and what an open-web
    split box's agents are refused of it. Written on every pass, whatever boxes there are."""
    refused = sorted(set(PARTS["ai-providers"]) - set(PARTS["provider-clis"]))
    return {
        AI_PROVIDERS_LIST: "\n".join(sorted(PARTS["ai-providers"])) + "\n",
        AI_REFUSED_LIST: "\n".join(refused) + "\n",
    }


def box_files(box: BoxEgress) -> dict[str, str]:
    """The box's include file and list files, as ConfigMap keys. Built only from validated ids and hosts.

    A login that may reach the AI provider hosts names the shared list (`AI_PROVIDERS_LIST`) in its acl beside its
    own list, which then leaves them out: the box's agents' login on an unsplit box, and the controller's on a split
    one. Together the two lists are `agent_hosts()` or `ctl_hosts()`.

    Open web: the box's login may reach any host; squid's own rules before the include refuse the block list,
    every port but 443 for CONNECT, and every method but GET and HEAD on 80. On a split box the AI provider hosts
    are refused to the agents' login (every AI call goes through the controller's gateway, which holds the key);
    the controller's login keeps its list.

    Where the flagged providers are on, both logins may also reach a GHE.com tenant's API and Copilot API
    (`GHE_COPILOT_HOST_RE`), through one regex acl beside the lists. Its name keeps the `l_` prefix that every
    generated acl is held to."""
    i = box.box_id
    ghe = box.flagged_providers and box.fixed_hosts is None
    conf = [
        f"# {box.namespace}: generated by the hosted controller, do not edit",
        f"acl b_{i} proxy_auth {box.user}",
    ]
    files: dict[str, str] = {}
    ai = set(PARTS["ai-providers"])
    shared = f'"{SQUID_BOXES_DIR}/{AI_PROVIDERS_LIST}"'
    if ghe:
        conf.append(f"acl l_{i}_ghe dstdom_regex -n -i {GHE_COPILOT_HOST_RE}")
    if box.open_web and box.fixed_hosts is None:
        if box.split:
            # Not the hosts the agents' own CLIs need (Google's token endpoint is in both parts).
            conf += [
                f'acl ai_{i} dstdomain -n "{SQUID_BOXES_DIR}/{AI_REFUSED_LIST}"',
                f"http_access deny b_{i} ai_{i}",
            ]
        conf.append(f"http_access allow b_{i}")
    else:
        hosts = box.agent_hosts()
        conf.append(f'acl l_{i} dstdomain -n "{SQUID_BOXES_DIR}/{i}.list"')
        if box.fixed_hosts is None and not box.split:
            hosts = [h for h in hosts if h not in ai]
            conf.append(f"acl l_{i} dstdomain -n {shared}")
        conf.append(f"http_access allow CONNECT b_{i} l_{i}")
        if ghe:
            conf.append(f"http_access allow CONNECT b_{i} l_{i}_ghe")
        files[f"{i}.list"] = "\n".join(hosts) + "\n"
    if box.split:
        conf += [
            f"acl c_{i} proxy_auth {box.ctl_user}",
            f'acl lc_{i} dstdomain -n "{SQUID_BOXES_DIR}/{i}.ctl.list"',
            f"acl lc_{i} dstdomain -n {shared}",
            f"http_access allow CONNECT c_{i} lc_{i}",
        ]
        if ghe:
            conf.append(f"http_access allow CONNECT c_{i} l_{i}_ghe")
        files[f"{i}.ctl.list"] = "\n".join(h for h in box.ctl_hosts() if h not in ai) + "\n"
    files[f"{i}.conf"] = "\n".join(conf) + "\n"
    return files


class EgressKube(Protocol):
    def login(
        self, namespace: str
    ) -> dict[str, str] | None: ...  # the box's login Secret, decoded; None if missing
    def set_login(self, namespace: str, values: dict[str, str]) -> None: ...
    def boxes_files(self) -> dict[str, str]: ...
    def patch_boxes_files(self, changes: dict[str, str | None]) -> None: ...  # None removes a key
    def passwd(self) -> str: ...
    def set_passwd(self, text: str) -> None: ...


@dataclass
class EgressResult:
    boxes: int = 0
    logins_made: int = 0
    skipped: int = 0  # boxes whose login Secret is missing: render-user hasn't created it yet
    files_changed: int = 0
    passwd_changed: bool = False


def _ensure_login(
    kube: EgressKube,
    box: BoxEgress,
    proxy: str,
    known: Mapping[str, str],
    make_password: Callable[[], str],
    make_salt: Callable[[], str],
    matches: Callable[[str, str], bool] = hash_matches,
) -> tuple[dict[str, str], bool, dict[str, str]] | None:
    """The box's login Secret as it should be (only the URL keys P7 allows), whether that changes it, and each of
    its users' hashes for `squid-passwd`. A login is kept while its URL is ours for that user and `known` (today's
    `squid-passwd`) holds a hash its password matches: so an existing box keeps its `HTTPS_PROXY`. Otherwise it
    gets a new password. None when the box has no login Secret yet."""
    current = kube.login(box.namespace)
    if current is None:
        return None
    wanted = [(URL_KEY, box.user)] + ([(CTL_URL_KEY, box.ctl_user)] if box.split else [])
    values: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for key, user in wanted:
        password = login_from_url(current.get(key), user, proxy)
        line_hash = known.get(user)
        if password is not None and line_hash is not None and matches(password, line_hash):
            values[key] = current[key]
            hashes[user] = line_hash
        else:
            password = make_password()
            values[key] = f"http://{user}:{password}@{proxy}"
            hashes[user] = sha512_crypt(password, make_salt())
    # Anything else in the Secret (an older generator's username, password and hash keys, or a controller login
    # on a box that is no longer split) goes, so the Secret holds only what P7 allows.
    return values, values != current, hashes


def reconcile_once(
    kube: EgressKube,
    boxes: list[BoxEgress],
    proxy: str,
    make_password: Callable[[], str] = new_password,
    make_salt: Callable[[], str] = new_salt,
    rules: HostRules = NO_RULES,
    matches: Callable[[str, str], bool] = hash_matches,
    first: Collection[str] = (),
    newcomers: Callable[[], list[BoxEgress]] | None = None,
) -> EgressResult:
    """One full pass: each box's login, then squid's files and password hashes.

    A box's starter waits for its login, and a pass over hundreds of boxes takes tens of seconds, so a box that
    has just been given to its person must not wait for its turn. `first` names the namespaces to do before the
    rest (the boxes new since the last pass). `newcomers`, asked before each box, returns the boxes as they are
    now: one that isn't in this pass yet (a warm pool box claimed since the pass began) is done next, and is in
    this pass's files and hashes like any other. A box removed or changed since the pass began is left to the
    next pass. `matches` is `hash_matches`, or one that remembers (`MatchedLogins`)."""
    queue = sorted(boxes, key=lambda box: box.namespace not in first) if first else list(boxes)
    queued = {box.namespace for box in queue}
    result = EgressResult()
    files: dict[str, str] = host_rule_files(rules) | shared_files()
    passwd_lines: list[str] = []
    current = kube.boxes_files()
    current_passwd = kube.passwd()
    known = passwd_hashes(current_passwd)
    done = 0
    while done < len(queue):
        if newcomers is not None:
            late = [box for box in newcomers() if box.namespace not in queued]
            queue[done:done] = late
            queued.update(box.namespace for box in late)
        box = queue[done]
        done += 1
        # One box's Secret failing never stops the others, and its error is named by type only, never its text,
        # which could quote what was being written.
        try:
            ensured = _ensure_login(kube, box, proxy, known, make_password, make_salt, matches)
            if ensured is not None and ensured[1]:
                kube.set_login(box.namespace, ensured[0])
                result.logins_made += 1
        except Exception as error:
            # A passing API error must not cut the box off: it keeps what squid already has for it.
            result.skipped += 1
            logger.warning(
                "Egress: could not read or write the login for %s (%s); its box keeps its current list",
                box.namespace,
                type(error).__name__,
            )
            i = box.box_id
            files.update(
                {
                    k: v
                    for k, v in current.items()
                    if k in (f"{i}.conf", f"{i}.list", f"{i}.ctl.list")
                }
            )
            passwd_lines += [
                line
                for line in current_passwd.splitlines()
                if line.split(":", 1)[0] in (box.user, box.ctl_user)
            ]
            continue
        if ensured is None:
            result.skipped += 1
            logger.warning(
                "Egress: %s has no %s Secret yet; its box reaches nothing",
                box.namespace,
                LOGIN_SECRET,
            )
            continue
        files.update(box_files(box))
        passwd_lines += [f"{user}:{line_hash}" for user, line_hash in ensured[2].items()]
    result.boxes = len(queue)
    changes: dict[str, str | None] = {k: v for k, v in files.items() if current.get(k) != v}
    changes.update({k: None for k in current if k not in files})
    if changes:
        kube.patch_boxes_files(changes)
        result.files_changed = len(changes)
    passwd = "\n".join(sorted(passwd_lines, key=lambda line: line.split(":", 1)[0])) + (
        "\n" if passwd_lines else ""
    )
    if current_passwd != passwd:
        kube.set_passwd(passwd)
        result.passwd_changed = True
    logger.info(
        "Egress: %d boxes, %d logins made, %d skipped, %d files changed, passwords %s",
        result.boxes,
        result.logins_made,
        result.skipped,
        result.files_changed,
        "changed" if result.passwd_changed else "unchanged",
    )
    return result


# ---- the Kubernetes calls, and no others ----


class EgressKubeApi:
    """get and patch on three named objects: each box's login Secret, and squid's ConfigMap and Secret in
    `egress-proxy`. Never a list, a create, or squid's pods."""

    def __init__(
        self,
        call: Callable[..., dict],
        proxy_namespace: str = "egress-proxy",
        hosted_namespace: str = "switch-hosted",
        own_namespace: str = "egress-lists",
    ):
        self._call = call  # one client, its token read fresh on every call
        self._ns = proxy_namespace
        self._hosted_ns = hosted_namespace
        self._own_ns = own_namespace

    def _secret_data(self, namespace: str, name: str) -> dict[str, str]:
        """A Secret's data, each value base64-decoded strictly. Any error (a 403, a 404) is raised as it is."""
        secret = self._call("GET", f"/api/v1/namespaces/{namespace}/secrets/{name}")
        data = secret.get("data") if isinstance(secret, dict) else None
        out = {}
        for key, value in (data or {}).items():
            try:
                out[key] = base64.b64decode(value, validate=True).decode()
            except (ValueError, UnicodeDecodeError):
                raise EgressConfigError(f"{name}: a value is not valid base64 text") from None
        return out

    def box_map(self) -> dict[str, str]:
        """`box-map`, read by name (the generator's `get` on that one name): machine id to box namespace,
        refused whole if any entry is off, as the mounted map is."""
        boxes: dict[str, str] = {}
        for key, value in self._secret_data(self._hosted_ns, BOX_MAP_SECRET).items():
            namespace = value.strip()
            if not NAMESPACE_RE.fullmatch(namespace):
                raise EgressConfigError("box-map: an entry is not a user box namespace")
            try:
                boxes[str(UUID(key))] = namespace
            except ValueError:
                raise EgressConfigError("box-map: a key is not a machine id") from None
        if len(set(boxes.values())) != len(boxes):
            raise EgressConfigError("box-map: a namespace is listed more than once")
        return boxes

    def box_owners(self) -> dict[str, str]:
        """`box-owners`, read by name (the generator's `get` on that one name): box-keyed namespace to its owner's
        keyed id.

        Unlike the box map, a bad entry is skipped, not the whole list refused. The list is add-only, so a bad entry
        could never be taken out again, and refusing the whole list would hold every box's egress at the last good
        pass for good (and give none at all after a restart). Skipped, the bad entry's box has no owner here, so it
        gets no login (fail closed, as `parse_egress` does for any box-keyed box with no owner), and every other box
        is unaffected. Each skip is logged as an alert, naming the namespace only when it is a box-keyed name, and
        never the value."""
        owners: dict[str, str] = {}
        for key, value in self._secret_data(self._hosted_ns, BOX_OWNERS_SECRET).items():
            owner = value.strip()
            if not is_box_keyed(key):
                logger.error("box-owners ALERT: an entry is not a box-keyed namespace; skipped.")
                continue
            if not KEYED_ID_RE.fullmatch(owner):
                logger.error(
                    "box-owners ALERT: %s's owner is not a keyed id; skipped, so it gets no egress.",
                    key,
                )
                continue
            owners[key] = owner
        return owners

    def box_removals(self) -> dict[str, str]:
        """`box-removals` in `switch-hosted`, by name: retired box namespaces, which get no login. A list not made yet
        is empty; any other error is raised, and the caller keeps every box."""
        try:
            secret = self._call(
                "GET", f"/api/v1/namespaces/{self._hosted_ns}/secrets/{REMOVALS_SECRET}"
            )
        except HTTPError as error:
            if error.code == 404:
                return {}
            raise
        return removals_from_secret(secret)

    def live_box_map(self) -> dict[str, str]:
        """The box map less its retired boxes. If `box-removals` can't be read, the whole map, logged."""
        boxes = self.box_map()
        try:
            return live_boxes(boxes, self.box_removals())
        except Exception as error:
            logger.warning(
                "box-removals unreadable (%s); keeping every box's login.", type(error).__name__
            )
            return boxes

    def egress_held(self) -> set[str] | None:
        """`egress-held` in `switch-hosted`, read by name (the generator's `get` on that one name): the box namespaces
        the scaler holds without a proxy login (Core's `egress: false`). None when it can't be read, missing
        included: the caller then keeps every login, and alerts. A key that isn't a box namespace is skipped."""
        try:
            cm = self._call(
                "GET", f"/api/v1/namespaces/{self._hosted_ns}/configmaps/{EGRESS_HELD_CONFIGMAP}"
            )
        except Exception as error:
            logger.error(
                "egress-held ALERT: not readable (%s); keeping every box's login.",
                type(error).__name__,
            )
            return None
        held = set()
        for key in (cm.get("data") if isinstance(cm, dict) else None) or {}:
            if NAMESPACE_RE.fullmatch(key):
                held.add(key)
            else:
                logger.error("egress-held ALERT: an entry is not a box namespace; skipped.")
        return held

    def settings(self) -> str:
        """The operator's egress settings, as the text of `egress-settings`' one key."""
        data = self._secret_data(self._own_ns, SETTINGS_SECRET)
        if set(data) != {SETTINGS_KEY}:
            raise EgressConfigError(f"{SETTINGS_SECRET} must hold exactly one key, {SETTINGS_KEY}")
        return data[SETTINGS_KEY]

    @staticmethod
    def _login_path(namespace: str) -> str:
        if not NAMESPACE_RE.fullmatch(namespace) and namespace != GATE_NAMESPACE:
            raise ValueError("not a user box namespace, or the gate's")
        return f"/api/v1/namespaces/{namespace}/secrets/{LOGIN_SECRET}"

    def login(self, namespace: str) -> dict[str, str] | None:
        try:
            secret = self._call("GET", self._login_path(namespace))
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        return {k: base64.b64decode(v).decode() for k, v in (secret.get("data") or {}).items()}

    def set_login(self, namespace: str, values: dict[str, str]) -> None:
        current = self.login(namespace) or {}
        data: dict[str, str | None] = {
            k: base64.b64encode(v.encode()).decode() for k, v in values.items()
        }
        data.update({k: None for k in current if k not in values})
        self._call("PATCH", self._login_path(namespace), {"data": data})

    def boxes_files(self) -> dict[str, str]:
        cm = self._call("GET", f"/api/v1/namespaces/{self._ns}/configmaps/{BOXES_CONFIGMAP}")
        return dict(cm.get("data") or {})

    def patch_boxes_files(self, changes: dict[str, str | None]) -> None:
        self._call(
            "PATCH",
            f"/api/v1/namespaces/{self._ns}/configmaps/{BOXES_CONFIGMAP}",
            {"data": changes},
        )

    def passwd(self) -> str:
        secret = self._call("GET", f"/api/v1/namespaces/{self._ns}/secrets/{PASSWD_SECRET}")
        value = (secret.get("data") or {}).get(PASSWD_KEY)
        return base64.b64decode(value).decode() if value else ""

    def set_passwd(self, text: str) -> None:
        self._call(
            "PATCH",
            f"/api/v1/namespaces/{self._ns}/secrets/{PASSWD_SECRET}",
            {"data": {PASSWD_KEY: base64.b64encode(text.encode()).decode()}},
        )


# ---- the box template check ----

TEMPLATE_KEYS = {"https_proxy", "ctl_https_proxy"}


CREDENTIAL_WORDS = ("TOKEN", "PASSWORD", "SECRET", "KEY")


def _literal_credential(env: dict) -> str | None:
    """Why an env entry carries a credential as a plain value, or None. A spec is
    readable by anything that can read pods, so a credential must only ever come in by reference
    (`secretKeyRef`): never a literal value under a credential-like name, and never a proxy URL
    with a login in it."""
    value = env.get("value")
    if not isinstance(value, str) or value == "":
        return None
    env_name = str(env.get("name", "")).upper()
    if any(word in env_name for word in CREDENTIAL_WORDS):
        return f"sets {env.get('name')!r} as a plain value; credentials come only by secretKeyRef"
    if env_name.endswith("_PROXY") and "@" in value:
        return (
            f"puts a login in {env.get('name')!r} as a plain value; it comes only by secretKeyRef"
        )
    return None


# The one volume of the login Secret a box may have: the starter's presence check of one key (`box_operator`).
LOGIN_CHECK_VOLUME = {
    "name": "login-check",
    "secret": {
        "secretName": LOGIN_SECRET,
        "optional": True,
        "defaultMode": 0o440,
        "items": [{"key": "https_proxy", "path": "https_proxy"}],
    },
}


def check_box_pod_spec(pod_spec: dict, split: bool, controller: str = "controller") -> list[str]:
    """Problems with how a box's pod takes its proxy logins, for render-user to refuse before applying. The login
    Secret holds both logins on a split box, so each container must take only its own key, one value at a time:
    - no container loads the whole Secret (`envFrom`), and no volume mounts it, but for one exception: the starter
      container's `login-check` volume, exactly one key (`https_proxy`) by `items`, mounted by the starter alone,
      read-only, to check it's there (warm pool);
    - a container other than the controller takes `https_proxy` only, never a `ctl_` key;
    - the controller takes `ctl_https_proxy` only on a split box.
    """
    problems = []
    login_volumes = set()
    for volume in pod_spec.get("volumes") or []:
        sources = [volume.get("secret") or {}] + [
            src.get("secret") or {} for src in (volume.get("projected") or {}).get("sources") or []
        ]
        if any(src.get("secretName", src.get("name")) == LOGIN_SECRET for src in sources):
            login_volumes.add(volume.get("name"))
            if volume != LOGIN_CHECK_VOLUME:
                problems.append(f"volume {volume.get('name')!r} mounts {LOGIN_SECRET}")
    containers = list(pod_spec.get("initContainers") or []) + list(pod_spec.get("containers") or [])
    starters = {c.get("name") for c in pod_spec.get("initContainers") or []}
    for container in containers:
        for mount in container.get("volumeMounts") or []:
            if mount.get("name") not in login_volumes:
                continue
            if container.get("name") != "starter" or "starter" not in starters:
                problems.append(f"container {container.get('name')!r} mounts {LOGIN_SECRET}")
            elif mount.get("readOnly") is not True or "subPath" in mount:
                problems.append(f"the starter mounts {LOGIN_SECRET} other than read-only and whole")
    for container in containers:
        name = container.get("name")
        for source in container.get("envFrom") or []:
            if (source.get("secretRef") or {}).get("name") == LOGIN_SECRET:
                problems.append(f"container {name!r} loads all of {LOGIN_SECRET} (envFrom)")
        for env in container.get("env") or []:
            literal = _literal_credential(env)
            if literal:
                problems.append(f"container {name!r} {literal}")
            ref = (env.get("valueFrom") or {}).get("secretKeyRef") or {}
            if ref.get("name") != LOGIN_SECRET:
                continue
            key = ref.get("key")
            if key not in TEMPLATE_KEYS:
                problems.append(
                    f"container {name!r} takes key {key!r}, which no container may take"
                )
            elif key.startswith("ctl_") and name != controller:
                problems.append(f"container {name!r} takes the controller's login ({key})")
            elif key.startswith("ctl_") and not split:
                problems.append(f"container {name!r} takes {key} on a box that isn't split")
    return problems


def check_template_main(argv: list[str] | None = None) -> int:
    """`switch-egress-check-template POD_SPEC.json [--split]`: render-user runs it on the rendered StatefulSet
    (as JSON, from `kubectl create --dry-run=client -o json`) and refuses to apply on any problem."""
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    split = "--split" in args
    paths = [a for a in args if a != "--split"]
    if len(paths) != 1:
        print("usage: switch-egress-check-template STATEFULSET.json [--split]", file=sys.stderr)
        return 2
    doc = json.loads(Path(paths[0]).read_text())
    spec = doc.get("spec", {}).get("template", {}).get("spec", doc)
    problems = check_box_pod_spec(spec, split)
    for problem in problems:
        print(f"REFUSE: {problem}", file=sys.stderr)
    return 1 if problems else 0


def without_held(boxes: list[BoxEgress], held: set[str] | None) -> list[BoxEgress]:
    """The boxes, less those the scaler holds without a proxy login (`egress-held`): no login and no squid include
    for them, so squid refuses them. `None` (the list couldn't be read) leaves every box as it is: fail open, since a
    held box is already scaled to 0 by then, and `egress_held` has logged the alert."""
    if not held:
        return boxes
    return [box for box in boxes if box.namespace not in held]


# ---- the loop ----


CHECK_S = 3.0  # how often the box map and settings are read (two `get`s by name)


def run(
    kube: EgressKube,
    load: Callable[[], list[BoxEgress]],
    proxy: str,
    interval: float = 30.0,
    stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
    check: float = CHECK_S,
    clock: Callable[[], float] = time.monotonic,
    load_rules: Callable[[], HostRules] = lambda: NO_RULES,
) -> None:
    """Reads the settings and box map every `check` (3 s): two `get`s by name. A full pass (each box's login,
    squid's files) runs at once when what they say changed, so a new or removed box reaches squid within
    seconds, and otherwise every `interval`, as before. A failed pass is retried after a wait that doubles
    from `check` up to `interval`. A read that is refused leaves squid's current files as they are: the error
    says which part, and nothing is rewritten; it is logged once, then again each `interval` while it lasts.

    The same read goes on every `check` inside a full pass too (`reconcile_once`'s `newcomers`), so a box that
    appears while a pass is running gets its login then, not after that pass and most of the next. A pass does
    the boxes new since the last one first."""
    matches = MatchedLogins()
    looked = {"at": clock()}

    def newcomers() -> list[BoxEgress]:
        if clock() - looked["at"] < check:
            return []
        looked["at"] = clock()
        try:
            return load()
        except (EgressConfigError, ScalerConfigError, OSError, ValueError):
            return []  # the loop's own read reports a refused one after the pass

    last: tuple[list[BoxEgress], HostRules] | None = None
    last_pass: float | None = None
    retry_at = 0.0
    backoff = check
    refused_logged: float | None = None
    while not stop():
        now = clock()
        try:
            boxes = load()
            rules = load_rules()
        except (EgressConfigError, ScalerConfigError, OSError, ValueError) as error:
            if refused_logged is None or now - refused_logged >= interval:
                logger.error(
                    "Egress: the settings or box map was refused, nothing changed: %s", error
                )
                refused_logged = now
        else:
            refused_logged = None
            due = last_pass is None or (boxes, rules) != last or now - last_pass >= interval
            if due and now >= retry_at:
                before = {box.namespace for box in last[0]} if last is not None else set()
                looked["at"] = now  # the pass has this read: the next is a `check` into it
                try:
                    reconcile_once(
                        kube,
                        boxes,
                        proxy,
                        rules=rules,
                        matches=matches,
                        first={box.namespace for box in boxes} - before,
                        newcomers=newcomers,
                    )
                except Exception as error:
                    logger.error("Egress: pass failed (%s); retrying", type(error).__name__)
                    retry_at = now + backoff
                    backoff = min(backoff * 2, interval)
                else:
                    last, last_pass, backoff, retry_at = (boxes, rules), now, check, 0.0
        sleep(check)


ENV_DEFAULT_PARTS = (
    "SWITCH_EGRESS_DEFAULT_PARTS"  # comma-separated; roll-out step 2 is "github", step 3 is ""
)
# A box with no entry of its own (every box provisioning makes) is split unless this says otherwise: template v2.3's controller
# reads `ctl_https_proxy`, so without it the box's pod can't start.
ENV_DEFAULT_SPLIT = "SWITCH_EGRESS_DEFAULT_SPLIT"
# `true`: every box with a login gets the open web (`BoxEgress.open_web`); `false` or unset, the per-box allow-lists.
ENV_OPEN = "SWITCH_EGRESS_OPEN"
ENV_PROXY = "SWITCH_EGRESS_PROXY"  # host:port of squid, as boxes reach it
# switch-core's own list of the flags it turns on (comma-separated): only `FLAGGED_PROVIDERS_FLAG` is read here.
ENV_FEATURE_FLAGS = "FEATURE_FLAGS_ENABLED"
PROXY_RE = re.compile(r"[a-z0-9.-]+:[0-9]{1,5}")
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def open_web_from_env(env: Mapping[str, str]) -> bool:
    value = env.get(ENV_OPEN, "false").strip() or "false"
    if value not in ("true", "false"):
        raise EgressConfigError(f"{ENV_OPEN} must be true or false")
    return value == "true"


def flagged_providers_from_env(env: Mapping[str, str]) -> bool:
    """Whether this deployment turns on switch-core's flagged providers (`FEATURE_FLAGS_ENABLED` naming
    `additional_agent_providers`), so every box's agents may reach their hosts (`PROVIDER_PARTS`). Unset: off."""
    flags = {flag.strip() for flag in env.get(ENV_FEATURE_FLAGS, "").split(",")}
    return FLAGGED_PROVIDERS_FLAG in flags


def default_split_from_env(env: Mapping[str, str]) -> bool:
    value = env.get(ENV_DEFAULT_SPLIT, "true").strip() or "true"
    if value not in ("true", "false"):
        raise EgressConfigError(f"{ENV_DEFAULT_SPLIT} must be true or false")
    return value == "true"


def main(env: Mapping[str, str] | None = None, sa_dir: Path = SA_DIR) -> int:
    """`switch-egress-lists`: in the cluster, under its own service account, egress-lists. The box map and
    the settings are read through the API each pass, by name; the account's token is read fresh on every call."""
    from .workers_main import (
        InClusterKubeApi,
        in_cluster_server,
    )  # the same fresh-token client the workers use

    env = os.environ if env is None else env
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    proxy = env.get(ENV_PROXY, "squid.egress-proxy.svc:3128")
    parts = tuple(p for p in env.get(ENV_DEFAULT_PARTS, "").split(",") if p)
    if not PROXY_RE.fullmatch(proxy):
        logger.error("%s must be host:port", ENV_PROXY)
        return 2
    try:
        split = default_split_from_env(env)
        open_web = open_web_from_env(env)
        flagged = flagged_providers_from_env(env)
        server = in_cluster_server(env)
    except (
        ValueError
    ) as error:  # EgressConfigError, WorkersConfigError: their messages name no value
        logger.error("Not starting: %s", error)
        return 2
    api = EgressKubeApi(InClusterKubeApi(server, sa_dir / "token", str(sa_dir / "ca.crt"))._call)
    stopping = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.__setitem__("now", True))
    run(
        api,
        lambda: without_held(
            parse_egress(
                api.settings(),
                api.live_box_map(),
                parts,
                split,
                open_web,
                api.box_owners(),
                flagged_providers=flagged,
            ),
            api.egress_held(),
        ),
        proxy,
        stop=lambda: stopping["now"],
        load_rules=lambda: parse_host_rules(api.settings()),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
