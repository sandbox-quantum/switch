"""Moving a box to another image: the one change the box operator may make to
a box's StatefulSet once it exists.

`image_patch` builds a JSON merge patch that sets every container's and init
container's `image` to the new digest and changes nothing else: a merge patch
replaces a list whole, so each container goes back exactly as it was read,
with only its image swapped. Nothing but the operator writes a box's
containers, and only here, so the read and the write can't cross. The
cluster's admission policy is expected to let this account change only those
images, only to a digest listed in the policy itself, and to refuse any other
difference between the old and the new object.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError

from .box_listing import BoxLister, OpenList, open_from_call
from .box_names import KNOWN_BOX_NAMESPACE_RE

BOX = "box"
DIGEST_RE = re.compile(r"^[a-z0-9.\-/:]+@sha256:[0-9a-f]{64}$")


class BoxChanged(Exception):
    """The box's StatefulSet changed since it was read (a wake scaled it up):
    the patch was refused (409) and nothing changed."""


def image_patch(sts: dict[str, Any], image: str) -> dict[str, Any]:
    """The merge patch moving a box's StatefulSet to `image`, or ValueError for
    an image that isn't pinned by digest. It carries the `resourceVersion` it
    was built from, so the API server refuses it (409) if the StatefulSet
    changed since: a wake between the read and the write is never raced."""
    if not DIGEST_RE.fullmatch(image):
        raise ValueError("a box image is pinned by digest")
    template = sts["spec"]["template"]["spec"]
    containers = []
    for container in template.get("containers") or []:
        moved = copy.deepcopy(container)
        moved["image"] = image
        containers.append(moved)
    spec: dict[str, Any] = {"containers": containers}
    if template.get("initContainers"):
        inits = []
        for container in template["initContainers"]:
            moved = copy.deepcopy(container)
            moved["image"] = image
            inits.append(moved)
        spec["initContainers"] = inits
    patch: dict[str, Any] = {"spec": {"template": {"spec": spec}}}
    version = (sts.get("metadata") or {}).get("resourceVersion")
    if not isinstance(version, str) or not version:
        # Never an unconditional write: without the version read, a wake in
        # between couldn't be refused.
        raise ValueError("the box's StatefulSet was read without a resourceVersion")
    patch["metadata"] = {"resourceVersion": version}
    return patch


class BoxImageKubeApi:
    """The operator's one write on an existing box's StatefulSet: its image."""

    def __init__(
        self,
        call: Callable[..., Any],
        open_list: OpenList | None = None,
        every_s: float = 0.0,
        stale_s: float = 0.0,
        background: bool = False,
    ):
        self._call = call
        # By default a fresh LIST each pass, in line, and none while it backs off (the pass waits). The operator lists
        # in the background (`box_operator_main`), so a long LIST never holds up its claims.
        self._lister = BoxLister(
            open_list if open_list is not None else open_from_call(call),
            every_s=every_s,
            stale_s=stale_s,
            background=background,
        )

    def statefulsets(self) -> dict[str, Any] | None:
        """Every box's StatefulSet by namespace (slimmed: replicas, ready and images), in one LIST; None while the
        cluster doesn't grant it, and the update pass reads box by box. Raises `ListUnavailable` while the LIST
        backs off after a failure: the pass waits for the next."""
        return self._lister.read()

    def statefulset(self, namespace: str) -> dict[str, Any] | None:
        """The box's StatefulSet, or None when there's none."""
        if not KNOWN_BOX_NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a box namespace")
        try:
            found: dict[str, Any] = self._call("GET", self._path(namespace))
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        return found

    def update_image(
        self, namespace: str, image: str, sts: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Move the box to `image`, from `sts` as read (read now if not given):
        BoxChanged if it changed since."""
        if not KNOWN_BOX_NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a box namespace")
        path = self._path(namespace)
        if sts is None:
            sts = self._call("GET", path)
        try:
            patched: dict[str, Any] = self._call("PATCH", path, image_patch(sts, image))
        except HTTPError as error:
            if error.code == 409:
                raise BoxChanged() from None
            raise
        return patched

    @staticmethod
    def _path(namespace: str) -> str:
        return f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{BOX}"
