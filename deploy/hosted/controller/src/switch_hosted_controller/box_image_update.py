"""Moving a box to another image: the one change the box operator may make to
a box's StatefulSet once it exists.

`image_patch` builds a JSON merge patch that sets every container's and init
container's `image` to the new digest and changes nothing else: a merge patch
replaces a list whole, so each container goes back exactly as it was read,
with only its image swapped. Nothing but the operator writes a box's
containers, and only here, so the read and the write can't cross. Napoleon's
admission fence lets this account change only those images, only to a digest
listed in the policy itself, and refuses any other difference between the old
and the new object.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any

from .box_names import KNOWN_BOX_NAMESPACE_RE

BOX = "box"
DIGEST_RE = re.compile(r"^[a-z0-9.\-/:]+@sha256:[0-9a-f]{64}$")


def image_patch(sts: dict[str, Any], image: str) -> dict[str, Any]:
    """The merge patch moving a box's StatefulSet to `image`, or ValueError for
    an image that isn't pinned by digest."""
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
    return {"spec": {"template": {"spec": spec}}}


class BoxImageKubeApi:
    """The operator's one write on an existing box's StatefulSet: its image."""

    def __init__(self, call: Callable[..., Any]):
        self._call = call

    def update_image(self, namespace: str, image: str) -> dict[str, Any]:
        if not KNOWN_BOX_NAMESPACE_RE.fullmatch(namespace):
            raise ValueError("not a box namespace")
        path = f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{BOX}"
        sts = self._call("GET", path)
        return self._call("PATCH", path, image_patch(sts, image))
