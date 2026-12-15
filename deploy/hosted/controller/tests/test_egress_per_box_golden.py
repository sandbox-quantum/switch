"""The default `per-box` layout writes exactly what the generator wrote before the layouts existed: the same files,
the same `squid-passwd`, the same logins, the same calls in the same order, the same log lines.

`fixtures/egress-per-box-golden.json` is that generator's output for the scenario below, made by running this file
against the commit before the layouts (only the scenario's own names, which both have):

    PYTHONPATH=<that commit>/deploy/hosted/controller/src uv run python tests/test_egress_per_box_golden.py

Files, passwords and hashes are kept as digests, so the fixture is small and holds nothing that looks like a
credential. The fake
cluster here has no login shards at all: a call to one would fail the test."""

import hashlib
import json
import logging
import sys
from dataclasses import replace
from itertools import count
from pathlib import Path
from urllib.error import HTTPError

from switch_hosted_controller import egress_lists
from switch_hosted_controller.egress_lists import (
    GATE_NAMESPACE,
    BoxEgress,
    parse_host_rules,
    reconcile_once,
)

FIXTURE = Path(__file__).parent / "fixtures" / "egress-per-box-golden.json"
PROXY = "squid.egress-proxy.svc:3128"
RULES = json.dumps(
    {
        "_host_rules": [
            ["blocked.example", "threat"],
            [".ads.example", "ads"],
            ["github.com", "watched"],
            ["203.0.113.0/24", "threat"],
        ],
        "_host_policy": {"threat": "halt", "ads": "block", "watched": "watch"},
    }
)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Kube:
    """The calls `reconcile_once` made before the layouts, and no others."""

    def __init__(self, namespaces: list[str], flaky: set[str]):
        self.logins: dict[str, dict[str, str]] = {ns: {} for ns in namespaces}
        self.flaky = flaky
        self.files: dict[str, str] = {"gone.conf": "old", "gone.list": "old"}
        self.passwd_text = ""
        self.calls: list[list] = []

    def login(self, namespace):
        self.calls.append(["login", namespace])
        if namespace in self.flaky:
            raise HTTPError("u", 500, "x", {}, None)  # type: ignore[arg-type]
        return dict(self.logins[namespace]) if namespace in self.logins else None

    def set_login(self, namespace, values):
        self.calls.append(["set_login", namespace, sorted(values)])
        self.logins[namespace] = dict(values)

    def boxes_files(self):
        self.calls.append(["boxes_files"])
        return dict(self.files)

    def patch_boxes_files(self, changes):
        self.calls.append(
            [
                "patch_boxes_files",
                sorted(changes),
                sorted(k for k, v in changes.items() if v is None),
            ]
        )
        for key, value in changes.items():
            if value is None:
                self.files.pop(key, None)
            else:
                self.files[key] = value

    def passwd(self):
        self.calls.append(["passwd"])
        return self.passwd_text

    def set_passwd(self, text):
        self.calls.append(["set_passwd", _digest(text)])
        self.passwd_text = text


def _boxes(open_web: bool, flagged: bool) -> list[BoxEgress]:
    boxes = [
        BoxEgress("agents-user-k1-a", ()),
        BoxEgress("agents-user-k1-b", (), split=True),
        BoxEgress("agents-user-k1-c", ("github",), split=True),
        BoxEgress("agents-user-k1-d", ("github", "github-downloads", "python"), split=True),
        BoxEgress("agents-user-k1-e", ("python",)),
        BoxEgress("agents-user-k1-f", ("github",), ("example.org", "pkg.example.net"), split=True),
        BoxEgress("agents-user-k1-g", (), ("pkg.example.net",)),
        BoxEgress("agents-box-k1-0000000000000021", ("github",), split=True),
        BoxEgress("agents-box-k1-0000000000000022", ("github",), ("example.org",), split=True),
    ]
    boxes = [replace(b, open_web=open_web, flagged_providers=flagged) for b in boxes]
    return [*boxes, BoxEgress(GATE_NAMESPACE, (), fixed_hosts=("gate.example.org",))]


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(f"{record.levelname} {record.getMessage()}")


def scenario() -> dict:
    """Three passes for each open web and flagged providers setting: new boxes, then nothing changed, then a box
    gone, a box new, a box unsplit, a box whose login can't be read and a box whose login Secret is missing."""
    rules = parse_host_rules(RULES)
    lines = _Lines()
    log = logging.getLogger(egress_lists.__name__)
    log.addHandler(lines)
    level = log.level
    log.setLevel(logging.DEBUG)
    out = {}
    try:
        for open_web in (False, True):
            for flagged in (False, True):
                boxes = _boxes(open_web, flagged)
                later = [b for b in boxes if b.namespace != "agents-user-k1-a"]
                later = [
                    replace(b, split=False) if b.namespace == "agents-user-k1-b" else b
                    for b in later
                ]
                later += [
                    replace(boxes[0], namespace="agents-user-k1-new"),
                    replace(boxes[0], namespace="agents-user-k1-nosecret"),
                ]
                kube = Kube([b.namespace for b in boxes] + ["agents-user-k1-new"], set())
                n = count()
                passes = []
                for step, these in enumerate((boxes, boxes, later)):
                    kube.flaky = {"agents-user-k1-c"} if step == 2 else set()
                    kube.calls.clear()
                    lines.lines.clear()
                    result = reconcile_once(
                        kube,
                        these,
                        PROXY,
                        lambda: f"pw{next(n):040d}",
                        lambda: "abcdefghijklmnop",
                        rules=rules,
                    )
                    passes.append(
                        {
                            "result": [result.boxes, result.logins_made, result.skipped, result.files_changed,
                                       result.passwd_changed],
                            "calls": kube.calls[:],
                            "logs": lines.lines[:],
                            "files": {k: _digest(v) for k, v in sorted(kube.files.items())},
                            "passwd_users": [line.split(":", 1)[0] for line in kube.passwd_text.splitlines()],
                            "hash_lines_sha256": _digest(kube.passwd_text),
                            "logins": {
                                ns: {k: _digest(v) for k, v in sorted(values.items())}
                                for ns, values in sorted(kube.logins.items())
                            },
                        }
                    )  # fmt: skip
                out[f"open_web={open_web} flagged={flagged}"] = passes
    finally:
        log.removeHandler(lines)
        log.setLevel(level)
    return out


def test_the_per_box_layout_writes_exactly_what_it_did_before_the_layouts():
    want = json.loads(FIXTURE.read_text())
    got = json.loads(json.dumps(scenario()))
    for key in want:
        for step, (w, g) in enumerate(zip(want[key], got[key], strict=True)):
            for field in w:
                assert g[field] == w[field], (key, step, field)
    assert got == want


if __name__ == "__main__":
    print(f"generator: {egress_lists.__file__}", file=sys.stderr)
    FIXTURE.write_text(json.dumps(scenario(), indent=1, sort_keys=True) + "\n")
