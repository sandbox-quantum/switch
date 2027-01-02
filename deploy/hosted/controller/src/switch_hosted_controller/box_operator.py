"""A user's box, made on Core's request (`switch-box-operator`).

Core writes a run-once "provision" action when an allowed user with no box adds their first cloud agent. This
claims it, makes the box's objects from one fixed template (this module, never anything from Core), adds the box map
entry and reports the result. The existing parts then do what they do today: allow-lists fills the box's proxy login,
and the scaler asks Core for the enrolment code and starts the box. So this never sees a code or a login.

- From Core it takes only the machine id, the user's keyed id and a size name, each checked against a fixed form.
- The namespace is `agents-user-<keyed id>`, matched to the admission policy's exact pattern before any call.
- Create-only. Every name is fixed, and an object that already exists must match what this would make, or the action
  fails at that step and nothing is changed. A retry, or a restart partway through, carries on where it stopped.
  On a box made earlier, only the image (pinned and on `allowed_images`) and the size (one configured size, the
  same for the agents container, its memory setting and the agents disk) may differ.
- The box map only ever gains entries, and never past the ceiling.
- Log lines carry action ids, machine ids, namespaces, step codes and HTTP statuses only.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import re
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from uuid import UUID

from . import server_endpoint as endpoint
from .box_image_rollout import (
    DEFAULT_MAX_MOVES_PER_PASS,
    DEFAULT_READY_WITHIN_S,
    DEFAULT_SOAK_S,
    DEFAULT_STOP_AFTER_FAILURES,
    DEFAULT_STOP_FAILURE_SHARE,
    MAX_HISTORY,
    OLD_STAGES,
    STAGES,
    URGENCIES,
    Check,
    Health,
    Moved,
    Rollout,
    RolloutKube,
    RolloutSettings,
    drain_backlog,
    move_first,
    note_moved_back,
    rollout_pass,
    rollout_summary,
    short_digest,
    summary_for_older_core,
)
from .box_image_update import BoxChanged
from .box_names import (
    BOX_NAMESPACE_RE,
    KNOWN_BOX_NAMESPACE_RE,
    REMOVALS_SECRET,
    USER_LABEL,
    box_namespace,
    is_box_keyed,
    live_boxes,
    name_label,
    user_namespace,
)
from .egress_lists import LOGIN_SECRET, check_box_pod_spec
from .registration_codes import REGISTERED_KEY

logger = logging.getLogger(__name__)

USER_RE = re.compile(r"k1-[0-9a-f]{16}")
NAMESPACE_RE = BOX_NAMESPACE_RE  # exact, both shapes, as the admission policy (P1) (`box_names`)
MACHINE_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ACTION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
CLAIM_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_-]{16,64}"
)  # Core: token_urlsafe(24), 32 chars; at most 64
SIZE_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,31}")  # as Core checks it
ZONE_RE = re.compile(r"[a-z]{2}-[a-z]+-[0-9][a-z]")
DIGEST_IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9./-]*(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}")
MAX_ALLOWED_IMAGES = 20
# The most boxes `ceiling` may allow: Core's own limit (`hosted_box_ceiling`).
MAX_CEILING = 50_000
MAX_EARLIER_BOX_CAS = 4
MAX_BOX_CA_BYTES = 64 * 1024
PEM_BUNDLE_RE = re.compile(
    r"(-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n?)+", re.ASCII
)

MANAGED_BY = "switch-hosted"
ENROL_SECRET = "switch-enrol"
CA_CONFIGMAP = "switch-ca"
SETTINGS_CONFIGMAP = "claude-managed-settings"
BOX_WATCH = (
    "switch-box-watch"  # the one RoleBinding, to the admin-made ClusterRole of the same name (P8)
)
# Restart: one RoleBinding to the admin-made ClusterRole of the same name (get and delete on `box-0` only), made
# with every box from template v2.3. No Role is ever made here.
BOX_RESTART = "switch-operator-restart"
CONTROLLER_ACCOUNT = "switch-hosted-controller"
CONTROLLER_HOME = "switch-hosted"
MACHINE_NAME = "Switch cloud"  # what the user sees on their Machines page
# The box gateway's daily call cap, which boxes made before it was removed still carry (`_earlier_templates`).
DAILY_CALLS_ENV = "SWITCH_CONTROLLER_GATEWAY_DAILY_CALLS"

# The failure codes Core accepts in a result. Core records the claim itself; every step
# here is safe to repeat, so a retried action needs no record of how far the last try got.
FAILURES = ("name_refused", "policy_refused", "object_refused", "box_map_failed", "ceiling_reached")
# A bind's own failures (Core's contract): before B2, `bind_machine_mismatch` and `bind_closed` leave the pool box
# reapable; `bind_owner_taken` should never happen, and Core alerts on it.
BIND_FAILURES = ("bind_machine_mismatch", "bind_closed", "bind_owner_taken")
POOL, BIND, UPDATE = "pool", "bind", "update"
# Where an `update` action (a box moved at its owner's press) stopped: not this machine's live box, the rollout not
# open to it (paused, stopped, or no pass yet on this target), the box awake, the box changed
# between the read and the write, an image to move back to that isn't allowed, or the cluster refusing.
UPDATE_FAILURES = (
    "update_not_mapped",
    "update_rollout_closed",
    "update_box_awake",
    "update_box_changed",
    "update_image_not_allowed",
    "object_refused",
)
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
SHORT_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{12}")
# A release name as the configuration gives it (`releases`): what a person sees as their cloud device's version.
RELEASE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,31}")
# The most release names Core takes with a claim (`image_names`): one more and it refuses the whole report.
MAX_RELEASES = 32
POOL_MAP_SECRET = "pool-map"  # in switch-hosted: pool box id -> namespace, add-only (P5-style)
BOX_OWNERS_SECRET = (
    "box-owners"  # in switch-hosted: namespace -> user keyed id, add-only (P5-style)
)


class ConfigError(ValueError):
    pass


class ActionError(ValueError):
    """Core handed something that isn't a provision action this operator can act on."""


class Mismatch(Exception):
    """An object already exists under a fixed name, and isn't the one this would make."""


class BoxMapConflict(Exception):
    """The box map changed between reading and writing it."""


class ProvisionFailed(Exception):
    def __init__(self, code: str):
        if code not in FAILURES + BIND_FAILURES + UPDATE_FAILURES:
            raise ValueError(f"not a failure code Core accepts: {code!r}")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BoxSize:
    disk: str
    cpu_request: str
    cpu_limit: str
    memory_request: str
    memory_limit: str


# Keys an older `rollout:` block may still have, read and ignored: there are no canary boxes now (every box moves at
# its next quiet moment, and an owner's Update is offered from publication).
IGNORED_ROLLOUT_KEYS = ("canary", "canary_needs_core")
# `rollout.resume`: any short word; a new one lifts a stop.
RESUME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
# The longest a moved box may take to come ready after its wake before the rollout stops: a day.
MAX_READY_WITHIN_S = 24 * 3600.0


@dataclass(frozen=True)
class RolloutConfig:
    """The `rollout:` block: whether the update pass is paused, how long a moved box may take to come ready after its
    next wake before the rollout stops, and the update's urgency (the same word Core gets in `HOSTED_BOX_UPDATE`):
    `critical` moves every asleep box at once with no cap, `high` and `low` under the speed limit. `ignored`: the keys
    from before it took and ignored (`IGNORED_ROLLOUT_KEYS`)."""

    paused: bool = False
    ready_within_s: float = DEFAULT_READY_WITHIN_S
    urgency: str = "low"
    # How long a box ready on the target must stay ready, without a break, before its wake is proven.
    soak_s: float = DEFAULT_SOAK_S
    # The stop threshold: this many failed wakes, or this share of the wakes checked if more.
    stop_after_failures: int = DEFAULT_STOP_AFTER_FAILURES
    stop_failure_share: float = DEFAULT_STOP_FAILURE_SHARE
    # Change it to lift a stop once the cause is dealt with; None: nothing to lift.
    resume: str | None = None
    # The most boxes moved in one pass (a speed limit, not batches).
    max_moves_per_pass: int = DEFAULT_MAX_MOVES_PER_PASS
    ignored: tuple[str, ...] = ()


def rollout_config_from(raw: Any) -> RolloutConfig:
    """`rollout:`, refused whole if anything in it is off. Absent: the pass runs with the defaults. The keys from
    before canaries went (`IGNORED_ROLLOUT_KEYS`) are taken, whatever they hold, and ignored."""
    if raw is None:
        return RolloutConfig()
    if not isinstance(raw, dict):
        raise ConfigError("rollout must be an object")
    unknown = set(raw) - {
        "paused",
        "ready_within_s",
        "urgency",
        "soak_s",
        "stop_after_failures",
        "stop_failure_share",
        "resume",
        "max_moves_per_pass",
        *IGNORED_ROLLOUT_KEYS,
    }
    if unknown:
        raise ConfigError(f"unknown rollout keys: {sorted(unknown)}")
    paused = raw.get("paused", False)
    if not isinstance(paused, bool):
        raise ConfigError("rollout.paused must be true or false")
    ready = raw.get("ready_within_s", DEFAULT_READY_WITHIN_S)
    if (
        not isinstance(ready, (int, float))
        or isinstance(ready, bool)
        or not 60 <= ready <= MAX_READY_WITHIN_S
    ):
        raise ConfigError(
            f"rollout.ready_within_s must be a number of seconds from 60 to {int(MAX_READY_WITHIN_S)}"
        )
    urgency = raw.get("urgency", "low")
    if urgency not in URGENCIES:
        raise ConfigError(f"rollout.urgency must be one of {list(URGENCIES)}")
    soak = raw.get("soak_s", min(DEFAULT_SOAK_S, ready / 2))
    if not isinstance(soak, (int, float)) or isinstance(soak, bool) or not 0 <= soak < ready:
        raise ConfigError(
            "rollout.soak_s must be a number of seconds from 0 to below rollout.ready_within_s"
        )
    after = raw.get("stop_after_failures", DEFAULT_STOP_AFTER_FAILURES)
    if not isinstance(after, int) or isinstance(after, bool) or not 1 <= after <= 1000:
        raise ConfigError("rollout.stop_after_failures must be a whole number from 1 to 1000")
    share = raw.get("stop_failure_share", DEFAULT_STOP_FAILURE_SHARE)
    if not isinstance(share, (int, float)) or isinstance(share, bool) or not 0 <= share <= 1:
        raise ConfigError("rollout.stop_failure_share must be a number from 0 to 1")
    resume = raw.get("resume")
    if resume is not None and not (isinstance(resume, str) and RESUME_RE.fullmatch(resume)):
        raise ConfigError(
            "rollout.resume must be a word of 1 to 64 letters, digits, '.', '_' or '-'"
        )
    moves = raw.get("max_moves_per_pass", DEFAULT_MAX_MOVES_PER_PASS)
    if not isinstance(moves, int) or isinstance(moves, bool) or not 1 <= moves <= 10_000:
        raise ConfigError("rollout.max_moves_per_pass must be a whole number from 1 to 10000")
    return RolloutConfig(
        paused=paused,
        ready_within_s=float(ready),
        urgency=urgency,
        soak_s=float(soak),
        stop_after_failures=after,
        stop_failure_share=float(share),
        resume=resume,
        max_moves_per_pass=moves,
        ignored=tuple(key for key in IGNORED_ROLLOUT_KEYS if key in raw),
    )


@dataclass(frozen=True)
class OperatorConfig:
    server_host: str  # Core's host name: its URL, and NO_PROXY
    server_cidrs: tuple[
        str, ...
    ]  # the private ranges it resolves to: the box's one direct route out, on 443
    server_url: str
    image: str
    storage_class: str
    proxy_host: str
    proxy_port: int
    zones: tuple[str, ...]
    sizes: Mapping[str, BoxSize]
    ceiling: int
    default_size: str
    ca_cert: str  # the test CA's public certificate, from the operator's own mounted file
    managed_settings: str  # the managed settings JSON, from the operator's own mounted file
    split: bool = True
    extra: Mapping[str, Any] = field(default_factory=dict)
    # The images an existing box may run: `image` plus the earlier digests still in use.
    allowed_images: frozenset[str] = frozenset()
    # Earlier CA bundles an existing box's `switch-ca` may still hold, each exactly as the operator's `box-ca.crt`
    # was then (a CA renewal changes the bundle). Without the earlier one listed, a renewal would make every box made
    # before it "not ours" on re-claim.
    earlier_box_cas: tuple[str, ...] = ()
    # The update pass: moving asleep boxes to `image` (`box_image_rollout`).
    rollout: RolloutConfig = field(default_factory=lambda: RolloutConfig())
    # The release name of `image` and each of `allowed_images`, where the configuration gives one (`releases`), by
    # image: reported to Core by digest, so a person sees their cloud device's version by name.
    releases: Mapping[str, str] = field(default_factory=dict)

    def image_allowed(self, image: Any) -> bool:
        return (
            isinstance(image, str)
            and DIGEST_IMAGE_RE.fullmatch(image) is not None
            and (image == self.image or image in self.allowed_images)
        )


def _canonical_cpu(quantity: str) -> bool:
    """Whole cores or millicores, in the one form the API server stores: 4 and 500m, never 4000m or 0.5. Resources
    on an existing box are compared exactly, so any other form would never match one of this operator's own boxes."""
    if re.fullmatch(r"[1-9][0-9]{0,5}", quantity):
        return True
    millis = re.fullmatch(r"([1-9][0-9]{0,8})m", quantity)
    return millis is not None and int(millis.group(1)) % 1000 != 0


def _canonical_bytes(quantity: str, units: Sequence[str]) -> bool:
    """A whole number of one binary unit, the largest that holds it exactly (as the API server stores it): 1536Mi and
    2Gi, never 1.5Gi or 2048Mi."""
    match = re.fullmatch(r"([1-9][0-9]{0,6})(Mi|Gi|Ti)", quantity)
    if match is None or match.group(2) not in units:
        return False
    return int(match.group(1)) % 1024 != 0


def config_from(raw: Any, ca_cert: str, managed_settings: str) -> OperatorConfig:
    """The operator's configuration, refused whole if anything in it is off."""
    if not isinstance(raw, dict):
        raise ConfigError("the configuration must be an object")
    known = {
        "server_host", "server_cidrs", "server_url", "image", "storage_class", "proxy_host", "proxy_port", "zones", "sizes",
        "ceiling", "default_size", "split", "allowed_images", "earlier_box_cas", "rollout", "releases",
    }  # fmt: skip
    if "server_ip" in raw:
        raise ConfigError("server_ip is no longer read: give server_host and server_cidrs instead")
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"unknown configuration keys: {sorted(unknown)}")
    try:
        server_host = endpoint.server_host(raw.get("server_host"))
        server_cidrs = endpoint.server_cidrs(raw.get("server_cidrs"))
        server_url = endpoint.check_server_url(raw.get("server_url"), server_host)
    except endpoint.EndpointError as exc:
        raise ConfigError(str(exc)) from None
    image = raw.get("image")
    if not isinstance(image, str) or not DIGEST_IMAGE_RE.fullmatch(image):
        raise ConfigError("image must be pinned by its full sha256 digest")
    allowed_raw = raw.get("allowed_images", [])
    if (
        not isinstance(allowed_raw, list)
        or len(allowed_raw) > MAX_ALLOWED_IMAGES
        or not all(isinstance(i, str) and DIGEST_IMAGE_RE.fullmatch(i) for i in allowed_raw)
        or len(set(allowed_raw)) != len(allowed_raw)
    ):
        raise ConfigError(
            f"allowed_images must be a list of at most {MAX_ALLOWED_IMAGES} distinct images, each pinned by its"
            " full sha256 digest"
        )
    storage_class = raw.get("storage_class")
    if not isinstance(storage_class, str) or not re.fullmatch(r"[a-z0-9-]{1,63}", storage_class):
        raise ConfigError("storage_class must be a storage class name")
    proxy_host = raw.get("proxy_host")
    if not isinstance(proxy_host, str) or not re.fullmatch(r"[a-z0-9.-]{1,253}", proxy_host):
        raise ConfigError("proxy_host must be a host name")
    proxy_port = raw.get("proxy_port")
    if (
        not isinstance(proxy_port, int)
        or isinstance(proxy_port, bool)
        or not 1 <= proxy_port <= 65535
    ):
        raise ConfigError("proxy_port must be a port")
    zones = raw.get("zones")
    if (
        not isinstance(zones, list)
        or not zones
        or not all(isinstance(z, str) and ZONE_RE.fullmatch(z) for z in zones)
        or len(set(zones)) != len(zones)
    ):
        raise ConfigError("zones must be a non-empty list of distinct zone names")
    sizes_raw = raw.get("sizes")
    if not isinstance(sizes_raw, dict) or not sizes_raw:
        raise ConfigError("sizes must be a non-empty object")
    sizes: dict[str, BoxSize] = {}
    for name, size in sizes_raw.items():
        if not SIZE_RE.fullmatch(name) or not isinstance(size, dict):
            raise ConfigError("each size needs a plain name and an object")
        keys = ("disk", "cpu_request", "cpu_limit", "memory_request", "memory_limit")
        if set(size) != set(keys) or not all(isinstance(size[k], str) for k in keys):
            raise ConfigError(f"size {name!r} needs exactly {', '.join(keys)}, each a quantity")
        if not all(_canonical_cpu(size[k]) for k in ("cpu_request", "cpu_limit")):
            raise ConfigError(
                f"size {name!r}: cpu as whole cores or millicores, as the API server stores it (500m, 4)"
            )
        memory_units = ("Mi", "Gi")
        if not all(
            _canonical_bytes(size[k], memory_units) for k in ("memory_request", "memory_limit")
        ) or not _canonical_bytes(size["disk"], (*memory_units, "Ti")):
            raise ConfigError(
                f"size {name!r}: memory in Mi or Gi and disk in Mi, Gi or Ti, each as the API server"
                " stores it (1536Mi, not 1.5Gi; 1Gi, not 1024Mi)"
            )
        sizes[name] = BoxSize(**{k: size[k] for k in keys})
    ceiling = raw.get("ceiling")
    if not isinstance(ceiling, int) or isinstance(ceiling, bool) or not 1 <= ceiling <= MAX_CEILING:
        raise ConfigError(f"ceiling must be a whole number from 1 to {MAX_CEILING}")
    default_size = raw.get("default_size")
    if not isinstance(default_size, str) or default_size not in sizes:
        raise ConfigError("default_size must name one of the sizes")
    split = raw.get("split", True)
    if not isinstance(split, bool):
        raise ConfigError("split must be true or false")
    if not ca_cert.startswith("-----BEGIN CERTIFICATE-----"):
        raise ConfigError("the CA file must hold a PEM certificate")
    earlier_cas = raw.get("earlier_box_cas", [])
    if (
        not isinstance(earlier_cas, list)
        or len(earlier_cas) > MAX_EARLIER_BOX_CAS
        or not all(
            isinstance(c, str)
            and len(c.encode()) <= MAX_BOX_CA_BYTES
            and PEM_BUNDLE_RE.fullmatch(c) is not None
            for c in earlier_cas
        )
        or len(set(earlier_cas)) != len(earlier_cas)
        or ca_cert in earlier_cas
    ):
        raise ConfigError(
            f"earlier_box_cas must be a list of at most {MAX_EARLIER_BOX_CAS} distinct PEM certificate bundles,"
            " each exactly as box-ca.crt was, none the current one"
        )
    if not managed_settings.lstrip().startswith("{"):
        raise ConfigError("the managed settings file must hold a JSON object")
    releases = raw.get("releases", {})
    if (
        not isinstance(releases, dict)
        or not all(
            isinstance(name, str) and RELEASE_NAME_RE.fullmatch(name) for name in releases.values()
        )
        or not set(releases) <= {image, *allowed_raw}
    ):
        raise ConfigError(
            "releases must map image or one of allowed_images to its release name (letters, digits and . _ + -,"
            " at most 32)"
        )
    if len(releases) > MAX_RELEASES:
        # Core takes no more with a claim, and refuses the whole report past it: the target's own name is kept, the
        # rest up to the cap in order, and the team told.
        kept = {image: releases[image]} if image in releases else {}
        for name_image in sorted(releases):
            if len(kept) >= MAX_RELEASES:
                break
            kept.setdefault(name_image, releases[name_image])
        logger.error(
            "Box operator ALERT: more release names than Core takes; dropped %d of %d",
            len(releases) - len(kept),
            len(releases),
        )
        releases = kept
    return OperatorConfig(
        server_host=server_host,
        server_cidrs=server_cidrs,
        server_url=server_url,
        image=image,
        storage_class=storage_class,
        proxy_host=proxy_host,
        proxy_port=proxy_port,
        zones=tuple(zones),
        sizes=sizes,
        ceiling=ceiling,
        default_size=default_size,
        ca_cert=ca_cert,
        managed_settings=managed_settings,
        split=split,
        allowed_images=frozenset([image, *allowed_raw]),
        earlier_box_cas=tuple(earlier_cas),
        rollout=rollout_config_from(raw.get("rollout")),
        releases=dict(releases),
    )


@dataclass(frozen=True)
class ProvisionAction:
    action_id: str
    machine_id: str
    user: str
    size: str | None  # None: Core has no size for this machine yet, so the configured default
    # Core's token for this claim, sent back with the result so a stale worker's result is refused. Kept
    # out of repr, so it never reaches a log line.
    claim_token: str = field(repr=False)
    # The exact namespace Core named for this action (fixed the first time it was handed out). A Core from before
    # names none, so it's the person-keyed one, as before.
    namespace: str = ""
    box_keyed_id: str | None = None
    kind: str = "provision"  # `provision`, `pool` (make a pool box) or `bind` (give a waiting pool box to a person)
    # An `update` (move an asleep box at its owner's press) only: `forward` to the configured target, or `back` to
    # `image_digest`, the box's previous image, which must still be allowed. With `forward`, `target_image` (a short
    # digest, from a Core that sends it) is the version the owner pressed for: the configured target when it still is,
    # or that image if it's still allowed (the target moved on after the box began restarting).
    direction: str | None = None
    image_digest: str | None = None
    target_image: str | None = None

    @classmethod
    def parse(cls, raw: Any) -> ProvisionAction:
        """Only the fields this needs, each in its fixed form. Anything else Core sends is ignored."""
        if not isinstance(raw, dict):
            raise ActionError("not an object")
        action_id, machine_id = raw.get("action_id"), raw.get("machine_id")
        user, size = raw.get("user_keyed_id"), raw.get("size")
        claim_token = raw.get("claim_token")
        kind = raw.get("kind", "provision")
        if kind not in ("provision", POOL, BIND, UPDATE):
            raise ActionError("kind")
        if kind == UPDATE:
            return cls._parse_update(raw)
        if kind == POOL and user is None:
            user = ""  # a pool box has no person until it's bound
        if not isinstance(action_id, str) or not ACTION_ID_RE.fullmatch(action_id):
            raise ActionError("action_id")
        if not isinstance(machine_id, str) or not MACHINE_ID_RE.fullmatch(machine_id):
            raise ActionError("machine_id")
        if not isinstance(user, str) or not (
            USER_RE.fullmatch(user) or (kind == POOL and user == "")
        ):
            raise ActionError("user_keyed_id")
        if size is not None and (not isinstance(size, str) or not SIZE_RE.fullmatch(size)):
            raise ActionError("size")
        if not isinstance(claim_token, str) or not CLAIM_TOKEN_RE.fullmatch(claim_token):
            raise ActionError("claim_token")
        box_keyed_id = raw.get("box_keyed_id")
        if box_keyed_id is not None and (
            not isinstance(box_keyed_id, str) or not USER_RE.fullmatch(box_keyed_id)
        ):
            raise ActionError("box_keyed_id")
        namespace = raw.get("namespace")
        if kind in (POOL, BIND):
            # A pool box, and a bind, only ever name the box-keyed namespace of the box Core names. Never a
            # person-keyed one, and never the readers' loose pattern.
            if box_keyed_id is None or namespace != box_namespace(box_keyed_id):
                raise ActionError("namespace")
        else:
            if namespace is None:
                namespace = user_namespace(user)
            # Core decides the name; this only checks it is one of the two this action may have, so a bad name from
            # Core is refused rather than made: the person-keyed one, or the box-keyed one of the box Core names.
            allowed = {user_namespace(user)}
            if box_keyed_id is not None:
                allowed.add(box_namespace(box_keyed_id))
            if not isinstance(namespace, str) or namespace not in allowed:
                raise ActionError("namespace")
        return cls(action_id, machine_id, user, size, claim_token, namespace, box_keyed_id, kind)

    @classmethod
    def _parse_update(cls, raw: dict) -> ProvisionAction:
        """An `update`: a machine, the namespace Core says its box is in (checked against the box map before
        anything is done), and which way. No person, no size."""
        action_id, machine_id = raw.get("action_id"), raw.get("machine_id")
        claim_token, namespace = raw.get("claim_token"), raw.get("namespace")
        direction, digest = raw.get("direction"), raw.get("image_digest")
        target = raw.get("target_image")
        if not isinstance(action_id, str) or not ACTION_ID_RE.fullmatch(action_id):
            raise ActionError("action_id")
        if not isinstance(machine_id, str) or not MACHINE_ID_RE.fullmatch(machine_id):
            raise ActionError("machine_id")
        if not isinstance(claim_token, str) or not CLAIM_TOKEN_RE.fullmatch(claim_token):
            raise ActionError("claim_token")
        if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace):
            raise ActionError("namespace")
        if direction == "forward":
            if digest is not None:
                raise ActionError("image_digest")
            if target is not None and (
                not isinstance(target, str) or not SHORT_DIGEST_RE.fullmatch(target)
            ):
                raise ActionError("target_image")
        elif direction == "back":
            if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
                raise ActionError("image_digest")
        else:
            raise ActionError("direction")
        return cls(
            action_id,
            machine_id,
            "",
            None,
            claim_token,
            namespace,
            None,
            UPDATE,
            direction,
            digest,
            target if direction == "forward" else None,
        )


def _digest_of(image: str) -> str:
    """An image reference's digest (`sha256:…`), or "" for one pinned by none."""
    return image.rsplit("@", 1)[1] if "@" in image else ""


def namespace_for(user: str) -> str:
    """The person-keyed name (`box_names.user_namespace`), for a box that had one before."""
    try:
        return user_namespace(user)
    except ValueError:
        raise ProvisionFailed("name_refused") from None


def zone_for(user: str, zones: Sequence[str]) -> str:
    """The same zone for a user every time, so a retry never puts the box and its disks apart, spread evenly over
    keyed ids."""
    digest = hashlib.sha256(user.encode()).digest()
    return zones[int.from_bytes(digest[:8], "big") % len(zones)]


MACHINE_ANNOTATION = "switch.dev/machine-id"
CONTROLLER_DISK = "2Gi"  # the split template's fixed controller disk
CONTROLLER_MEMORY_LIMIT = "768Mi"
# The controller's memory is held whole (request = limit), so a busy neighbour can't push it out: the box's own memory
# guard counts it in full. Boxes made before held only part of it; `_earlier_templates` still knows that shape.
CONTROLLER_MEMORY_REQUEST = CONTROLLER_MEMORY_LIMIT
EARLIER_CONTROLLER_MEMORY_REQUEST = "256Mi"


def _bytes(quantity: str) -> int:
    """Mi or Gi only (the configuration allows no other unit for memory)."""
    units = {"Mi": 2**20, "Gi": 2**30}
    return int(quantity[:-2]) * units[quantity[-2:]]


def namespace_object(ns: str, machine_id: str) -> dict:
    """The box's namespace: the five labels (its one name label is its shape's own) and the one `machine-id`
    annotation, as P1 requires."""
    label, ident = name_label(ns)
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": ns,
            "labels": {
                "app.kubernetes.io/part-of": "hosted-agents-test",
                "app.kubernetes.io/managed-by": MANAGED_BY,
                label: ident,
                "pod-security.kubernetes.io/enforce": "restricted",
                "pod-security.kubernetes.io/warn": "restricted",
            },
            "annotations": {MACHINE_ANNOTATION: machine_id},
        },
    }


# What this operator tells Core with every claim (Core's `capabilities`), so Core names and hands out only what this
# build can make. `box_keyed_names` is listed only while the cluster admits a box-keyed namespace: a server-side dry
# run (`dryRun=All`, which runs the admission policies and creates nothing) of a fixed probe, at start and hourly.
# So a skipped or rolled-back policy step (P1) keeps new boxes person-keyed rather than breaking them.
BOX_KEYED_NAMES = "box_keyed_names"
# Also required before `box_keyed_names` is listed: this build's egress lists give a box-keyed box its owner's settings
# (`box-owners`). Until they do, a box-keyed box gets no login (fail closed), so listing it would leave every new box,
# fallback included, with no egress. True only in the build whose egress reads `box-owners`.
BOX_KEYED_EGRESS_READY = True
# This build makes no pool boxes and binds none yet; True only in the build with the pool create and bind steps.
POOL_BIND_READY = True
# A pool box needs the starter (template t2). If the cluster's admission refuses a t2 box (P4 not updated yet), the
# operator makes the box as template t1 in the same step, and for an hour neither tries t2 nor lists pool or bind.
T2_REFUSED_RETRY_S = 3600.0
NAMES_RECHECK_S = 3600.0
# Each claim also tells Core what the box map holds: how many boxes (`boxes_live`), the operator's ceiling, and the box
# namespaces themselves (`boxes`), so Core can alert before the ceiling and find boxes it no longer knows, and the
# update pass's summary (`rollout`, `box_image_rollout.rollout_summary`) for its metrics. A Core from before refuses
# the fields (422): the claim goes again without them, and they aren't sent again for this long.
INVENTORY_RETRY_S = 3600.0
INVENTORY_KEYS = ("boxes_live", "ceiling", "boxes", "rollout")
# With the summary goes `rollout_movable`, the boxes the pass would move now (`Rollout.movable`), so Core only puts those
# to sleep, and a critical update's summary uses the `critical` stage. A Core from before refuses either (422): the
# claim goes again at once without the list and with the summary in the words it takes (`summary_for_older_core`),
# the inventory kept, and that's how it's sent for INVENTORY_RETRY_S. So Core and the operator can be deployed in
# either order.
MOVABLE_KEY = "rollout_movable"
# The most movable boxes a claim names: Core (this one and those from before) refuses a longer list, and the operator
# would then drop the list, and Update now with it, for an hour. Past it, the boxes behind on a critical update go
# first; the rest are named on a later pass, as boxes move and the list gets shorter (until then Core doesn't put
# them to sleep for the update).
MAX_MOVABLE_SENT = 20_000
# Core refusing the movable list this long (a Core from before left in place, or a list it won't take) raises an
# ALERT: meanwhile Core stops every box behind, with deadlines counted from publication.
MOVABLE_REFUSED_ALERT_S = 2 * 3600.0
# With it go whether an owner's update is taken now (`rollout_canaries_passed`, a name from when canaries had to prove
# the target first: Core offers Update on it) and the configured release names by digest (`image_names`): a Core from
# before refuses them with the movable list, and they're dropped with it.
CANARIES_KEY = "rollout_canaries_passed"
# Always true: a Core from before offers an owner's update only when both keys are, and there are no canaries now.
CANARIES_CONFIGURED_KEY = "rollout_canaries_configured"
# How many boxes a press moved back are held off the target (`Rollout.press_held`), for Core's gauge.
PRESS_HELD_KEY = "rollout_press_held"
# The automatic rollback's counts for the current target, for Core's dashboards (`switch.hosted.rollout_recovery`).
RECOVERY_KEY = "rollout_recovery"
NAMES_KEY = "image_names"
# This build moves an asleep box at its owner's press (an `update` action); listed only with an update pass.
UPDATE_READY = True
PROBE_NAMESPACE = box_namespace("k1-0000000000000000")
PROBE_MACHINE = "00000000-0000-4000-8000-000000000000"
# Bumped with any change to what a box is made of; with the image digest, Core's `template_revision`. Core retires
# waiting pool boxes made at an older one.
TEMPLATE_VERSION = "t4"  # t2: the starter container, the code read-only to the pod group, safe-to-evict; t3: memory held whole;
# t4: the agents container's launcher in box mode (`--box`), which the box image requires


def template_revision(config: OperatorConfig) -> str:
    """The template version and a digest of what a new box is made from: the image and the default size, so a pool
    box made at an older size is retired too when the size changes."""
    size = config.sizes[config.default_size]
    made_of = "\n".join(
        [
            config.image,
            size.disk,
            size.cpu_request,
            size.cpu_limit,
            size.memory_request,
            size.memory_limit,
        ]
    )
    return f"{TEMPLATE_VERSION}-{hashlib.sha256(made_of.encode()).hexdigest()[:12]}"


AGENT_EGRESS = "agent-egress"
#: How often every live box's `agent-egress` is checked against the operator's current configuration (a woken box
#: runs with the rule it was made with until then; a stale one only ever reaches less, never more).
EGRESS_RECHECK_S = 300.0
# How often the update pass runs: it reads every live box's StatefulSet, so not on every claim round.
ROLLOUT_RECHECK_S = 60.0
# While boxes are behind on a critical update, a pass every few seconds instead: a critical update puts speed first.
CRITICAL_RECHECK_S = 5.0
# Core's word on the health of the boxes whose wake is being checked (`Health`): asked after each pass. A Core from
# before has no such route (404): asked again only after INVENTORY_RETRY_S, and meanwhile the pass goes on readiness
# and the soak alone.
MAX_HEALTH_ASKED = 20_000
# This many update passes in a row that fail (the box map or every box unreadable, say) raise an ALERT: meanwhile Core
# keeps the last good pass's movable boxes, and nothing moves.
ROLLOUT_FAILED_PASSES_ALERT = 5
# Where the update pass's progress is kept, so a restarted operator carries on: a ConfigMap in the home namespace,
# never on a box. It holds image digests, box namespaces and ages, and owners only as Core's keyed ids (one-way
# hashes, so a failed wake counts once per owner): never a name, address or user id.
ROLLOUT_CONFIGMAP = "box-rollout"
ROLLOUT_KEY = "state"
# The rest of the progress, beside `state` in the same ConfigMap: how the wakes on the target went (wakes checked and
# failed, the boxes that failed, the wakes being checked), why it stopped, the
# last `rollout.resume` word acted on, and when each moved box woke and whether it came ready. A key of its own because
# an operator from before refuses `state` with any key it doesn't know; it reads `state` alone and writes it alone, so
# this key goes when one writes, and a later operator then carries on from `state` as from before. Read leniently:
# progress that's off, or for another target, is set aside with a warning, never holding the rollout.
ROLLOUT_PROGRESS_KEY = "progress"
# Each list in it is cut to this many boxes, so it stays well inside a ConfigMap beside `state` (a few hundred KB at
# most); a box cut off is only checked afresh after a restart.
MAX_PROGRESS_BOXES = 1_000
MAX_PROGRESS_PROVEN = 3_000
# Each moved box's image before its move (`Rollout.previous`), at most this many (about 35 bytes each): a box cut off
# is left for a person if it gets stuck, never moved back blind.
MAX_PROGRESS_PREVIOUS = 12_000
# The failed boxes (and those of them not counted, and counted) are never cut short of this: a box left out would
# count again after a restart, and could stop the rollout again after a resume. At about 35 bytes a box that is
# under 200 KB, and a rollout has long stopped before that many boxes fail.
MAX_PROGRESS_FAILED = 5_000
# The cluster refused the progress key (an admission policy that takes `state` alone): `state` is saved without it, and
# it isn't sent again for this long.
PROGRESS_REFUSED_RETRY_S = 3600.0
# Beside it, the boxes a press moved back for the target (`Rollout.press_held`), as `{"image", "namespaces"}`: a key
# of its own, so an older operator (which reads only `state`, and refuses any other shape there) never sees it. An
# administrator clears a box by deleting it from this list (or the key); a new target clears them all.
PRESS_HELD_DATA = "press_held"
# The most boxes the saved progress names when read back: well above what's written, so a corrupt one can't grow
# without bound (and what an operator from before reads at most).
MAX_ROLLOUT_MOVED = 10_000
# The most moves `state` names (about 100 bytes each): only those not yet ready (one ready is on the target and never
# moved again), the latest first. A move left out changes only the counts: every wake on the target is still
# checked from the live boxes.
MAX_SAVED_MOVES = 6_000
# `state`, the progress beside it and the boxes a press moved back, together, stay under this (a ConfigMap holds at
# most 1 MiB, its metadata included): the longer lists are cut further until they do (`saved_texts`).
ROLLOUT_SAVE_MAX_BYTES = 900_000
# How far the lists are cut, in turn, until everything fits: a share of each cap.
SAVE_SCALES = (1.0, 0.5, 0.25, 0.1, 0.0)


# The longest box lists a Core from before the raised caps takes in a claim (`boxes`, `rollout_movable`).
OLDER_CORE_LIST_CAP = 20_000
# The claim lists a 422 can be about.
CLAIM_LISTS = ("boxes", MOVABLE_KEY)
# How much of a refusal's body is read to tell why it was refused.
REFUSAL_BODY_MAX = 64 * 1024


def claim_too_long(error: HTTPError, report: Mapping[str, Any]) -> bool:
    """Whether Core's 422 on a claim is about a list's length rather than a key or word it doesn't know: its body
    names a `too_long` error on `boxes` or `rollout_movable`. With no readable body, a list longer than an older
    Core's cap counts as the reason. Never a reason to drop the movable list: only the box list goes (`_claim_smaller`).
    Only the error's type and field are read, never its input."""
    try:
        raw = error.read(REFUSAL_BODY_MAX) if error.fp is not None else b""
        detail = json.loads(raw).get("detail") if raw else None
    except (OSError, ValueError, AttributeError):
        detail = None
    if isinstance(detail, list):
        return any(
            isinstance(item, dict)
            and item.get("type") == "too_long"
            and isinstance(item.get("loc"), list)
            and any(field in CLAIM_LISTS for field in item["loc"])
            for item in detail
        )
    return any(len(report.get(field) or ()) > OLDER_CORE_LIST_CAP for field in CLAIM_LISTS)


class ClaimTooLarge(ValueError):
    """A claim too large for Core or a proxy in front of it even without its box list: nothing was claimed (a
    ValueError, so the run loop logs it and tries again after its pause)."""


def rollout_to_json(
    state: Rollout, now: float, wall: float, max_moves: int = MAX_SAVED_MOVES
) -> str:
    """The update pass's progress as saved: each moved box's age rather than its time (the operator's clock is
    monotonic and starts again with it), and the wall-clock time it was saved. Only the moves not yet ready, at
    most `max_moves` of them, the latest kept."""
    kept = sorted(
        (m for m in state.moved.values() if not m.ready), key=lambda m: (-m.at, m.namespace)
    )
    return json.dumps(
        {
            "image": state.image,
            "stopped": state.stopped,
            "saved_at": wall,
            "moved": [
                {
                    "namespace": m.namespace,
                    "stage": m.stage,
                    "age_s": max(0.0, now - m.at),
                    "ready": m.ready,
                }
                for m in sorted(kept[: max(0, max_moves)], key=lambda m: m.namespace)
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def saved_texts(
    state: Rollout, now: float, wall: float, extra: int = 0, progress: bool = True
) -> tuple[str, str | None]:
    """`state` and the progress beside it (None when `progress` is off), cut until they fit with `extra` bytes more
    (the boxes a press moved back) in `ROLLOUT_SAVE_MAX_BYTES`. The failed boxes are cut last."""
    text, rest = "", None
    for scale in SAVE_SCALES:
        text = rollout_to_json(state, now, wall, int(MAX_SAVED_MOVES * scale))
        rest = progress_to_json(state, now, wall, scale) if progress else None
        if len(text) + len(rest or "") + extra <= ROLLOUT_SAVE_MAX_BYTES:
            break
    return text, rest


def rollout_from_json(text: str, now: float, wall: float) -> Rollout:
    """Saved progress read back, refused whole (ValueError) if anything in it is off. A moved box's age counts the
    time the operator was away too, so a box that didn't come ready meanwhile isn't given the time over again."""
    raw = json.loads(text)
    if not isinstance(raw, dict) or set(raw) != {"image", "stopped", "saved_at", "moved"}:
        raise ValueError("not the update pass's saved progress")
    image, stopped, saved_at, moved = raw["image"], raw["stopped"], raw["saved_at"], raw["moved"]
    if not isinstance(image, str) or (image and not DIGEST_IMAGE_RE.fullmatch(image)):
        raise ValueError("the saved image isn't pinned by digest")
    if stopped is not None and not (
        isinstance(stopped, str) and KNOWN_BOX_NAMESPACE_RE.fullmatch(stopped)
    ):
        raise ValueError("the saved stop names no box")
    if not isinstance(saved_at, (int, float)) or isinstance(saved_at, bool):
        raise ValueError("the saved time isn't a number")
    if not isinstance(moved, list) or len(moved) > MAX_ROLLOUT_MOVED:
        raise ValueError("the saved boxes aren't a list")
    away = max(0.0, wall - float(saved_at))
    state = Rollout(image=image, stopped=stopped)
    for entry in moved:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"namespace", "stage", "age_s", "ready"}
            or not isinstance(entry["namespace"], str)
            or not KNOWN_BOX_NAMESPACE_RE.fullmatch(entry["namespace"])
            or (entry["stage"] not in STAGES and entry["stage"] not in OLD_STAGES)
            or not isinstance(entry["age_s"], (int, float))
            or isinstance(entry["age_s"], bool)
            or entry["age_s"] < 0
            or not isinstance(entry["ready"], bool)
        ):
            raise ValueError("a saved box is off")
        ns = entry["namespace"]
        stage = OLD_STAGES.get(entry["stage"], entry["stage"])
        state.moved[ns] = Moved(ns, stage, now - float(entry["age_s"]) - away, entry["ready"])
    return state


def progress_to_json(state: Rollout, now: float, wall: float, scale: float = 1.0) -> str:
    """The rest of the update pass's progress as saved (`ROLLOUT_PROGRESS_KEY`), with ages rather than times. Its
    lists cut to `scale` of their caps (`saved_texts`); the failed boxes only once nothing else is left."""

    def age(at: float | None) -> float | None:
        return None if at is None else max(0.0, now - at)

    boxes, proven, failed = (
        int(MAX_PROGRESS_BOXES * scale),
        int(MAX_PROGRESS_PROVEN * scale),
        int(MAX_PROGRESS_FAILED * scale),
    )
    kept_failed = MAX_PROGRESS_FAILED if scale > 0 else MAX_PROGRESS_FAILED // 10
    checks = sorted(state.checks.items())[:boxes]
    moved = sorted(
        (
            m
            for m in state.moved.values()
            if (m.woke_at is not None and not m.ready) or m.came_ready
        ),
        key=lambda m: (not m.came_ready, m.namespace),
    )[:boxes]
    return json.dumps(
        {
            "image": state.image,
            "saved_at": wall,
            "checked": state.checked,
            "failures": state.failures,
            "failed": sorted(state.failed)[:kept_failed],
            "uncounted": sorted(state.uncounted)[:failed],
            "counted_owners": sorted(state.counted_owners)[:failed],
            "counted": sorted(state.counted)[:failed],
            "proven": sorted(state.proven)[:proven],
            "seen_well": sorted(state.seen_well)[:proven],
            "pressed": sorted(state.pressed)[:failed],
            **_rollback_progress(state, age, scale, proven, kept_failed),
            "movable_refused_age_s": age(state.movable_refused_since),
            "movable_refused_alerted": state.movable_refused_alerted,
            "stop_reason": state.stop_reason,
            "resumed": state.resumed,
            "generation": state.generation,
            "held": state.held,
            "urgency": state.urgency,
            "history": [[image, urgency] for image, urgency in state.history],
            "checks": {
                ns: {
                    "awake_age_s": age(c.awake_since),
                    "last_awake_age_s": age(c.last_awake),
                    "ready_age_s": age(c.ready_since),
                    "was_ready": c.was_ready,
                    "ran_before": c.ran_before,
                    "owner": c.owner,
                    "core_unhealthy": c.core_unhealthy,
                }
                for ns, c in checks
            },
            "moved": {
                m.namespace: {"woke_age_s": age(m.woke_at), "came_ready": m.came_ready}
                for m in moved
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _rollback_progress(
    state: Rollout,
    age: Callable[[float | None], float | None],
    scale: float,
    proven: int,
    kept: int,
) -> dict[str, Any]:
    """The automatic rollback's progress, all for this target (`Rollout.previous` and the rest). `previous` grouped
    by image, the latest moves first when cut: a box without it is left for a person, never moved back blind. The
    boxes moved back (or failed to come back), stuck, or waiting for room are never cut: lost, a moved-back box
    could be moved to the bad target again. When the progress doesn't fit plain (`scale` below 1), the whole block
    goes packed (`rollback_packed`: zlib and base64, about 13 bytes a box)."""
    block = {
        "previous": _grouped(state, int(MAX_PROGRESS_PREVIOUS * scale)),
        "ready_on_target": sorted(state.ready_on_target)[:proven],
        "stuck": sorted(state.stuck),
        "rolled_back": sorted(state.rolled_back),
        "rollback_watch": {ns: age(at) for ns, at in sorted(state.rollback_watch.items())},
        "rollback_failed": sorted(state.rollback_failed),
        "left_for_a_person": sorted(state.left_for_a_person)[:kept],
        "capacity": sorted(state.capacity),
        # What's been said once for this target (`Rollout.said`), so a restart doesn't page again.
        "said": sorted(state.said),
    }
    if scale >= 1:
        return block
    raw = json.dumps(block, sort_keys=True, separators=(",", ":")).encode()
    return {"rollback_packed": base64.b64encode(zlib.compress(raw, 9)).decode("ascii")}


def _unpacked_rollback(raw: dict) -> dict:
    """The rollback block as saved, unpacked if it was packed (ValueError if that's off or unpacks too large)."""
    packed = raw.get("rollback_packed")
    if packed is None:
        return raw
    if not isinstance(packed, str) or len(packed) > ROLLOUT_SAVE_MAX_BYTES:
        raise ValueError("the packed rollback progress is off")
    try:
        data = base64.b64decode(packed, validate=True)
        unpacker = zlib.decompressobj()
        text = unpacker.decompress(data, ROLLBACK_UNPACKED_MAX_BYTES)
    except (binascii.Error, zlib.error):
        raise ValueError("the packed rollback progress is off") from None
    if unpacker.unconsumed_tail or not unpacker.eof:
        raise ValueError("the packed rollback progress is too large")
    block = json.loads(text)
    if not isinstance(block, dict):
        raise ValueError("the packed rollback progress is off")
    return block


# The most the packed rollback progress may unpack to (a box is at most about 120 bytes in it, in all its lists).
ROLLBACK_UNPACKED_MAX_BYTES = 16 * 1024 * 1024


def _grouped(state: Rollout, limit: int) -> dict[str, list[str]]:
    """Each box's image before its move, as saved: the boxes by image (a handful of images, many boxes), at most
    `limit` of them, those stuck first, then the latest moves."""

    def rank(ns: str) -> tuple[bool, float, str]:
        moved = state.moved.get(ns)
        return (ns not in state.stuck, -(moved.at if moved is not None else 0.0), ns)

    grouped: dict[str, list[str]] = {}
    for ns in sorted(state.previous, key=rank)[: max(0, limit)]:
        grouped.setdefault(state.previous[ns], []).append(ns)
    return {image: sorted(names) for image, names in sorted(grouped.items())}


def _count(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 10_000_000:
        raise ValueError("a count is off")
    return value


def _age(value: Any) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise ValueError("an age is off")
    return float(value)


def _box(value: Any) -> str:
    if not isinstance(value, str) or not KNOWN_BOX_NAMESPACE_RE.fullmatch(value):
        raise ValueError("a box is off")
    return value


# The once-per-target sayings kept with the progress (`Rollout.said`).
SAID_WORDS = frozenset({"capacity", "rolled_back", "rollback_failed"})


def _read_rollback(raw: dict, at: Callable[[Any], float | None]) -> Callable[[Rollout], None]:
    """The automatic rollback's progress, read (ValueError if any of it is off), and what puts it on a state."""
    previous_raw = raw.get("previous", {})
    if not isinstance(previous_raw, dict) or len(previous_raw) > 100:
        raise ValueError("the previous images are off")
    previous: dict[str, str] = {}
    for image, names in previous_raw.items():
        if (
            not isinstance(image, str)
            or not DIGEST_IMAGE_RE.fullmatch(image)
            or not isinstance(names, list)
            or len(names) > MAX_PROGRESS_PREVIOUS
        ):
            raise ValueError("a previous image is off")
        for ns in names:
            previous[_box(ns)] = image
    lists: dict[str, set[str]] = {}
    for name in (
        "ready_on_target",
        "stuck",
        "rolled_back",
        "rollback_failed",
        "left_for_a_person",
        "capacity",
    ):
        value = raw.get(name, [])
        if not isinstance(value, list) or len(value) > MAX_ROLLOUT_MOVED * 10:
            raise ValueError(f"{name} is off")
        lists[name] = {_box(ns) for ns in value}
    watch_raw = raw.get("rollback_watch", {})
    if not isinstance(watch_raw, dict) or len(watch_raw) > MAX_ROLLOUT_MOVED * 10:
        raise ValueError("the rollback watch is off")
    watch = {_box(ns): at(age) for ns, age in watch_raw.items()}
    said_raw = raw.get("said", [])
    if not isinstance(said_raw, list) or not all(w in SAID_WORDS for w in said_raw):
        raise ValueError("what was said is off")
    said = set(said_raw)

    def put(state: Rollout) -> None:
        state.previous = previous
        state.ready_on_target = lists["ready_on_target"]
        state.stuck = lists["stuck"]
        state.rolled_back = lists["rolled_back"]
        state.rollback_failed = lists["rollback_failed"]
        state.left_for_a_person = lists["left_for_a_person"]
        state.capacity = lists["capacity"]
        state.rollback_watch = watch
        state.said = said

    return put


def progress_from_json(text: str, state: Rollout, now: float, wall: float) -> None:
    """The rest of the progress read back onto `state` (as `rollout_from_json` read it), all or nothing:
    ValueError, and `state` unchanged, if anything in it is off or it's for another target. Keys it doesn't know are
    ignored, so a later operator may add some."""
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("not the update pass's progress")
    if raw.get("image") != state.image:
        raise ValueError("progress for another target")
    saved_at = raw.get("saved_at")
    if not isinstance(saved_at, (int, float)) or isinstance(saved_at, bool):
        raise ValueError("the saved time isn't a number")
    away = max(0.0, wall - float(saved_at))

    def at(value: Any) -> float | None:
        aged = _age(value)
        return None if aged is None else now - aged - away

    put_rollback = _read_rollback(_unpacked_rollback(raw), at)
    stop_reason = raw.get("stop_reason")
    if stop_reason not in (None, "canary", "failures"):
        raise ValueError("the stop reason is off")
    resumed = raw.get("resumed")
    if resumed is not None and not (isinstance(resumed, str) and RESUME_RE.fullmatch(resumed)):
        raise ValueError("the resume word is off")
    generation = _count(raw.get("generation", 0))
    urgency = raw.get("urgency", "low")
    if urgency not in URGENCIES:
        raise ValueError("the urgency is off")
    history_raw = raw.get("history", [])
    if not isinstance(history_raw, list) or len(history_raw) > MAX_HISTORY:
        raise ValueError("the history is off")
    history: list[tuple[str, str]] = []
    for entry in history_raw:
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or not DIGEST_IMAGE_RE.fullmatch(entry[0])
            or entry[1] not in URGENCIES
        ):
            raise ValueError("a history entry is off")
        history.append((entry[0], entry[1]))
    held = raw.get("held", False)
    if not isinstance(held, bool):
        raise ValueError("held isn't true or false")
    failed = raw.get("failed", [])
    uncounted = raw.get("uncounted", [])
    counted_owners = raw.get("counted_owners", [])
    counted = raw.get("counted", [])
    proven = raw.get("proven", [])
    seen_well = raw.get("seen_well", [])
    pressed = raw.get("pressed", [])
    refused_alerted = raw.get("movable_refused_alerted", False)
    if not isinstance(refused_alerted, bool):
        raise ValueError("movable_refused_alerted isn't true or false")
    checks_raw = raw.get("checks", {})
    moved_raw = raw.get("moved", {})
    if (
        not isinstance(failed, list)
        or not isinstance(uncounted, list)
        or len(uncounted) > MAX_PROGRESS_FAILED
        or not isinstance(counted, list)
        or len(counted) > MAX_PROGRESS_FAILED
        or not isinstance(counted_owners, list)
        or len(counted_owners) > MAX_PROGRESS_FAILED
        or not all(isinstance(o, str) and len(o) <= 64 for o in counted_owners)
        or not isinstance(proven, list)
        or not isinstance(checks_raw, dict)
        or not isinstance(moved_raw, dict)
        or max(len(checks_raw), len(moved_raw)) > MAX_PROGRESS_BOXES
        or len(failed) > MAX_PROGRESS_FAILED
        or len(proven) > MAX_PROGRESS_PROVEN
        or not isinstance(pressed, list)
        or len(pressed) > MAX_PROGRESS_FAILED
        or not isinstance(seen_well, list)
        or len(seen_well) > MAX_PROGRESS_PROVEN
    ):
        raise ValueError("a saved list is off")
    checks: dict[str, Check] = {}
    for ns, entry in checks_raw.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("was_ready"), bool)
            or entry.get("ran_before") not in (None, True, False)
            or not (
                entry.get("owner") is None
                or (isinstance(entry["owner"], str) and len(entry["owner"]) <= 64)
            )
        ):
            raise ValueError("a saved check is off")
        awake, last = at(entry.get("awake_age_s")), at(entry.get("last_awake_age_s"))
        if awake is None or last is None:
            raise ValueError("a saved check has no wake")
        checks[_box(ns)] = Check(
            awake_since=awake,
            last_awake=last,
            was_ready=entry["was_ready"],
            ready_since=at(entry.get("ready_age_s")),
            ran_before=entry.get("ran_before"),
            owner=entry.get("owner"),
            core_unhealthy=entry.get("core_unhealthy") is True,
        )
    woke: dict[str, tuple[float | None, bool]] = {}
    for ns, entry in moved_raw.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("came_ready"), bool):
            raise ValueError("a saved move is off")
        woke[_box(ns)] = (at(entry.get("woke_age_s")), entry["came_ready"])
    state.checked = _count(raw.get("checked", 0))
    state.failures = _count(raw.get("failures", 0))
    state.failed = {_box(ns) for ns in failed}
    state.uncounted = {_box(ns) for ns in uncounted} & state.failed
    state.counted_owners = set(counted_owners)
    state.counted = {_box(ns) for ns in counted}
    state.proven = {_box(ns) for ns in proven}
    state.seen_well = {_box(ns) for ns in seen_well}
    state.pressed = {_box(ns) for ns in pressed}
    put_rollback(state)
    state.movable_refused_since = at(raw.get("movable_refused_age_s"))
    state.movable_refused_alerted = refused_alerted
    # The wakes this progress names are known: any other box awake now woke since, and is checked.
    state.baseline_done = True
    state.stop_reason = stop_reason if state.stopped is not None else None
    state.resumed = resumed
    state.generation = generation
    state.held = held
    state.urgency = urgency
    state.history = history
    state.checks = checks
    for ns, (woke_at, came_ready) in woke.items():
        moved = state.moved.get(ns)
        if moved is not None:
            moved.woke_at = woke_at
            moved.came_ready = moved.came_ready or came_ready


#: The box namespace's label that marks a migration's copy window (`enforce: baseline`): its `agent-egress` is the
#: migration runner's to set aside and put back then, never the operator's.
ENFORCE_LABEL = "pod-security.kubernetes.io/enforce"


def egress_policy(ns: str, config: OperatorConfig) -> dict:
    """A box's one rule out (`agent-egress`), from the operator's configuration alone: DNS, the Switch server's
    ranges on 443, and the egress proxy."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": AGENT_EGRESS, "namespace": ns},
        "spec": {
            "podSelector": {},
            "policyTypes": ["Egress"],
            # Only squid. No DNS: squid resolves every name a box asks for, Core's host included (it isn't in the box's
            # NO_PROXY), so no lookup leaves the box and every way out is the proxy's (a lookup is a way out that
            # nothing else watches).
            "egress": [
                {
                    "to": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": "egress-proxy"}
                            },
                            "podSelector": {"matchLabels": {"app": "squid"}},
                        }
                    ],
                    "ports": [{"protocol": "TCP", "port": config.proxy_port}],
                },
            ],
        },
    }


def box_objects(action: ProvisionAction, config: OperatorConfig) -> list[tuple[str, dict]]:
    """Every object of the user's box, each with the step it belongs to, in the order they must exist: the namespace,
    then its network policies (before anything that could run), then the rest, the StatefulSet last and at 0
    replicas. Built from the operator's own configuration and Core's three
    checked fields only."""
    size = config.sizes.get(action.size or config.default_size)
    if size is None:
        raise ProvisionFailed("object_refused")
    ns = action.namespace or namespace_for(action.user)
    if not NAMESPACE_RE.fullmatch(ns):
        raise ProvisionFailed("name_refused")
    # The box's identity (the template's __USER__): its name minus `agents-`, so `user-k1-…` for a person-keyed box,
    # exactly as before, and `box-k1-…` for a box-keyed one. Its one name label is the shape's own (P1).
    label, user_name = name_label(ns)
    # The zone from the name's own keyed id: unchanged for a person-keyed box, so an existing box still matches.
    zone = zone_for(user_name.split("-", 1)[1], config.zones)

    def meta(name: str) -> dict:
        return {"name": name, "namespace": ns}

    # As split template v2 has it. The machine-id annotation is what makes an existing namespace this box's own: one
    # made for any other machine never matches.
    namespace = namespace_object(ns, action.machine_id)
    default_deny = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": meta("default-deny"),
        "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
    }
    egress = egress_policy(ns, config)
    quota = {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": meta("no-shared-services-priority"),
        "spec": {
            "hard": {"pods": "0"},
            "scopeSelector": {
                "matchExpressions": [
                    {
                        "operator": "In",
                        "scopeName": "PriorityClass",
                        "values": ["switch-shared-services"],
                    }
                ]
            },
        },
    }
    account = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": meta("box"),
        "automountServiceAccountToken": False,
    }
    ca = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": meta(CA_CONFIGMAP),
        "data": {"ca.crt": config.ca_cert},
    }
    settings = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": meta(SETTINGS_CONFIGMAP),
        "data": {"managed-settings.json": config.managed_settings},
    }
    # Both empty: the scaler writes the enrolment code just before the first start, and allow-lists writes
    # the proxy logins once the box is in the box map. This never holds either.
    enrol = {"apiVersion": "v1", "kind": "Secret", "metadata": meta(ENROL_SECRET), "type": "Opaque"}
    login = {"apiVersion": "v1", "kind": "Secret", "metadata": meta(LOGIN_SECRET), "type": "Opaque"}

    def disk(name: str, storage: str) -> dict:
        return {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": meta(name),
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": config.storage_class,
                "resources": {"requests": {"storage": storage}},
            },
        }

    box = {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {
            **meta("box"),
            "labels": {"app": "switch-box", label: user_name},
        },
        "spec": {
            "replicas": 0,  # the scaler starts it, once Core wants it running
            "serviceName": "box",
            "selector": {"matchLabels": {"app": "switch-box"}},
            "template": {
                "metadata": {
                    "labels": {"app": "switch-box", label: user_name},
                    # The cluster autoscaler never removes a node a box runs on: the box's disks and work are
                    # there. Our own drain and moves evict through the API and don't read this.
                    "annotations": {SAFE_TO_EVICT: "false"},
                },
                "spec": _box_pod_spec(config, size, user_name, zone, label),
            },
        },
    }
    # The eviction watch: one binding for the controller's account to read
    # this box's pod and events. Its name, roleRef and subject are fixed here and pinned by policy P8.
    watch = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": meta(BOX_WATCH),
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": BOX_WATCH,
        },
        "subjects": [
            {"kind": "ServiceAccount", "name": CONTROLLER_ACCOUNT, "namespace": CONTROLLER_HOME}
        ],
    }
    # Restart's rights (template v2.3): the restart pod runs as the controller's account today, so it is the one
    # subject. Its name, roleRef and subject are fixed here and pinned by policy P8, as the watch binding's are.
    restart = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": meta(BOX_RESTART),
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": BOX_RESTART,
        },
        "subjects": [
            {"kind": "ServiceAccount", "name": CONTROLLER_ACCOUNT, "namespace": CONTROLLER_HOME}
        ],
    }
    problems = check_box_pod_spec(box["spec"]["template"]["spec"], config.split)
    if problems:
        raise ProvisionFailed("object_refused")
    return [
        ("namespace_ready", namespace),
        ("policies_ready", default_deny),
        ("policies_ready", egress),
        ("objects_ready", quota),
        ("objects_ready", account),
        ("objects_ready", ca),
        ("objects_ready", settings),
        ("objects_ready", enrol),
        ("objects_ready", login),
        ("objects_ready", disk("data-controller", CONTROLLER_DISK)),
        ("objects_ready", disk("data-agents", size.disk)),
        ("objects_ready", watch),
        ("objects_ready", restart),
        ("objects_ready", box),
    ]


def _proxy_env(name: str, key: str) -> dict:
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": LOGIN_SECRET, "key": key}}}


def _proxy_envs(key: str) -> list[dict]:
    """The four proxy variables, each by reference to this box's own login (allow-lists v3.5): never a plain value."""
    return [
        _proxy_env(name, key) for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    ]


_HARDENED = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}

SAFE_TO_EVICT = "cluster-autoscaler.kubernetes.io/safe-to-evict"
LOGIN_CHECK_KEY = "https_proxy"  # the one login key the starter checks for, presence only
SECRET_MODE = 0o440  # Secret files are root-owned: readable by the pod's group, only in containers that mount them
# The starter container: the main containers start only once the box can register (its code, or the scaler's
# `registered` mark once it has) and its proxy login is there, so a box can wait (a pool box until it's claimed)
# without starting, and the main containers start once. A registered box has no code (the scaler removes it), so
# without the mark it would wait at every later start. It tests files and prints a fixed line: never their content.
# Run from the box's own image (no new image).
STARTER_SCRIPT = (
    "until { [ -s /etc/switch/enrol/code ] || [ -s /etc/switch/enrol/"
    + REGISTERED_KEY
    + " ]; } && "
    "[ -s /etc/switch/login/" + LOGIN_CHECK_KEY + " ]; "
    "do sleep 0.5; done; echo 'switch-box: registration and login present'"
)


def _starter(config: OperatorConfig) -> dict:
    return {
        "name": "starter",
        "image": config.image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["sh", "-c", STARTER_SCRIPT],
        "securityContext": {"runAsUser": 2001, "runAsGroup": 2000, **_HARDENED},
        "resources": {
            "requests": {"cpu": "10m", "memory": "16Mi"},
            "limits": {"cpu": "100m", "memory": "32Mi"},
        },
        "volumeMounts": [
            {"name": "enrol", "mountPath": "/etc/switch/enrol", "readOnly": True},
            {"name": "login-check", "mountPath": "/etc/switch/login", "readOnly": True},
        ],
    }


def _box_pod_spec(
    config: OperatorConfig, size: BoxSize, user_name: str, zone: str, label: str = USER_LABEL
) -> dict:
    """The split box (two containers on loopback, two disks), as split template v2 has it. Fixed apart from the image
    digest, the agents' size and the server address, all from the operator's own configuration."""
    # Core's host is not here: a box reaches Core through squid like everything else, since it has no DNS to look
    # Core up itself.
    no_proxy = ".svc,.cluster.local,localhost,127.0.0.1"
    proxy_url = f"http://{config.proxy_host}:{config.proxy_port}"
    common = [
        {"name": "NO_PROXY", "value": no_proxy},
        {"name": "no_proxy", "value": no_proxy},
        {"name": "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "value": "1"},
    ]
    memory_limit = _bytes(CONTROLLER_MEMORY_LIMIT) + _bytes(size.memory_limit)
    controller = {
        "name": "controller",
        "image": config.image,
        "imagePullPolicy": "IfNotPresent",
        "args": [
            "--launcher-address",
            "127.0.0.1:7420",
            "--agents-data-dir",
            "/data/agents",
            "--agents-workspaces",
            "/data/agents/workspaces",
        ],  # fmt: skip
        "securityContext": {"runAsUser": 2001, "runAsGroup": 2000, **_HARDENED},
        "env": [
            {"name": "SWITCH_SERVER", "value": config.server_url},
            {"name": "SWITCH_MACHINE_NAME", "value": MACHINE_NAME},
            {
                "name": "SWITCH_MACHINE_DESCRIPTION",
                "value": f"hosted-agents-test pod ({user_name})",
            },
            {"name": "SWITCH_CONTROLLER_DATA_DIR", "value": "/data/controller"},
            {"name": "HOME", "value": "/data/controller/home"},
            {"name": "NODE_EXTRA_CA_CERTS", "value": "/etc/switch/ca/ca.crt"},
            {"name": "SWITCH_SESSION_PARK_AFTER_MS", "value": "900000"},
            {"name": "SWITCH_CONTROLLER_REST_AFTER_MS", "value": "600000"},
            {"name": "SWITCH_SESSION_START_CONCURRENCY", "value": "3"},
            {"name": "SWITCH_SESSION_START_RESERVE_BYTES", "value": "536870912"},
            {"name": "SWITCH_CONTROLLER_PROVIDER_GATEWAY", "value": "1"},
            {"name": "SWITCH_CONTROLLER_RESERVE_BYTES", "value": "268435456"},
            # The controller's gateway takes its own login; its other traffic uses the plain proxy URL.
            _proxy_env("SWITCH_CONTROLLER_GATEWAY_PROXY", "ctl_https_proxy"),
            # Node's own fetch and WebSocket ignore HTTPS_PROXY unless told: with it, the controller's connection to
            # Core goes through squid too (the box has no DNS and no other way out), and NO_PROXY's loopback and
            # cluster names stay direct.
            {"name": "NODE_USE_ENV_PROXY", "value": "1"},
            *(
                {"name": name, "value": proxy_url}
                for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
            ),
            *common,
            {"name": "SWITCH_BOX_MEMORY_LIMIT_BYTES", "value": str(memory_limit)},
        ],
        "resources": {
            "requests": {"cpu": "100m", "memory": CONTROLLER_MEMORY_REQUEST},
            "limits": {"cpu": "1", "memory": CONTROLLER_MEMORY_LIMIT},
        },
        "volumeMounts": [
            {"name": "data-controller", "mountPath": "/data/controller"},
            {"name": "tmp-controller", "mountPath": "/tmp"},
            {"name": "ca", "mountPath": "/etc/switch/ca", "readOnly": True},
            {"name": "enrol", "mountPath": "/etc/switch/enrol", "readOnly": True},
        ],
    }
    agents = {
        "name": "agents",
        "image": config.image,
        "imagePullPolicy": "IfNotPresent",
        "command": [
            "/usr/bin/tini",
            "-g",
            "--",
            "switch-agent-controller",
            "launcher",
            "--box",
            "--data-dir",
            "/data/agents",
            "--workspaces",
            "/data/agents/workspaces",
            "--controller-address",
            "127.0.0.1:7420",
        ],  # fmt: skip
        "securityContext": {"runAsUser": 2000, "runAsGroup": 2000, **_HARDENED},
        "env": [
            {"name": "HOME", "value": "/data/agents/home"},
            {"name": "NODE_EXTRA_CA_CERTS", "value": "/etc/switch/ca/ca.crt"},
            *_proxy_envs("https_proxy"),
            *common,
        ],
        "resources": {
            "requests": {"cpu": size.cpu_request, "memory": size.memory_request},
            "limits": {"cpu": size.cpu_limit, "memory": size.memory_limit},
        },
        "volumeMounts": [
            {"name": "data-agents", "mountPath": "/data/agents"},
            {"name": "tmp-agents", "mountPath": "/tmp"},
            {"name": "ca", "mountPath": "/etc/switch/ca", "readOnly": True},
            {"name": "claude-managed", "mountPath": "/etc/claude-code", "readOnly": True},
        ],
    }
    return {
        "runtimeClassName": "gvisor",
        "serviceAccountName": "box",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "hostname": user_name,
        "terminationGracePeriodSeconds": 60,
        "affinity": {
            "podAntiAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "weight": 100,
                        "podAffinityTerm": {
                            "topologyKey": "kubernetes.io/hostname",
                            "labelSelector": {"matchLabels": {"app": "switch-box"}},
                            "namespaceSelector": {
                                "matchExpressions": [
                                    # Spread among boxes of the same name shape. Soft, and for a
                                    # person-keyed box exactly as before, so an existing box still matches.
                                    {"key": label, "operator": "Exists"}
                                ]
                            },
                        },
                    }
                ]
            },
        },
        # The zone keeps the box beside its disks: they bind where the pod first lands (template v2.1).
        "nodeSelector": {"switch.dev/pool": "agents", "topology.kubernetes.io/zone": zone},
        "securityContext": {
            "runAsNonRoot": True,
            "fsGroup": 2000,
            "fsGroupChangePolicy": "OnRootMismatch",
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [controller, agents],
        "initContainers": [_starter(config)],
        "volumes": [
            {"name": "data-controller", "persistentVolumeClaim": {"claimName": "data-controller"}},
            {"name": "data-agents", "persistentVolumeClaim": {"claimName": "data-agents"}},
            {"name": "tmp-controller", "emptyDir": {"sizeLimit": "512Mi"}},
            {"name": "tmp-agents", "emptyDir": {"sizeLimit": "2Gi"}},
            {"name": "ca", "configMap": {"name": CA_CONFIGMAP}},
            {
                "name": "enrol",
                "secret": {
                    "secretName": ENROL_SECRET,
                    "optional": True,
                    "defaultMode": SECRET_MODE,
                },
            },
            {"name": "claude-managed", "configMap": {"name": SETTINGS_CONFIGMAP}},
            # One key of the login Secret, for the starter only: the main containers read it from their environment.
            {
                "name": "login-check",
                "secret": {
                    "secretName": LOGIN_SECRET,
                    "optional": True,
                    "defaultMode": SECRET_MODE,
                    "items": [{"key": LOGIN_CHECK_KEY, "path": LOGIN_CHECK_KEY}],
                },
            },
        ],
    }


# Fields the cluster or the existing parts change after creation, so they never count as a mismatch: the scaler
# scales the box, and the scaler and allow-lists fill the two Secrets.
_IGNORED = {
    "StatefulSet": (("spec", "replicas"),),
    "Secret": (("data",), ("stringData",)),
}


def _without(obj: dict, paths: Sequence[tuple[str, ...]]) -> dict:
    out = dict(obj)
    for path in paths:
        node: Any = out
        for key in path[:-1]:
            if not isinstance(node, dict) or key not in node:
                break
            node[key] = dict(node[key])
            node = node[key]
        else:
            if isinstance(node, dict):
                node.pop(path[-1], None)
    return out


def contains(existing: Any, wanted: Any) -> bool:
    """Whether everything in `wanted` is in `existing`, which may also hold the cluster's own defaults."""
    if isinstance(wanted, dict):
        return isinstance(existing, dict) and all(
            k in existing and contains(existing[k], v) for k, v in wanted.items()
        )
    if isinstance(wanted, list):
        return (
            isinstance(existing, list)
            and len(existing) == len(wanted)
            and all(contains(e, w) for e, w in zip(existing, wanted, strict=True))
        )
    return existing == wanted


def matches(existing: dict, wanted: dict) -> bool:
    paths = _IGNORED.get(wanted["kind"], ())
    trimmed = _without(wanted, paths)
    return contains(existing, {k: v for k, v in trimmed.items() if k not in ("apiVersion", "kind")})


# A box made earlier may since have been rolled to a newer image or resized by platform, and this has no right to
# update anything. So on an existing box those parts are bounded rather than exact:
# each image pinned by digest and on `allowed_images`; the agents container's resources, the
# memory-limit setting and the agents disk all equal one configured size. Everything else must match exactly.
AGENTS_DISK = "data-agents"
MEMORY_LIMIT_ENV = "SWITCH_BOX_MEMORY_LIMIT_BYTES"


# What the API server fills in on a StatefulSet's spec when it stores one, by path ("*" is any list item). On an
# existing box the whole spec is compared strictly: every key this asks for must hold exactly its value, and any
# other key (an init container, `privileged`, an added capability, a node affinity, an extra node selector, an
# annotation on the pod template, ...) is a difference unless it is listed here and holds what the API server puts
# there. `contains` alone would let all of those through.
def _is_whole_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_update_strategy(value: Any) -> bool:
    if value == {"type": "OnDelete"}:
        return True
    return (
        isinstance(value, dict)
        and value.get("type") == "RollingUpdate"
        and set(value) <= {"type", "rollingUpdate"}
        and value.get("rollingUpdate", {"partition": 0})
        in (
            {"partition": 0},
            {"partition": 0, "maxUnavailable": 1},
        )  # the latter: MaxUnavailableStatefulSet
    )


RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"
_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})"
)


def _is_restart_mark(value: Any) -> bool:
    """`kubectl rollout restart` stamps the pod template with this one annotation, a timestamp. It changes nothing
    about the pod, so a box restarted that way stays retryable (platform). Nothing else may sit beside it."""
    return (
        isinstance(value, dict)
        and set(value) == {RESTARTED_AT}
        and isinstance(value[RESTARTED_AT], str)
        and _TIMESTAMP_RE.fullmatch(value[RESTARTED_AT]) is not None
    )


@dataclass(frozen=True)
class SameAs:
    """A default the API server copies from a sibling key: it must equal what this asked for there."""

    sibling: str


_SPEC_DEFAULTS: dict[tuple[str, ...], Any] = {
    ("podManagementPolicy",): "OrderedReady",
    ("revisionHistoryLimit",): _is_whole_number,
    ("minReadySeconds",): 0,
    ("updateStrategy",): _is_update_strategy,
    ("persistentVolumeClaimRetentionPolicy",): {"whenDeleted": "Retain", "whenScaled": "Retain"},
    ("template", "metadata", "creationTimestamp"): None,
    ("template", "metadata", "annotations"): _is_restart_mark,
    ("template", "spec", "restartPolicy"): "Always",
    ("template", "spec", "dnsPolicy"): "ClusterFirst",
    ("template", "spec", "schedulerName"): "default-scheduler",
    # The old field, which the API server fills from `serviceAccountName`.
    ("template", "spec", "serviceAccount"): SameAs("serviceAccountName"),
    ("template", "spec", "containers", "*", "terminationMessagePath"): "/dev/termination-log",
    ("template", "spec", "containers", "*", "terminationMessagePolicy"): "File",
    ("template", "spec", "initContainers", "*", "terminationMessagePath"): "/dev/termination-log",
    ("template", "spec", "initContainers", "*", "terminationMessagePolicy"): "File",
    # `kubectl rollout restart` adds this beside the box's own annotation (safe-to-evict).
    ("template", "metadata", "annotations", RESTARTED_AT): lambda v: (
        isinstance(v, str) and _TIMESTAMP_RE.fullmatch(v) is not None
    ),
    ("template", "spec", "volumes", "*", "configMap", "defaultMode"): 420,
    ("template", "spec", "volumes", "*", "secret", "defaultMode"): 420,
}


def _default_allows(path: tuple[str, ...], value: Any, wanted_parent: dict) -> bool:
    for pattern, allowed in _SPEC_DEFAULTS.items():
        if len(pattern) == len(path) and all(
            p in ("*", k) for p, k in zip(pattern, path, strict=True)
        ):
            if isinstance(allowed, SameAs):
                if allowed.sibling not in wanted_parent:
                    return False
                allowed = wanted_parent[allowed.sibling]
            elif callable(allowed):
                return bool(allowed(value))
            return same_strictly(value, allowed, ("(default)",))  # a path no default matches
    return False


def same_strictly(existing: Any, wanted: Any, path: tuple[str, ...] = ()) -> bool:
    """`existing` is exactly `wanted`, at every depth, apart from keys `_SPEC_DEFAULTS` lists at their default."""
    if isinstance(wanted, dict):
        if not isinstance(existing, dict):
            return False
        for key, value in existing.items():
            if key in wanted:
                if not same_strictly(value, wanted[key], (*path, key)):
                    return False
            elif not _default_allows((*path, key), value, wanted):
                return False
        return all(key in existing for key in wanted)
    if isinstance(wanted, list):
        return (
            isinstance(existing, list)
            and len(existing) == len(wanted)
            and all(
                same_strictly(e, w, (*path, "*")) for e, w in zip(existing, wanted, strict=True)
            )
        )
    return type(existing) is type(wanted) and existing == wanted


def existing_images(existing: dict) -> list[Any]:
    """Every image the existing StatefulSet's pod would run, init and ephemeral containers included."""
    spec = existing.get("spec")
    template = spec.get("template") if isinstance(spec, dict) else None
    pod = template.get("spec") if isinstance(template, dict) else None
    if not isinstance(pod, dict):
        return [None]
    images: list[Any] = []
    for key in ("initContainers", "containers", "ephemeralContainers"):
        group = pod.get(key) or []
        if not isinstance(group, list):
            return [None]
        images += [c.get("image") if isinstance(c, dict) else None for c in group]
    return images or [None]


def _pvc_storage(pvc: Any) -> Any:
    try:
        return pvc["spec"]["resources"]["requests"]["storage"]
    except (KeyError, TypeError):
        return None


def _resources_for(size: BoxSize) -> dict:
    return {
        "requests": {"cpu": size.cpu_request, "memory": size.memory_request},
        "limits": {"cpu": size.cpu_limit, "memory": size.memory_limit},
    }


def _memory_limit_for(size: BoxSize) -> str:
    return str(_bytes(CONTROLLER_MEMORY_LIMIT) + _bytes(size.memory_limit))


def _existing_daily_calls(existing_container: Any) -> dict | None:
    """The daily call cap entry a box made before the cap was removed carries, whatever its value; None when it has
    none. Only a plain value: an entry read from anywhere else is not one this ever wrote."""
    if not isinstance(existing_container, dict) or not isinstance(
        existing_container.get("env"), list
    ):
        return None
    for env in existing_container["env"]:
        if isinstance(env, dict) and env.get("name") == DAILY_CALLS_ENV:
            if set(env) == {"name", "value"} and isinstance(env["value"], str):
                return {"name": DAILY_CALLS_ENV, "value": env["value"]}
            return None
    return None


def _with_daily_calls(spec: dict, entry: dict) -> dict:
    """`spec` as a template with the daily call cap made it: `entry` in the controller's env, straight after the
    gateway's switch, where that template put it."""
    out = copy.deepcopy(spec)
    controller = out["template"]["spec"]["containers"][0]
    env = controller["env"]
    at = next(i for i, e in enumerate(env) if e.get("name") == "SWITCH_CONTROLLER_PROVIDER_GATEWAY")
    env.insert(at + 1, copy.deepcopy(entry))
    return out


def _box_as_sized(wanted: dict, existing: dict, size: BoxSize) -> dict:
    """The StatefulSet this would have made at `size`, with the existing (already allowed) image in each container."""
    out = copy.deepcopy(wanted)
    have = existing["spec"]["template"]["spec"]["containers"]
    # The starter runs the box's image too: the existing (already allowed) one, as each main container does.
    have_init = existing["spec"]["template"]["spec"].get("initContainers") or []
    for i, starter in enumerate(out["spec"]["template"]["spec"].get("initContainers", [])):
        starter["image"] = (have_init[i] if i < len(have_init) else have[0])["image"]
    for container, existing_container in zip(
        out["spec"]["template"]["spec"]["containers"], have, strict=True
    ):
        container["image"] = existing_container["image"]
        if container["name"] == "agents":
            container["resources"] = _resources_for(size)
        for env in container.get("env", []):
            if env.get("name") == MEMORY_LIMIT_ENV:
                env["value"] = _memory_limit_for(size)
    return out


def _containers(sts: Any) -> list[Any] | None:
    try:
        containers = sts["spec"]["template"]["spec"]["containers"]
    except (KeyError, TypeError):
        return None
    return containers if isinstance(containers, list) else None


def _earlier_cas(wanted: dict, config: OperatorConfig) -> list[tuple[int | None, dict]]:
    """The `switch-ca` ConfigMap as this would make it now (None), then with each listed earlier bundle (its
    position in `earlier_box_cas`, from 1). Only those exact bundles: the content is never parsed or compared
    loosely."""
    shapes: list[tuple[int | None, dict]] = [(None, wanted)]
    for n, bundle in enumerate(config.earlier_box_cas, start=1):
        earlier = copy.deepcopy(wanted)
        earlier["data"]["ca.crt"] = bundle
        shapes.append((n, earlier))
    return shapes


def ca_matches(existing: dict, wanted: dict, config: OperatorConfig) -> bool:
    """An existing `switch-ca` is this box's own when it holds exactly what this makes now, or exactly a listed
    earlier bundle (a box made before a CA renewal). Nothing is written: such a box keeps the earlier bundle until
    it is recreated, and its controller reads it only at start anyway. Logs which earlier bundle, never content."""
    if isinstance(existing.get("data"), dict) and set(existing["data"]) != set(wanted["data"]):
        return False  # one key, `ca.crt`, and nothing beside it
    for n, shape in _earlier_cas(wanted, config):
        if matches(existing, shape):
            if n is not None:
                logger.warning(
                    "Re-used a box whose switch-ca holds earlier CA bundle %d of earlier_box_cas: namespace=%s",
                    n,
                    wanted["metadata"].get("namespace"),
                )
            return True
    return False


def _earlier_templates(spec: dict, daily_calls: dict | None) -> list[tuple[str | None, dict]]:
    """`spec` as this would make it now (named None), then each shape an earlier template made, named, so a box made
    before an upgrade is still this box's own and is re-used rather than refused. Only these exact shapes, listed
    one by one, never anything looser. A field added to the template needs an entry here
    (test_the_template_fields_have_their_earlier_shapes fails until it has one).
    - "with the daily call cap": the box's SWITCH_CONTROLLER_GATEWAY_DAILY_CALLS (`daily_calls`, whatever its
      value) in the controller's env, with or without the starter container. Nothing reads it any more, and the box
      keeps it until it is recreated: the operator may create StatefulSets, not change them."""
    before_starter = _before_starter(spec)
    shapes: list[tuple[str | None, dict]] = [
        (None, spec),
        ("before the starter container", before_starter),
    ]
    if daily_calls is not None:
        shapes += [
            ("with the daily call cap", _with_daily_calls(spec, daily_calls)),
            (
                "before the starter container, with the daily call cap",
                _with_daily_calls(before_starter, daily_calls),
            ),
        ]
    # Each of those, as made before Core went through the proxy: Core's host first in every container's NO_PROXY, and
    # Node not told to use HTTPS_PROXY. Such a box keeps its own way to Core (its egress rule's direct route and DNS,
    # `_before_core_through_proxy_egress`) until it is recreated.
    for name, shape in list(shapes):
        label = "before Core went through the proxy"
        shapes.append(
            (label if name is None else f"{name}, and {label}", _before_core_through_proxy(shape))
        )
    # Each of those, as made before the controller's memory was held whole (its request below its limit).
    for name, shape in list(shapes):
        part_held = copy.deepcopy(shape)
        for container in part_held["template"]["spec"]["containers"]:
            if container.get("name") == "controller":
                container["resources"]["requests"]["memory"] = EARLIER_CONTROLLER_MEMORY_REQUEST
        label = "before the controller's memory was held"
        shapes.append((label if name is None else f"{name}, and {label}", part_held))
    return shapes


def _before_core_through_proxy(spec: dict) -> dict:
    """The template before boxes reached Core through squid: Core's host (from SWITCH_SERVER) first in NO_PROXY, and no
    NODE_USE_ENV_PROXY."""
    out = copy.deepcopy(spec)
    containers = out["template"]["spec"]["containers"]
    server = next(
        (
            e.get("value", "")
            for c in containers
            for e in c.get("env", [])
            if e.get("name") == "SWITCH_SERVER"
        ),
        "",
    )
    host = server.removeprefix("https://")
    for container in containers:
        env = [e for e in container.get("env", []) if e.get("name") != "NODE_USE_ENV_PROXY"]
        for e in env:
            if e.get("name") in ("NO_PROXY", "no_proxy"):
                e["value"] = f"{host},{e['value']}"
        container["env"] = env
    return out


def _before_core_through_proxy_egress(egress: dict, config: OperatorConfig) -> dict:
    """agent-egress as it was before Core went through squid: the cluster's DNS, a direct route to Core's ranges on
    443, then squid."""
    out = copy.deepcopy(egress)
    out["spec"]["egress"] = [
        {
            "to": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                    },
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                }
            ],
            "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
        },
        {
            "to": [{"ipBlock": {"cidr": cidr}} for cidr in config.server_cidrs],
            "ports": [{"protocol": "TCP", "port": 443}],
        },
        *egress["spec"]["egress"],
    ]
    return out


def made_before_core_through_proxy(box: dict | None) -> bool:
    """Whether the box's StatefulSet is from before Core went through the proxy: its controller isn't told to use
    HTTPS_PROXY, so it reaches Core directly and needs DNS and a direct route to Core."""
    if box is None:
        return False
    containers = ((box.get("spec") or {}).get("template") or {}).get("spec", {}).get(
        "containers"
    ) or []
    controller = next(
        (c for c in containers if isinstance(c, dict) and c.get("name") == "controller"), None
    )
    if controller is None:
        return False
    return not any(e.get("name") == "NODE_USE_ENV_PROXY" for e in controller.get("env") or [])


def egress_for_box(egress: dict, box: dict | None, config: OperatorConfig) -> dict:
    """The agent-egress a box works with: today's (the proxy only), or, for a box whose StatefulSet is from before
    Core went through the proxy, that earlier rule (DNS, Core's ranges, the proxy). Such a box keeps its own way to
    Core until it is recreated; an egress update must never take it away. Built from the configuration alone, so
    giving it a rule it already returned gives the same rule back."""
    today = egress_policy(egress["metadata"]["namespace"], config)
    return (
        _before_core_through_proxy_egress(today, config)
        if made_before_core_through_proxy(box)
        else today
    )


def _stop(stop_after: Callable[[str], None] | None, step: str) -> None:
    if stop_after is not None:
        stop_after(step)


class _T2Refused(Exception):
    def __init__(self, status: int | None):
        super().__init__(status)
        self.status = status


def _is_t2(sts: dict) -> bool:
    return bool(sts["spec"]["template"]["spec"].get("initContainers"))


def _as_t1(sts: dict) -> dict:
    """The same StatefulSet as template t1 made it (`_before_starter`)."""
    out = copy.deepcopy(sts)
    out["spec"] = _before_starter(out["spec"])
    return out


def _before_starter(spec: dict) -> dict:
    """The template before the starter container (template t1): no init container, no `login-check` volume, the
    code Secret at the server's default mode, and no pod annotation. Such a box waits for nothing at start, as
    before; its code is written before its first start, so it starts as it always did."""
    out = copy.deepcopy(spec)
    template = out["template"]
    template["metadata"].pop("annotations", None)
    pod = template["spec"]
    pod.pop("initContainers", None)
    pod["volumes"] = [v for v in pod["volumes"] if v["name"] != "login-check"]
    for volume in pod["volumes"]:
        if volume["name"] == "enrol":
            volume["secret"].pop("defaultMode", None)
    return out


def box_matches(
    existing: dict, wanted: dict, config: OperatorConfig, agents_disk: str | None
) -> bool:
    """An existing StatefulSet is this box's own when, for one configured size whose disk equals the agents disk's
    request, its whole spec is strictly what this would make at that size, with one allowed image in every container.
    The images must already have passed `config.image_allowed`. Its metadata must hold what this sets, and the scaler
    may have started it (one replica)."""
    have = _containers(existing)
    want = _containers(wanted)
    if have is None or want is None or len(have) != len(want):
        return False
    if not all(isinstance(c, dict) for c in have) or len({c.get("image") for c in have}) != 1:
        return False  # the template runs one image in both containers
    if not contains(existing.get("metadata"), wanted["metadata"]):
        return False
    replicas = existing["spec"].get("replicas")
    if replicas not in (0, 1) or isinstance(replicas, bool):
        return False
    for size in config.sizes.values():
        if size.disk != agents_disk:
            continue
        sized = _box_as_sized(wanted, existing, size)
        sized["spec"]["replicas"] = replicas
        for earlier, shape in _earlier_templates(sized["spec"], _existing_daily_calls(have[0])):
            if same_strictly(existing["spec"], shape):
                if earlier is not None:
                    logger.warning(
                        "Re-using box %s/box made by an earlier template (%s); it keeps that shape until it is recreated.",
                        existing.get("metadata", {}).get("namespace"),
                        earlier,
                    )
                return True
    return False


def agents_disk_matches(existing: dict, wanted: dict, config: OperatorConfig) -> bool:
    """The existing agents disk is this box's own when it matches exactly apart from its storage request, which
    must equal one configured size's disk. The StatefulSet's check then ties it to that same size."""
    storage = _pvc_storage(existing)
    if storage not in {size.disk for size in config.sizes.values()}:
        return False
    sized = copy.deepcopy(wanted)
    sized["spec"]["resources"]["requests"]["storage"] = storage
    return matches(existing, sized)


def with_box(
    current: Mapping[str, str],
    machine_id: str,
    namespace: str,
    ceiling: int,
    removals: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """The box map with this box in it, or None when it's already there. Refused if the namespace is already
    someone else's or retired (`box-removals`), or the map holds the ceiling of live boxes (entries not retired).

    A machine already in the map keeps its entry, with one exception: a migration retry after a rollback, whose
    old box Core named for removal. Its entry may point at the new box only when the old namespace is already
    retired and the new one is in neither the map nor `box-removals`. The caller also checks the old namespace is
    gone from the cluster (`BoxOperator._add_to_box_map`)."""
    removals = removals or {}
    if namespace in removals:
        raise ProvisionFailed("box_map_failed")
    old = current.get(machine_id)
    if old == namespace:
        return None
    if namespace in current.values():
        raise ProvisionFailed("box_map_failed")
    if old is not None and old not in removals:
        raise ProvisionFailed("box_map_failed")
    if len(live_boxes(current, removals)) >= ceiling:
        raise ProvisionFailed("ceiling_reached")
    return {**current, machine_id: namespace}


class OperatorCore(Protocol):
    def claim(
        self, report: dict | None = None, wait: bool = True
    ) -> dict | None: ...  # without the long-poll when not `wait`
    def is_open(
        self, action_id: str, claim_token: str
    ) -> bool: ...  # the bind is still this claim's
    def step(self, action_id: str, claim_token: str, step: str) -> bool: ...  # False on Core's 409
    def result(
        self,
        action_id: str,
        claim_token: str,
        result: str,
        namespace: str | None,
        failed_at: str | None,
    ) -> None: ...
    def rollout_health(
        self, report: dict
    ) -> (
        dict | None
    ): ...  # Core's word on the boxes asked about; HTTPError 404 from a Core from before
    def removal_claim(self) -> dict | None: ...  # the next box named for removal, or None
    def removal_gone(self, machine_id: str, claim_token: str) -> bool: ...  # False on Core's 409


class OperatorKube(Protocol):
    def create_or_get(
        self, obj: dict
    ) -> dict | None: ...  # None when created, else the existing object
    def replace(
        self, obj: dict, resource_version: str
    ) -> dict: ...  # PUT at that version: Refused on 403/422, HTTPError 409 if it changed meanwhile
    def get_policy(
        self, namespace: str, name: str
    ) -> dict | None: ...  # a box's network policy, None when there is none
    def box_map(
        self,
    ) -> tuple[dict[str, str], Any]: ...  # the map, and the map as read for the write
    def write_box_map(self, boxes: dict[str, str], read: Any) -> None: ...  # BoxMapConflict on 409
    def admits(
        self, obj: dict
    ) -> bool | None: ...  # a dry-run create: True, False (refused), None (unknown)
    def read_list(
        self, name: str
    ) -> tuple[
        dict[str, str], Any
    ]: ...  # an add-only list, every shard, and the list as read for the write
    def write_list(
        self, name: str, data: dict[str, str], read: Any
    ) -> None: ...  # one entry added or changed; BoxMapConflict on 409
    def get_namespace(self, name: str) -> dict | None: ...  # None when there's none
    def get_box(
        self, namespace: str
    ) -> dict | None: ...  # the box's StatefulSet, None when there's none
    # The persistent volumes whose claim was in `namespace`, each as `name (phase, reclaim policy)`.
    def volumes_left(self, namespace: str) -> list[str]: ...
    def rollout_state(
        self,
    ) -> tuple[
        str | None, str | None
    ]: ...  # the update pass's saved progress and its version, or (None, None)
    def rollout_progress(
        self,
    ) -> str | None: ...  # the rest of the saved progress (`ROLLOUT_PROGRESS_KEY`), or None
    def write_rollout_state(
        self,
        state: str,
        resource_version: str | None,
        progress: str | None,
        press_held: str | None = None,
    ) -> str: ...  # made, or replaced at that version (BoxMapConflict on 409); the new version
    def rollout_press_held(
        self,
    ) -> str | None: ...  # the boxes a press moved back, as saved, or None


class Refused(Exception):
    """The cluster refused a create (the account's rights or an admission policy). `status` is the HTTP status
    (403 or 422), when known."""

    def __init__(self, status: int | None = None):
        super().__init__(status)
        self.status = status


# What the Kubernetes client answers for a Secret that already exists: the operator has no right to read any Secret,
# so it can't compare one. That's safe because both are made empty, and the namespace,
# made and checked first, already carries this machine's id.
EXISTS_UNREAD: dict = {}


BOX_MAP_TRIES = 5
# A held removal that hasn't moved on (namespace gone, a volume fewer) for this long is let go with an alert, so one
# removal stuck on the cluster never holds up every other. It's under Core's 15-minute claim lease, so the next claim
# skips this one while its lease runs (#2818); after that Core offers the removals nobody has claimed first, then the
# least recently claimed, so it comes back after the others.
REMOVAL_STALL_S = 10 * 60.0
# A cluster call in a box's steps that fails for a reason that may pass (a 5xx, a 429, a timeout, no connection) is
# tried again after these waits; still failing, it's reported to Core as a failure, so the person sees an error at
# once and can retry, rather than the box sitting queued while the action's lease runs out.
CLUSTER_RETRY_WAITS_S = (1.0, 3.0, 6.0)


class BoxOperator:
    def __init__(
        self,
        core: OperatorCore,
        kube: OperatorKube,
        config: OperatorConfig,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rollout_kube: RolloutKube | None = None,
        wall: Callable[[], float] = time.time,
    ):
        self._core = core
        self._kube = kube
        self._config = config
        # The update pass's reads and its one write (`BoxImageKubeApi`); None: no update pass.
        self._rollout_kube = rollout_kube
        self._rollout = Rollout()
        self._rollout_checked: float | None = None
        # The last pass's summary for the claim report; None before a pass, or while the progress is held.
        self._rollout_summary: dict[str, Any] | None = None
        self._wall = wall
        # The saved progress: read back once (`_rollout_loaded`), then written whenever a pass changes it, at the
        # version last read or written.
        self._rollout_loaded = False
        # Saved progress that couldn't be read: the rollout is held (fails closed) and the progress left as it is,
        # read again each pass, until someone fixes or deletes `box-rollout`.
        self._rollout_held = False
        self._rollout_saved: str | None = None
        self._rollout_version: str | None = None
        self._rollout_failed_passes = 0
        # The keys from before canaries went have been warned about (`RolloutConfig.ignored`), once per process.
        self._ignored_said = False
        # The automatic rollback's word with Core: whether Core takes its fields (it says so in its answer), and
        # what it has heard for the current target (`_rollback_report`).
        self._core_takes_rollback: bool | None = (
            None  # None: not known yet (sent, and dropped if refused)
        )
        self._rollback_target: str | None = None
        self._rollback_told: frozenset[str] = frozenset()
        self._rollback_failed_told: frozenset[str] = frozenset()
        self._rollback_said: tuple | None = None
        self._rollback_refused_until = 0.0
        self._progress_refused_until = 0.0
        self._health: Health | None = None
        self._health_for: str | None = None  # the target image Core's word on health is about
        self._health_refused_until = 0.0
        # The (target, generation) Core last echoed back.
        self._generation_told: tuple[str, int] | None = None
        # When Core was last asked, and whether its answer named boxes to move first (then it's asked every few
        # seconds).
        self._asked_at: float | None = None
        self._move_first_pending = False
        self._clock = clock
        self._sleep = sleep
        self._names_admitted = False
        self._names_checked: float | None = None
        self._egress_checked: float | None = None
        self._t2_refused_until = 0.0
        self._inventory_refused_until = 0.0
        self._movable_refused_until = 0.0
        self._boxes_refused_until = 0.0
        self._removal: dict[str, Any] | None = (
            None  # the removal this operator holds: machine, namespace, token
        )

    def t2_admitted(self) -> bool:
        """False for an hour after the cluster refused a t2 box."""
        return self._clock() >= self._t2_refused_until

    def _check_names(self) -> None:
        """At start and hourly: does the cluster admit a box-keyed namespace? A refusal drops `box_keyed_names`; an
        error that isn't one keeps the last answer."""
        now = self._clock()
        if self._names_checked is not None and now - self._names_checked < NAMES_RECHECK_S:
            return
        self._names_checked = now
        try:
            admitted = self._kube.admits(namespace_object(PROBE_NAMESPACE, PROBE_MACHINE))
        except Exception as error:  # never stops a claim
            logger.warning(
                "Box-keyed names check failed (%s); keeping the last answer.", type(error).__name__
            )
            return
        if admitted is None:
            return
        if admitted != self._names_admitted:
            logger.info(
                "Box-keyed names %s by the cluster's admission policy.",
                "admitted" if admitted else "refused",
            )
        self._names_admitted = admitted

    def report(self) -> dict:
        """What each claim tells Core: this build's template revision and what it can make."""
        self._check_names()
        capabilities = []
        if self._names_admitted and BOX_KEYED_EGRESS_READY:
            capabilities.append(BOX_KEYED_NAMES)
        if POOL_BIND_READY and self.t2_admitted():
            capabilities += [POOL, BIND]
        if UPDATE_READY and self._rollout_kube is not None:
            capabilities.append(UPDATE)
        report: dict[str, Any] = {
            "template_revision": template_revision(self._config),
            "capabilities": capabilities,
        }
        if self._clock() >= self._inventory_refused_until:
            report.update(self._inventory())
            if self._clock() < self._boxes_refused_until:
                report.pop(
                    "boxes", None
                )  # too large for a proxy in front of Core (`_claim_smaller`)
            if self._rollout_summary is not None:
                if self._clock() >= self._movable_refused_until:
                    report["rollout"] = self._rollout_summary
                    report[MOVABLE_KEY] = self._movable_sent()
                    report[CANARIES_KEY] = self._update_open()
                    report[CANARIES_CONFIGURED_KEY] = True
                    report[PRESS_HELD_KEY] = len(self._rollout.press_held)
                    report[RECOVERY_KEY] = {
                        "stuck": len(self._rollout.stuck),
                        "rolled_back": len(self._rollout.rolled_back),
                        "rollback_failed": len(self._rollout.rollback_failed),
                        "left_for_a_person": len(self._rollout.left_for_a_person),
                        "waiting_for_room": len(self._rollout.capacity),
                    }
                    names = self.image_names()
                    if names:
                        report[NAMES_KEY] = names
                else:
                    report["rollout"] = summary_for_older_core(self._rollout_summary)
        return report

    def _movable_sent(self) -> list[str]:
        """The movable boxes as the claim names them, at most `MAX_MOVABLE_SENT`, critical ones first."""
        movable = self._rollout.movable
        if len(movable) <= MAX_MOVABLE_SENT:
            return sorted(movable)
        critical = self._rollout.critical_movable & movable
        first = sorted(critical)[:MAX_MOVABLE_SENT]
        rest = sorted(movable - critical)[: MAX_MOVABLE_SENT - len(first)]
        return sorted(first + rest)

    def _inventory(self) -> dict[str, Any]:
        """The box map's size, the ceiling and its namespaces, or nothing if the map can't be read: a claim never
        waits on it."""
        try:
            boxes, _ = self._kube.box_map()
            live = live_boxes(boxes, self._removals())
        except Exception as error:
            logger.warning("Box map not read for the claim report (%s).", type(error).__name__)
            return {}
        return {
            "boxes_live": len(live),
            "ceiling": self._config.ceiling,
            "boxes": sorted(set(live.values())),
        }

    def _core_claim(self, report: dict) -> dict | None:
        """A claim, without the long wait while critical boxes are still to move (`Rollout.backlog`), so the next
        chunk goes right after, or while boxes are behind on a critical update or Core holds a wake for a move, so
        the 5-second passes and checks aren't held to the 25-second long-poll."""
        if self._rollout.backlog or self._rollout.critical_left or self._move_first_pending:
            # Boxes behind on a critical update, or a wake Core holds for a move: the next round (5-second passes,
            # the held box moved) mustn't wait out the long-poll.
            return self._core.claim(report, wait=False)
        return self._core.claim(report)

    def _claim(self) -> dict | None:
        report = self.report()
        try:
            claimed = self._core_claim(report)
            if MOVABLE_KEY in report:
                self._rollout.movable_refused_since = None
                self._rollout.movable_refused_alerted = False
            return claimed
        except HTTPError as error:
            if error.code == 413 or (error.code == 422 and claim_too_long(error, report)):
                # Too large, not too new: the box list goes, the movable list never does.
                return self._claim_smaller(report, error.code)
            if error.code != 422 or not (
                MOVABLE_KEY in report or any(key in report for key in INVENTORY_KEYS)
            ):
                raise
        if MOVABLE_KEY in report:
            # Most likely a Core from before the movable list and the `critical` stage: try again in the words it
            # takes, keeping the inventory.
            self._movable_refused_until = self._clock() + INVENTORY_RETRY_S
            self._note_movable_refused()
            logger.info(
                "Core doesn't take the movable boxes or the critical stage; claiming without them for an hour."
            )
            report = {
                k: v
                for k, v in report.items()
                if k
                not in (
                    MOVABLE_KEY,
                    CANARIES_KEY,
                    CANARIES_CONFIGURED_KEY,
                    PRESS_HELD_KEY,
                    RECOVERY_KEY,
                    NAMES_KEY,
                )
            }
            if "rollout" in report:
                report["rollout"] = summary_for_older_core(report["rollout"])
            try:
                return self._core_claim(report)
            except HTTPError as error:
                if error.code != 422 or not any(key in report for key in INVENTORY_KEYS):
                    raise
        self._inventory_refused_until = self._clock() + INVENTORY_RETRY_S
        logger.info("Core doesn't take the box map report; claiming without it for an hour.")
        return self._core_claim({k: v for k, v in report.items() if k not in INVENTORY_KEYS})

    def _note_movable_refused(self) -> None:
        now = self._clock()
        state = self._rollout
        if state.movable_refused_since is None:
            state.movable_refused_since = now
        elif (
            not state.movable_refused_alerted
            and now - state.movable_refused_since >= MOVABLE_REFUSED_ALERT_S
        ):
            state.movable_refused_alerted = True
            logger.error(
                "Box operator ALERT: Core keeps refusing the movable boxes: %d hours; it stops every box behind,"
                " with deadlines from publication, until it takes them",
                int((now - state.movable_refused_since) // 3600),
            )

    def _claim_smaller(self, report: dict, status: int) -> dict | None:
        """A claim too large for Core or a proxy in front of it (413), or with a list longer than Core takes (a 422
        about length, `claim_too_long`): claimed again without `boxes`, the larger list, which isn't offered again for
        an hour. The rollout and its movable list stay: without them Core would put every box behind the update to
        sleep. Still too large, nothing is claimed (an ALERT, raised): a claim is never sent without the movable list
        it had."""
        if "boxes" in report:
            logger.error(
                "Box operator ALERT: the claim with its box lists was too large (%d): boxes=%d movable=%d;"
                " claiming without the box list for an hour.",
                status,
                len(report["boxes"]),
                len(report.get(MOVABLE_KEY) or []),
            )
            self._boxes_refused_until = self._clock() + INVENTORY_RETRY_S
            report = {k: v for k, v in report.items() if k != "boxes"}
            try:
                return self._core.claim(report)
            except HTTPError as error:
                if not (error.code == 413 or (error.code == 422 and claim_too_long(error, report))):
                    raise
                status = error.code
        logger.error(
            "Box operator ALERT: the claim was too large even without its box list (%d): movable=%d; nothing"
            " claimed.",
            status,
            len(report.get(MOVABLE_KEY) or []),
        )
        raise ClaimTooLarge()

    def run_once(self) -> bool:
        """Takes the held removal one step on, then claims and makes at most one box. False when Core had nothing
        waiting."""
        self.removal_once()
        self.refresh_egress()
        self.rollout_once()
        raw = self._claim()
        if raw is None:
            # Busy while critical boxes wait to move: the next round moves the next chunk at once.
            return bool(self._rollout.backlog)
        try:
            action = ProvisionAction.parse(raw)
        except ActionError as error:
            # Core makes every action from its own checked ids, so this means a Core fault. It isn't reported: the
            # result would need a namespace this can't form, and Core refuses any other. The claim's lease runs out,
            # and Core ends the action as expired after its 15 minutes.
            logger.error("Provision action refused: bad %s", error)
            return True
        if action.kind == POOL:
            self.pool(action)
        elif action.kind == UPDATE:
            self.update(action)
        elif action.kind == BIND:
            self.bind(action)
        else:
            self.provision(action)
        return True

    # ---- the warm pool ----

    def pool(self, action: ProvisionAction) -> None:
        """A pool box: a normal new box made early, without its network rule to Core and squid (`agent-egress`) and
        without a box-map entry, so it reaches nothing and nothing that serves people knows it; and a `pool-map`
        entry, so the scaler starts it (its starter waits for a code it can't get until it's bound)."""
        namespace = action.namespace
        self._agents_disk = None
        try:
            self._refuse_retired(namespace)
            for step, obj in box_objects(action, self._config):
                if obj["kind"] == "NetworkPolicy" and obj["metadata"]["name"] == "agent-egress":
                    continue
                self._make(step, obj)
            self._add_to_list(POOL_MAP_SECRET, action.machine_id, namespace)
            self._core.result(action.action_id, action.claim_token, "done", namespace, None)
            logger.info("Pool box made: action=%s namespace=%s", action.action_id, namespace)
        except ProvisionFailed as failure:
            logger.warning(
                "Pool box not made: action=%s failed at %s", action.action_id, failure.code
            )
            self._core.result(
                action.action_id, action.claim_token, "failed", namespace, failure.code
            )

    def bind(
        self, action: ProvisionAction, stop_after: Callable[[str], None] | None = None
    ) -> None:
        """Give a waiting pool box to a person. Every step only adds, and the box-map entry (what makes it the
        person's live box) comes last:

        - B1: the namespace exists and its `machine-id` annotation is the machine Core is binding.
        - Before B2, Core records `owner_writing`; a 409 there means the bind isn't open: nothing written.
        - B2: `box-owners[namespace] = person`, add-only.
        - B3: the box's `agent-egress` network rule, exactly as a normal box has it.
        - Before B4, Core is asked again whether this claim is still open; if not, nothing more is written.
        - B4: the box-map entry. Then `done`.

        `stop_after` is for tests only (to crash at each step): no setting or input reaches it."""
        namespace = action.namespace
        failed_at: str | None = None
        try:
            self._refuse_retired(namespace)
            existing = self._cluster("object_refused", self._kube.get_namespace, namespace)
            annotations = ((existing or {}).get("metadata") or {}).get("annotations") or {}
            if existing is None or annotations.get(MACHINE_ANNOTATION) != action.machine_id:
                raise ProvisionFailed("bind_machine_mismatch")
            _stop(stop_after, "B1")
            if not self._core.step(action.action_id, action.claim_token, "owner_writing"):
                raise ProvisionFailed("bind_closed")
            _stop(stop_after, "owner_writing")
            self._add_owner(namespace, action.user)
            _stop(stop_after, "B2")
            (egress,) = [
                obj
                for _, obj in box_objects(action, self._config)
                if obj["kind"] == "NetworkPolicy" and obj["metadata"]["name"] == "agent-egress"
            ]
            # A pool box made before Core went through the proxy still reaches Core directly: its rule keeps the
            # route its StatefulSet works with.
            self._make(
                "policies_ready",
                egress_for_box(egress, self._kube.get_box(namespace), self._config),
            )
            _stop(stop_after, "B3")
            if not self._core.is_open(action.action_id, action.claim_token):
                raise ProvisionFailed("bind_closed")
            self._add_to_box_map(action.machine_id, namespace)
            _stop(stop_after, "B4")
        except ProvisionFailed as failure:
            failed_at = failure.code
            if failed_at == "bind_owner_taken":
                logger.error(
                    "Box operator ALERT: a pool box being bound already has another owner."
                )
            else:
                logger.warning("Bind not done: action=%s failed at %s", action.action_id, failed_at)
        result = "failed" if failed_at else "done"
        self._core.result(action.action_id, action.claim_token, result, namespace, failed_at)
        if not failed_at:
            logger.info("Pool box bound: action=%s namespace=%s", action.action_id, namespace)

    def _cluster(self, failed_at: str, call: Callable[..., Any], *args: Any) -> Any:
        """One cluster call in a box's steps. What the steps already handle passes through (a refusal, a list
        conflict, a failure already named). A 5xx, 429, timeout or lost connection is tried again after
        `CLUSTER_RETRY_WAITS_S`; any other error, or one still failing after the last wait, becomes `failed_at`,
        reported to Core. Logs the error's type and status only."""
        for wait in (*CLUSTER_RETRY_WAITS_S, None):
            try:
                return call(*args)
            except (Refused, BoxMapConflict, ProvisionFailed, _T2Refused):
                raise
            except Exception as error:
                status = error.code if isinstance(error, HTTPError) else None
                if isinstance(error, HTTPError):
                    passing = status == 429 or status >= 500
                else:
                    passing = isinstance(error, (URLError, TimeoutError, OSError))
                if passing and wait is not None:
                    self._sleep(wait)
                    continue
                logger.warning(
                    "Cluster error in a box's steps (%s%s); reporting %s.",
                    type(error).__name__,
                    f" {status}" if status else "",
                    failed_at,
                )
                raise ProvisionFailed(failed_at) from None
        raise AssertionError("unreachable")

    def _add_owner(self, namespace: str, user: str) -> None:
        """`box-owners[namespace] = user`, add-only. The same entry again is fine (a retried bind); any other
        owner already there is `bind_owner_taken`."""
        for _ in range(BOX_MAP_TRIES):
            owners, version = self._cluster(
                "box_map_failed", self._kube.read_list, BOX_OWNERS_SECRET
            )
            if owners.get(namespace) == user:
                return
            if namespace in owners:
                raise ProvisionFailed("bind_owner_taken")
            try:
                self._cluster(
                    "box_map_failed",
                    self._kube.write_list,
                    BOX_OWNERS_SECRET,
                    {**owners, namespace: user},
                    version,
                )
                return
            except BoxMapConflict:
                continue
        raise ProvisionFailed("box_map_failed")

    def _add_to_list(self, name: str, key: str, value: str) -> None:
        """An add-only list (`pool-map`): this entry added, the same entry again fine, any other refused."""
        for _ in range(BOX_MAP_TRIES):
            current, version = self._cluster("box_map_failed", self._kube.read_list, name)
            if current.get(key) == value:
                return
            if key in current or value in current.values():
                raise ProvisionFailed("box_map_failed")
            try:
                self._cluster(
                    "box_map_failed", self._kube.write_list, name, {**current, key: value}, version
                )
                return
            except BoxMapConflict:
                continue
        raise ProvisionFailed("box_map_failed")

    def provision(self, action: ProvisionAction) -> None:
        namespace: str | None = None
        self._agents_disk: str | None = None  # the agents disk's storage request, made or found
        try:
            namespace = action.namespace or namespace_for(action.user)
            self._refuse_retired(namespace)
            for step, obj in box_objects(action, self._config):
                self._make(step, obj)
            if is_box_keyed(namespace):
                # A box-keyed box's owner entry comes before its box-map entry, as a bind's B2 before B4: its egress
                # follows the owner, so it's never live without one.
                self._add_owner(namespace, action.user)
            self._add_to_box_map(action.machine_id, namespace)
            self._core.result(action.action_id, action.claim_token, "done", namespace, None)
            logger.info(
                "Box made: action=%s machine=%s namespace=%s",
                action.action_id,
                action.machine_id,
                namespace,
            )
        except ProvisionFailed as failure:
            logger.warning(
                "Box not made: action=%s machine=%s failed at %s",
                action.action_id,
                action.machine_id,
                failure.code,
            )
            self._core.result(
                action.action_id, action.claim_token, "failed", namespace, failure.code
            )

    def _make(self, step: str, obj: dict) -> None:
        if obj["kind"] == "StatefulSet" and _is_t2(obj):
            if not self.t2_admitted():
                obj = _as_t1(obj)
            else:
                try:
                    self._make_one(step, obj, quiet_refusal=True)
                    return
                except _T2Refused as refusal:
                    self._t2_refused_until = self._clock() + T2_REFUSED_RETRY_S
                    logger.warning(
                        "Template t2 refused by the cluster's admission (%s); making this box as t1, and pool and"
                        " bind stay off for an hour.",
                        refusal.status or "refused",
                    )
                    obj = _as_t1(obj)
        self._make_one(step, obj)

    def _make_one(self, step: str, obj: dict, quiet_refusal: bool = False) -> None:
        refused = (
            "name_refused"
            if step == "namespace_ready"
            else ("policy_refused" if step == "policies_ready" else "object_refused")
        )
        try:
            existing = self._cluster(refused, self._kube.create_or_get, obj)
        except Refused as error:
            if quiet_refusal:
                raise _T2Refused(error.status) from None
            logger.warning("Create refused: %s %s", obj["kind"], obj["metadata"]["name"])
            raise ProvisionFailed(refused) from None
        if existing is EXISTS_UNREAD:
            if obj["kind"] != "Secret":
                raise ProvisionFailed(refused)  # only a Secret may come back unread
            return
        is_agents_disk = (
            obj["kind"] == "PersistentVolumeClaim" and obj["metadata"]["name"] == AGENTS_DISK
        )
        if existing is None:
            if is_agents_disk:
                self._agents_disk = _pvc_storage(obj)
            return
        if obj["kind"] == "StatefulSet":
            if not all(self._config.image_allowed(i) for i in existing_images(existing)):
                # Never logs the image itself: it's whatever was put there.
                logger.error(
                    "Box operator ALERT: an existing box runs an image that isn't pinned or allowed: namespace=%s",
                    obj["metadata"]["namespace"],
                )
                raise ProvisionFailed(refused)
            ours = box_matches(existing, obj, self._config, self._agents_disk)
        elif is_agents_disk:
            ours = agents_disk_matches(existing, obj, self._config)
            if ours:
                self._agents_disk = _pvc_storage(existing)
        elif obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == CA_CONFIGMAP:
            ours = ca_matches(existing, obj, self._config)
        elif obj["kind"] == "NetworkPolicy" and obj["metadata"]["name"] == AGENT_EGRESS:
            # A box made, bound or made again under an older configuration (a Switch server range since changed)
            # gets today's rule rather than keeping the old one for good: the rule its StatefulSet works with
            # (`egress_for_box`).
            wanted = egress_for_box(
                obj, self._kube.get_box(obj["metadata"]["namespace"]), self._config
            )
            if existing.get("spec") != wanted["spec"]:
                if self._egress_is_ours(obj["metadata"]["namespace"]):
                    self._replace_egress(existing, wanted, refused)
                else:
                    logger.info(
                        "Box agent-egress left as it is (a migration's copy window): namespace=%s",
                        obj["metadata"]["namespace"],
                    )
            return
        else:
            ours = matches(existing, obj)
        if not ours:
            logger.warning(
                "Already there, and not ours: %s %s", obj["kind"], obj["metadata"]["name"]
            )
            raise ProvisionFailed(refused)

    # ---- a box moved at its owner's press ----

    def image_names(self) -> dict[str, str]:
        """The configured release names, by each image's digest (`sha256:…`), for Core's device list."""
        return {
            image.rsplit("@", 1)[1]: name
            for image, name in sorted(self._config.releases.items())
            if "@" in image
        }

    def _press_allowed(self) -> bool:
        """What any move at an owner's press needs, whatever the target: an update pass, and the rollout neither held,
        paused nor stopped."""
        return (
            self._rollout_kube is not None
            and not self._rollout_held
            and not self._config.rollout.paused
            and self._rollout.stopped is None
        )

    def _update_open(self) -> bool:
        """Whether a box may be moved at its owner's press now: the last update pass ran on the configured target (so
        from publication on), and the rollout is neither paused, stopped nor held."""
        return (
            self._press_allowed()
            and self._rollout.image == self._config.image
            and self._rollout.update_open
        )

    def update(self, action: ProvisionAction) -> None:
        """Move one asleep box at its owner's press, through the same one write the update pass makes:

        - The namespace must be the machine's live box in the box map.
        - `forward`: to the configured target, only while the rollout is open to it (`_update_open`); or, when the
          target moved on since its owner pressed, to the version pressed for, if still allowed and the rollout neither
          paused, stopped nor held (`_press_allowed`). Never in the rollout's own watch: Core watches the start.
        - `back`: to the image Core names, only one still allowed and not the target. It's raised to the team (a
          paging ALERT), and counts towards the rollout's stop as a failed wake does (`note_moved_back`).
        - Only while the box is asleep (read again just before the write, at the version read)."""
        namespace = action.namespace
        failed_at: str | None = None
        try:
            boxes, _ = self._cluster("object_refused", self._kube.box_map)
            live = live_boxes(boxes, self._cluster("object_refused", self._removals))
            if live.get(action.machine_id) != namespace or self._rollout_kube is None:
                raise ProvisionFailed("update_not_mapped")
            if action.direction == "back":
                image = next(
                    (
                        i
                        for i in sorted(self._config.allowed_images)
                        if i.rsplit("@", 1)[1] == action.image_digest and i != self._config.image
                    ),
                    None,
                )
                if image is None:
                    raise ProvisionFailed("update_image_not_allowed")
            elif action.target_image is not None and not _digest_of(self._config.image).startswith(
                action.target_image
            ):
                # The target moved on after Core began restarting the box: it finishes on the version its owner pressed
                # for, so long as that's still allowed and the rollout neither paused, stopped nor held, and the newer
                # one is offered after.
                if not self._press_allowed():
                    raise ProvisionFailed("update_rollout_closed")
                image = next(
                    (
                        i
                        for i in sorted(self._config.allowed_images)
                        if _digest_of(i).startswith(action.target_image)
                    ),
                    None,
                )
                if image is None:
                    raise ProvisionFailed("update_rollout_closed")
            else:
                if not self._update_open():
                    raise ProvisionFailed("update_rollout_closed")
                image = self._config.image
            sts = self._cluster("object_refused", self._rollout_kube.statefulset, namespace)
            if sts is None:
                raise ProvisionFailed("update_not_mapped")
            spec = sts.get("spec") or {}
            if spec.get("replicas") != 0:
                raise ProvisionFailed("update_box_awake")
            if not all(i == image for i in existing_images(sts)):
                try:
                    self._rollout_kube.update_image(namespace, image, sts)
                except BoxChanged:
                    raise ProvisionFailed("update_box_changed") from None
                except HTTPError:
                    raise ProvisionFailed("object_refused") from None
            if action.direction == "back":
                # A failed press counts towards the stop, as a failed wake of the rollout's own does.
                owners = self._health.owners if self._health is not None else {}
                note_moved_back(self._rollout, namespace, self._settings(), owners.get(namespace))
            else:
                # Pressed: Core watches its start now (and moves it back if it fails, which counts towards the stop),
                # so it leaves the rollout's own watch, even if the rollout's pass moved it while Core had it asleep
                # for the press.
                self._rollout.moved.pop(namespace, None)
                self._rollout.pressed.add(namespace)
                self._rollout.checks.pop(namespace, None)
            self._save_rollout(self._clock())
        except ProvisionFailed as failure:
            failed_at = failure.code
            logger.warning(
                "Box not moved at its owner's press: action=%s failed at %s",
                action.action_id,
                failed_at,
            )
        result = "failed" if failed_at else "done"
        self._core.result(action.action_id, action.claim_token, result, namespace, failed_at)
        if not failed_at:
            logger.info(
                "Box moved at its owner's press: action=%s namespace=%s direction=%s",
                action.action_id,
                namespace,
                action.direction,
            )

    # ---- a box's rule out, kept to the current configuration ----

    def _egress_is_ours(self, namespace: str) -> bool:
        """Whether the operator may bring the namespace's `agent-egress` up to date: only in a box namespace as
        it makes them (`enforce: restricted`), never in a migration's copy window (`baseline`), when the rule is
        the runner's to set aside and put back. The bind or remake and the periodic check both ask this."""
        labels = ((self._kube.get_namespace(namespace) or {}).get("metadata") or {}).get(
            "labels"
        ) or {}
        return labels.get(ENFORCE_LABEL) == "restricted"

    def _replace_egress(self, existing: dict, wanted: dict, refused: str) -> None:
        """Replace a box's `agent-egress` that differs from the current configuration's, at the version read.
        The caller has checked it's the operator's to replace (`_egress_is_ours`). Logs names and outcomes
        only."""
        namespace = wanted["metadata"]["namespace"]
        version = (existing.get("metadata") or {}).get("resourceVersion")
        if not isinstance(version, str) or not version:
            raise ProvisionFailed(refused)
        body = copy.deepcopy(wanted)
        body["metadata"]["resourceVersion"] = version
        try:
            self._cluster(refused, self._kube.replace, body, version)
        except Refused as error:
            logger.error(
                "Box operator ALERT: the cluster refused bringing a box's agent-egress up to date (%s): namespace=%s",
                error.status or "refused",
                namespace,
            )
            raise ProvisionFailed(refused) from None
        logger.info("Box agent-egress brought up to date: namespace=%s", namespace)

    def refresh_egress(self) -> int:
        """Every EGRESS_RECHECK_S: each live box's `agent-egress`, compared with the current configuration's and
        replaced where it differs, so a box woken after a change runs with today's rule. A box in a migration's
        copy window, or with no rule (set aside, or a pool box), is left alone. Returns how many were replaced;
        never stops a claim."""
        now = self._clock()
        if self._egress_checked is not None and now - self._egress_checked < EGRESS_RECHECK_S:
            return 0
        self._egress_checked = now
        try:
            boxes, _ = self._kube.box_map()
            live = sorted(set(live_boxes(boxes, self._removals()).values()))
        except Exception as error:
            logger.warning("Box map not read for the egress check (%s).", type(error).__name__)
            return 0
        replaced = 0
        for namespace in live:
            try:
                existing = self._kube.get_policy(namespace, AGENT_EGRESS)
                if existing is None:
                    continue
                wanted = egress_for_box(
                    egress_policy(namespace, self._config),
                    self._kube.get_box(namespace),
                    self._config,
                )
                if existing.get("spec") == wanted["spec"]:
                    continue
                if not self._egress_is_ours(namespace):
                    continue
                self._replace_egress(existing, wanted, "policy_refused")
                replaced += 1
            except (ProvisionFailed, HTTPError, URLError, OSError, ValueError) as error:
                logger.warning(
                    "Box agent-egress not checked (%s): namespace=%s",
                    type(error).__name__,
                    namespace,
                )
        return replaced

    def rollout_once(self) -> None:
        """Every ROLLOUT_RECHECK_S: one update pass over the live boxes (`box_image_rollout.rollout_pass`), moving
        asleep boxes to the configured image. Its progress is kept between passes, and anything it raises is logged by
        type and never stops a claim."""
        if self._rollout_kube is None:
            return
        now = self._clock()
        if self._rollout.backlog:
            self._drain(now)
            return
        every = CRITICAL_RECHECK_S if self._rollout.critical_left else ROLLOUT_RECHECK_S
        if self._rollout_checked is not None and now - self._rollout_checked < every:
            # Core may hold a wake, or know of a critical target, that this operator doesn't (its history lost): it's
            # asked every few seconds whatever this operator remembers.
            if self._asked_at is None or now - self._asked_at >= CRITICAL_RECHECK_S:
                self._ask_core(now, always=True)
                self._save_rollout(now)
            return
        self._rollout_checked = now
        rollout = self._config.rollout
        try:
            if not self._rollout_loaded or self._rollout_held:
                self._load_rollout(now)
            if self._rollout_held:
                self._rollout_summary = None
                return  # unreadable progress: nothing moves until someone clears it
            if rollout.ignored and not self._ignored_said:
                self._ignored_said = True
                logger.warning(
                    "Box image update: rollout.%s ignored: there are no canary boxes now, and every box moves at its"
                    " next quiet moment. Remove it from the configuration.",
                    " and rollout.".join(rollout.ignored),
                )
            boxes, _ = self._kube.box_map()
            live = sorted(set(live_boxes(boxes, self._removals()).values()))
            self._read_press_held()
            settings = self._settings()
            health = self._health if self._health_for == self._config.image else None
            self._rollout = rollout_pass(
                self._rollout_kube, live, settings, self._rollout, now, health
            )
            self._rollout_summary = rollout_summary(self._rollout, rollout.paused)
            self._ask_core(now)
        except Exception as error:
            # The last good pass's summary and movable boxes stand: Core is never told an empty list for a pass that
            # didn't run.
            self._rollout_failed_passes += 1
            logger.warning(
                "Box image update pass not run (%s); %d in a row.",
                type(error).__name__,
                self._rollout_failed_passes,
            )
            if self._rollout_failed_passes == ROLLOUT_FAILED_PASSES_ALERT:
                logger.error(
                    "Box operator ALERT: the box image update pass keeps failing: %d passes in a row (%s)",
                    self._rollout_failed_passes,
                    type(error).__name__,
                )
        else:
            if self._rollout_failed_passes >= ROLLOUT_FAILED_PASSES_ALERT:
                logger.warning(
                    "Box image update pass runs again after %d failed passes.",
                    self._rollout_failed_passes,
                )
            self._rollout_failed_passes = 0
        self._save_rollout(now)

    def _settings(self) -> RolloutSettings:
        """The update pass's settings from the configuration. Each box's image before its move is saved before the
        pass's first move write (`before_moves`)."""
        rollout = self._config.rollout
        return RolloutSettings(
            image=self._config.image,
            allowed=self._config.allowed_images,
            paused=rollout.paused,
            ready_within_s=rollout.ready_within_s,
            urgency=rollout.urgency,
            soak_s=rollout.soak_s,
            stop_after_failures=rollout.stop_after_failures,
            stop_failure_share=rollout.stop_failure_share,
            resume=rollout.resume,
            max_moves_per_pass=rollout.max_moves_per_pass,
            before_moves=lambda state: self._save_rollout(self._clock(), state),
        )

    def _drain(self, now: float) -> None:
        """The next chunk of critical boxes the last pass left. Never raises."""
        settings = self._settings()
        try:
            drain_backlog(self._rollout_kube, self._rollout, settings, now)  # type: ignore[arg-type]
        except Exception as error:
            logger.warning("Box image update chunk not moved (%s).", type(error).__name__)
            self._rollout.backlog = []
        self._save_rollout(now)

    def _ask_core(self, now: float, always: bool = False) -> None:
        """Asks Core about the boxes whose wake the pass is checking (`Rollout.ask`), for the next pass. Never raises:
        without an answer the pass goes on readiness and the soak alone."""
        if self._rollout_held:
            return  # unreadable progress: nothing moves, nothing asked, until someone clears it
        short = short_digest(self._config.image)
        ask = sorted(self._rollout.ask)[:MAX_HEALTH_ASKED]
        generation = (self._config.image, self._rollout.generation)
        tell = self._generation_told != generation
        rollback = (
            self._rollback_report()
            if self._core_takes_rollback is not False and now >= self._rollback_refused_until
            else {}
        )
        if rollback and self._core_takes_rollback is None and not rollback.get("any"):
            rollback = {}  # nothing to say yet: ask first whether this Core takes it
        if (
            short is None
            or not (
                always
                or ask
                or tell
                or rollback.get("changed")
                or self._move_first_pending
                or self._rollout.critical_left
            )
            or now < self._health_refused_until
        ):
            return
        self._asked_at = now
        report: dict[str, Any] = {
            "image": short,
            "check": ask,
            "generation": self._rollout.generation,
            "urgency": self._config.rollout.urgency,
            **{k: v for k, v in rollback.items() if k not in ("changed", "key", "any")},
        }
        try:
            try:
                answer = self._core.rollout_health(report)
            except HTTPError as error:
                if error.code != 422 or not rollback:
                    raise
                # A Core from before the rollback's fields: asked again without them, and they aren't sent for an
                # hour (stuck boxes still go back; Core neither holds their wakes nor clears their errors).
                self._core_takes_rollback = False
                self._rollback_refused_until = now + INVENTORY_RETRY_S
                logger.info(
                    "Core doesn't take the rollback's fields; asking without them for an hour."
                )
                rollback = {}
                report = {
                    k: v
                    for k, v in report.items()
                    if k in ("image", "check", "generation", "urgency")
                }
                answer = self._core.rollout_health(report)
        except HTTPError as error:
            if error.code in (404, 405):
                self._health_refused_until = now + INVENTORY_RETRY_S
                logger.info(
                    "Core doesn't say how boxes are doing; the update pass goes on readiness alone for an hour."
                )
                return
            logger.warning("Box health not read from Core (HTTP %s).", error.code)
            return
        except Exception as error:
            logger.warning("Box health not read from Core (%s).", type(error).__name__)
            return
        asked = frozenset(ask)
        if (
            not isinstance(answer, dict)
            or answer.get("image") != short
            or not isinstance(answer.get("healthy"), list)
            or not isinstance(answer.get("not_healthy"), list)
        ):
            logger.warning("Box health from Core not understood; not used.")
            return
        # A Core that takes the automatic rollback's fields says so; they're sent from the next question on.
        self._core_takes_rollback = answer.get("rollback") is True
        if rollback:
            self._rollback_told |= frozenset(report.get("rolled_back", []))
            self._rollback_failed_told |= frozenset(report.get("rollback_failed", []))
            self._rollback_said = rollback["key"]
        first = answer.get("move_first")
        held = [ns for ns in first if isinstance(ns, str)] if isinstance(first, list) else []
        self._move_first_pending = bool(held)
        if held and self._rollout_kube is not None:
            move_first(
                self._rollout_kube,
                self._rollout,
                self._settings(),
                held[:MAX_HEALTH_ASKED],
                now,
            )
        kept = answer.get("generation")
        if isinstance(kept, int) and not isinstance(kept, bool) and kept > self._rollout.generation:
            # Core kept a later count for this target (this operator lost its own): carry on from it.
            self._rollout.generation = kept
            generation = (self._config.image, kept)
        if kept == self._rollout.generation:
            self._generation_told = generation
        ran_before = answer.get("ran_before")
        self._health_for = self._config.image
        self._health = Health(
            asked=asked,
            healthy=asked & {ns for ns in answer["healthy"] if isinstance(ns, str)},
            not_healthy=asked & {ns for ns in answer["not_healthy"] if isinstance(ns, str)},
            at=now,
            ran_before=asked & {ns for ns in ran_before if isinstance(ns, str)}
            if isinstance(ran_before, list)
            else frozenset(),
            says_ran_before=isinstance(ran_before, list),
            never_ran=asked & {ns for ns in answer["never_ran"] if isinstance(ns, str)}
            if isinstance(answer.get("never_ran"), list)
            else frozenset(),
            owners={
                ns: owner
                for ns, owner in (answer.get("owners") or {}).items()
                if ns in asked and isinstance(owner, str)
            }
            if isinstance(answer.get("owners"), dict)
            else {},
            no_room=asked & {ns for ns in answer["no_room"] if isinstance(ns, str)}
            if isinstance(answer.get("no_room"), list)
            else frozenset(),
            says_no_room=isinstance(answer.get("no_room"), list),
        )

    def _rollback_report(self) -> dict[str, Any]:
        """The automatic rollback's fields for Core's health question: the stuck boxes (each question, so Core holds
        their wakes and sleeps one still awake), the boxes moved back and those whose rollback failed (once each),
        the boxes left for a person (each question: Core clears a warning once its box is no longer listed), and
        the capacity pause. `changed`: something Core hasn't heard yet. `key`: what it will have heard."""
        state = self._rollout
        if self._rollback_target != state.image:
            self._rollback_target = state.image
            self._rollback_told = frozenset()
            self._rollback_failed_told = frozenset()
            self._rollback_said = None
        rolled_back = sorted(state.rolled_back - self._rollback_told)[:MAX_HEALTH_ASKED]
        failed = sorted(state.rollback_failed - self._rollback_failed_told)[:MAX_HEALTH_ASKED]
        stuck = sorted(state.stuck)[:MAX_HEALTH_ASKED]
        left = sorted(state.left_for_a_person)[:MAX_HEALTH_ASKED]
        key = (tuple(stuck), tuple(left), bool(state.capacity))
        any_to_say = bool(
            stuck or left or state.capacity or state.rolled_back or state.rollback_failed
        )
        return {
            "any": any_to_say,
            "stuck": stuck,
            "rolled_back": rolled_back,
            "rollback_failed": failed,
            "left_for_a_person": left,
            "capacity_pause": bool(state.capacity),
            "changed": bool(rolled_back or failed or key != self._rollback_said),
            "key": key,
        }

    def _read_press_held(self) -> None:
        """The boxes a press moved back, as saved (an administrator may have cleared some), for the current target
        only: a list saved for another target is stale and dropped. A read that fails keeps what's held."""
        try:
            text = self._kube.rollout_press_held()
        except Exception as error:
            logger.warning("Boxes held off the update target not read (%s).", type(error).__name__)
            return
        if text is None:
            if getattr(self, "_press_held_saved", None) is not None:
                self._rollout.press_held = set()  # cleared by an administrator
                self._press_held_saved = None
            return
        try:
            raw = json.loads(text)
            image, namespaces = raw["image"], raw["namespaces"]
            if not isinstance(image, str) or not isinstance(namespaces, list):
                raise ValueError
            held = {
                ns
                for ns in namespaces
                if isinstance(ns, str) and KNOWN_BOX_NAMESPACE_RE.fullmatch(ns)
            }
        except (ValueError, KeyError, TypeError):
            logger.warning("Boxes held off the update target can't be read; keeping what's held.")
            return
        if image == self._config.image:  # saved for another target: stale, and dropped
            self._rollout.press_held = held

    def _press_held_text(self) -> str | None:
        if not self._rollout.press_held:
            return None
        return json.dumps(
            {"image": self._rollout.image, "namespaces": sorted(self._rollout.press_held)},
            sort_keys=True,
            separators=(",", ":"),
        )

    def _load_rollout(self, now: float) -> None:
        """The progress a previous operator saved, read at the first pass. Progress that can't be read fails closed:
        the rollout is held, with an ALERT, and the saved progress is never overwritten, so it stays held across
        restarts too, until someone fixes or deletes `box-rollout` (read again each pass meanwhile)."""
        text, version = self._kube.rollout_state()
        self._rollout_version = version
        self._rollout_loaded = True
        was_held = self._rollout_held
        if text is None:
            self._rollout_held = False
            if was_held:
                logger.warning("Box image update progress cleared; the rollout starts again.")
                self._rollout = Rollout()
            # Nothing saved: a `rollout.resume` word already in the configuration has nothing to lift.
            self._rollout.resumed = self._config.rollout.resume
            return
        try:
            loaded = rollout_from_json(text, now, self._wall())
        except ValueError as error:
            if not was_held:
                logger.error(
                    "Box operator ALERT: the box image update progress (%s) can't be read (%s); the rollout is"
                    " held until it's fixed or deleted.",
                    ROLLOUT_CONFIGMAP,
                    error,
                )
            self._rollout_held = True
            return
        self._load_progress(loaded, now)
        self._rollout = loaded
        self._rollout_held = False
        self._rollout_saved = text
        logger.info(
            "Box image update progress read back: %d box(es) moved%s",
            len(self._rollout.moved),
            ", stopped" if self._rollout.stopped else "",
        )

    def _load_progress(self, state: Rollout, now: float) -> None:
        """The rest of the progress (`ROLLOUT_PROGRESS_KEY`) onto `state`, when it's there, readable and for its
        target. Without it (saved by an operator from before, say), the counts start from nothing, and a `rollout.resume` word already in the configuration counts as acted on."""
        try:
            text = self._kube.rollout_progress()
            if text is not None:
                progress_from_json(text, state, now, self._wall())
                return
        except Exception as error:
            logger.warning(
                "Box image update progress beside the moves not used (%s); the counts start again.",
                error if isinstance(error, ValueError) else type(error).__name__,
            )
        state.resumed = self._config.rollout.resume

    def _save_rollout(self, now: float, state: Rollout | None = None) -> None:
        """Writes the progress when this pass changed it (an age moving on alone isn't a change). Never raises: an
        unsaved pass is saved by the next one."""
        if not self._rollout_loaded or self._rollout_held:
            return  # held: the unreadable progress stays for someone to look at
        state = self._rollout if state is None else state
        moved = {
            ns: (m.stage, m.ready, m.woke_at is not None, m.came_ready)
            for ns, m in state.moved.items()
        }
        checks = {ns: (c.was_ready, c.ready_since is not None) for ns, c in state.checks.items()}
        shape = json.dumps(
            [
                state.image,
                state.stopped,
                sorted(moved.items()),
                state.stop_reason,
                state.resumed,
                state.generation,
                state.held,
                state.urgency,
                state.history,
                state.checked,
                state.failures,
                sorted(state.failed),
                sorted(state.uncounted),
                sorted(state.counted_owners),
                sorted(state.counted),
                sorted(state.proven),
                sorted(state.seen_well),
                sorted(state.press_held),
                sorted(state.pressed),
                state.movable_refused_since is None,
                state.movable_refused_alerted,
                sorted(checks.items()),
                sorted(state.previous.items()),
                sorted(state.ready_on_target),
                sorted(state.stuck),
                sorted(state.rolled_back),
                sorted((ns, at is None) for ns, at in state.rollback_watch.items()),
                sorted(state.rollback_failed),
                sorted(state.left_for_a_person),
                sorted(state.capacity),
                sorted(state.said),
            ]
        )
        if shape == getattr(self, "_rollout_shape", None):
            return
        if len(state.failed) > MAX_PROGRESS_FAILED:
            logger.warning(
                "Box image update: %d boxes failed, more than the %d saved; after a restart the rest may count again.",
                len(state.failed),
                MAX_PROGRESS_FAILED,
            )
        held = self._press_held_text()
        text, progress = saved_texts(
            state,
            now,
            self._wall(),
            len(held or ""),
            progress=now >= self._progress_refused_until,
        )
        try:
            try:
                self._rollout_version = self._kube.write_rollout_state(
                    text, self._rollout_version, progress, held
                )
            except HTTPError as error:
                if progress is None or error.code not in (403, 422):
                    raise
                # An admission policy that takes `state` alone: saved without the rest, as an operator from before.
                self._progress_refused_until = now + PROGRESS_REFUSED_RETRY_S
                logger.warning(
                    "The cluster refused the box image update progress beside the moves (HTTP %s); saving the moves"
                    " alone for an hour.",
                    error.code,
                )
                self._rollout_version = self._kube.write_rollout_state(
                    text, self._rollout_version, None, held
                )
            self._press_held_saved = held
            self._rollout_saved = text
            self._rollout_shape = shape
        except BoxMapConflict:
            # Written meanwhile (two operators for a moment): read it again at the next pass.
            self._rollout_loaded = False
            logger.warning("Box image update progress changed meanwhile; reading it again.")
        except Exception as error:
            logger.warning("Box image update progress not saved (%s).", type(error).__name__)

    # ---- retired boxes (`box-removals`) ----

    def _removals(self) -> dict[str, str]:
        """`box-removals`: namespace -> machine id. A list not made yet (404) is empty: nothing is retired. Any other
        error is raised, so nothing is made or counted on a list that couldn't be read."""
        try:
            removals, _ = self._kube.read_list(REMOVALS_SECRET)
        except HTTPError as error:
            if error.code == 404:
                return {}
            raise
        return removals

    def _refuse_retired(self, namespace: str) -> None:
        """No box is ever made, adopted or bound under a retired namespace, whatever Core asked."""
        if namespace in self._cluster("object_refused", self._removals):
            logger.error(
                "Box operator ALERT: asked to make a box under a retired namespace: %s", namespace
            )
            raise ProvisionFailed("name_refused")

    def removal_once(self) -> None:
        """One step of the removal this operator holds, or a new one claimed from Core. Never raises: the provision
        loop goes on whatever happens here.

        - A new claim's namespace is checked on the cluster first: if it exists, its `machine-id` annotation must be
          the claimed machine, or it's never listed (an alert). Then it's added to `box-removals` (add-only), which
          stops every reader of the box map, and lets the remover delete it.
        - Once the namespace is gone and no persistent volume names it, the removal is confirmed to Core with the
          claim's token, however long that took (Core accepts the newest token after its lease lapses).
        - A removal that hasn't moved on for `REMOVAL_STALL_S` (the namespace still there, or the same volumes left)
          is let go with an alert naming what's left, and the next pass claims again: Core offers the others first.
        - After a restart the token is lost; Core offers the removal again once its lease lapses, and every step here
          is safe to repeat."""
        try:
            if self._removal is None:
                claim = self._core.removal_claim()
                if claim is None:
                    return
                held = self._checked_removal(claim)
                if held is None:
                    return
                self._removal = held
            held = self._removal
            if not held["listed"]:
                self._add_to_list(REMOVALS_SECRET, held["namespace"], held["machine_id"])
                held["listed"] = True
                logger.info("Box %s retired: listed for removal.", held["namespace"])
            if self._kube.get_namespace(held["namespace"]) is not None:
                # The remover deletes it; looked at again next pass.
                self._removal_waits(held, "the namespace is still there")
                return
            left = self._kube.volumes_left(held["namespace"])
            if left:
                self._removal_waits(
                    held, "persistent volumes still name it: " + ", ".join(sorted(left))
                )
                return
            if self._core.removal_gone(held["machine_id"], held["claim_token"]):
                logger.info("Box %s removed: told Core.", held["namespace"])
            else:
                logger.error(
                    "Box operator ALERT: Core refused the removal of %s as gone.", held["namespace"]
                )
            self._removal = None
        except Exception as error:  # one removal's trouble never stops making boxes
            logger.warning("Removal not taken further this pass (%s).", type(error).__name__)

    def _removal_waits(self, held: dict[str, Any], reason: str) -> None:
        """The held removal is waiting on the cluster for `reason`. A change in what it waits on is progress; the
        same wait for `REMOVAL_STALL_S` lets it go, with an alert."""
        now = self._clock()
        if held.get("waiting_on") != reason:
            held["waiting_on"], held["since"] = reason, now
            logger.warning("Box %s: removal waiting: %s.", held["namespace"], reason)
            return
        if now - held["since"] < REMOVAL_STALL_S:
            return
        logger.error("Box operator ALERT: removal of %s stuck: %s", held["namespace"], reason)
        logger.warning(
            "Box operator: let go of the removal of %s after %d minutes without progress; claiming again.",
            held["namespace"],
            int((now - held["since"]) // 60),
        )
        self._removal = None

    def _checked_removal(self, claim: dict) -> dict[str, Any] | None:
        machine_id, namespace, token = (
            claim.get("machine_id"),
            claim.get("namespace"),
            claim.get("claim_token"),
        )
        try:
            machine_id = str(UUID(str(machine_id)))
        except ValueError:
            machine_id = None
        if (
            machine_id is None
            or not isinstance(namespace, str)
            or not BOX_NAMESPACE_RE.fullmatch(namespace)
            or not isinstance(token, str)
            or not CLAIM_TOKEN_RE.fullmatch(token)
        ):
            logger.error(
                "Box operator ALERT: a removal claim from Core is out of form; not acted on."
            )
            return None
        existing = self._kube.get_namespace(namespace)
        if existing is not None:
            annotations = (existing.get("metadata") or {}).get("annotations") or {}
            if annotations.get(MACHINE_ANNOTATION) != machine_id:
                logger.error(
                    "Box operator ALERT: removal of %s refused: the namespace belongs to another machine.",
                    namespace,
                )
                return None
        return {
            "machine_id": machine_id,
            "namespace": namespace,
            "claim_token": token,
            "listed": False,
        }

    def _add_to_box_map(self, machine_id: str, namespace: str) -> None:
        for _ in range(BOX_MAP_TRIES):
            boxes, version = self._cluster("box_map_failed", self._kube.box_map)
            updated = with_box(boxes, machine_id, namespace, self._config.ceiling, self._removals())
            if updated is None:
                return
            old = boxes.get(machine_id)
            if (
                old is not None
                and self._cluster("box_map_failed", self._kube.get_namespace, old) is not None
            ):
                # Retired, but not yet removed: the machine stays on its old box until the remover has finished.
                logger.warning(
                    "Box operator: machine %s isn't re-mapped yet: its retired box %s still exists.",
                    machine_id,
                    old,
                )
                raise ProvisionFailed("box_map_failed")
            try:
                self._cluster("box_map_failed", self._kube.write_box_map, updated, version)
                if old is not None:
                    logger.info(
                        "Box operator: machine %s re-mapped from its removed box %s to %s (a migration retry).",
                        machine_id,
                        old,
                        namespace,
                    )
                return
            except BoxMapConflict:
                continue
        raise ProvisionFailed("box_map_failed")
