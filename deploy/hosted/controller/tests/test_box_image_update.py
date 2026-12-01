"""The operator's image update on a box's StatefulSet: only images change, only to a digest."""

from __future__ import annotations

import copy

import pytest

from switch_hosted_controller.box_image_update import BoxImageKubeApi, image_patch

OLD = "registry.example/hosted-agents-box@sha256:" + "a" * 64
NEW = "registry.example/hosted-agents-box@sha256:" + "9" * 64
NS = "agents-box-k1-0000000000000023"


def _sts(inits: bool = True) -> dict:
    spec = {
        "serviceAccountName": "box",
        "containers": [
            {
                "name": "controller",
                "image": OLD,
                "args": ["--x"],
                "env": [{"name": "A", "value": "1"}],
            },
            {"name": "agents", "image": OLD, "resources": {"limits": {"memory": "4Gi"}}},
        ],
    }
    if inits:
        spec["initContainers"] = [{"name": "starter", "image": OLD, "command": ["/start"]}]
    return {
        "metadata": {"name": "box", "resourceVersion": "7"},
        "spec": {"replicas": 1, "template": {"spec": spec}},
    }


def test_the_patch_swaps_only_images() -> None:
    sts = _sts()
    before = copy.deepcopy(sts)
    patch = image_patch(sts, NEW)
    assert sts == before
    spec = patch["spec"]["template"]["spec"]
    assert (
        set(patch) == {"spec", "metadata"}
        and patch["metadata"] == {"resourceVersion": "7"}
        and set(patch["spec"]) == {"template"}
        and set(spec) == {"containers", "initContainers"}
    )
    for key in ("containers", "initContainers"):
        old = before["spec"]["template"]["spec"][key]
        assert [c["image"] for c in spec[key]] == [NEW] * len(old)
        assert [{k: v for k, v in c.items() if k != "image"} for c in spec[key]] == [
            {k: v for k, v in c.items() if k != "image"} for c in old
        ]


def test_no_init_containers_none_in_the_patch() -> None:
    assert "initContainers" not in image_patch(_sts(inits=False), NEW)["spec"]["template"]["spec"]


@pytest.mark.parametrize(
    "image",
    [
        "registry.example/hosted-agents-box:latest",
        "registry.example/hosted-agents-box@sha256:abc",
        NEW.upper(),
        NEW + "\n",
        "",
    ],
)
def test_an_image_not_pinned_by_digest_is_refused(image: str) -> None:
    with pytest.raises(ValueError):
        image_patch(_sts(), image)


def test_update_reads_then_patches_the_box() -> None:
    calls: list[tuple] = []

    def call(method, path, body=None):
        calls.append((method, path, body))
        return _sts() if method == "GET" else {"ok": True}

    BoxImageKubeApi(call).update_image(NS, NEW)
    path = f"/apis/apps/v1/namespaces/{NS}/statefulsets/box"
    assert [(m, p) for m, p, _ in calls] == [("GET", path), ("PATCH", path)]
    assert calls[1][2] == image_patch(_sts(), NEW)


@pytest.mark.parametrize("namespace", ["switch-hosted", "kube-system", "default", NS + "/x", ""])
def test_update_outside_a_box_namespace_is_refused_before_any_call(namespace: str) -> None:
    def call(*_args, **_kwargs):
        raise AssertionError("no call expected")

    with pytest.raises(ValueError):
        BoxImageKubeApi(call).update_image(namespace, NEW)


def test_a_tag_is_refused_before_the_patch() -> None:
    calls: list[str] = []

    def call(method, path, body=None):
        calls.append(method)
        return _sts()

    with pytest.raises(ValueError):
        BoxImageKubeApi(call).update_image(NS, "registry.example/hosted-agents-box:latest")
    assert calls == ["GET"]
