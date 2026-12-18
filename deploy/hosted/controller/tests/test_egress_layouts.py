"""The egress layouts (chosen each pass from what squid says it reads): `shared` and `sharded` give every login the same allow and deny as
`per-box`, read the way squid reads it, change no login, and keep every object well under the API's limit at 20,000
boxes."""

import base64
import functools
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import replace
from itertools import count
from pathlib import Path
from urllib.error import HTTPError

import pytest
from test_egress_lists import PROXY, FakeCall, FakeKube

from switch_hosted_controller import egress_lists
from switch_hosted_controller.egress_lists import (
    BOXES_CONFIGMAP,
    GATE_NAMESPACE,
    OBJECT_LIMIT,
    PARTS,
    PASSWD_SECRET,
    PASSWD_SHARDS,
    SQUID_BOXES_DIR,
    SQUID_PASSWD_DIR,
    BoxEgress,
    EgressConfigError,
    EgressKubeApi,
    parse_host_rules,
    passwd_hashes,
    passwd_shard_secret,
    reconcile_once,
    sha512_crypt,
)

RULES = parse_host_rules(
    json.dumps(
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
)
GROUPED = ("shared", "sharded", "unsharding")


# ---- squid, as far as these files use it ----


class Squid:
    """What squid allows, read from the files squid would: `squid-boxes` at `/etc/squid/boxes`, and `squid-passwd`
    with every login shard at `/etc/squid/passwd`, their hash lines as one file. The includes follow the base
    configuration: every box file in name order, then every shard's rules. A name a rule uses that no acl defines, or
    a file it names that isn't there, fails here as it would stop squid."""

    def __init__(self, boxes: dict[str, str], passwd_dir: dict[str, str]):
        self.files = {f"{SQUID_BOXES_DIR}/{k}": v for k, v in boxes.items()}
        self.files |= {f"{SQUID_PASSWD_DIR}/{k}": v for k, v in passwd_dir.items()}
        self.users: set[str] = set()
        for name, text in passwd_dir.items():
            if name == "passwd" or name.startswith("passwd-"):
                self.users |= set(passwd_hashes(text))
        # name -> (kind, exact values, `.domain` suffixes, networks)
        self.acls: dict[str, list[tuple[str, frozenset[str], tuple[str, ...], list]]] = {
            "CONNECT": [("method", frozenset({"CONNECT"}), (), [])]
        }
        # (allow or deny, its acls, the only users it can match or None for any)
        self.access: list[tuple[str, list[tuple[bool, str]], frozenset[str] | None]] = []
        includes = [f"{SQUID_BOXES_DIR}/{k}" for k in sorted(boxes) if k.endswith(".conf")]
        includes += [f"{SQUID_PASSWD_DIR}/{k}" for k in sorted(passwd_dir) if k.endswith(".conf")]
        for path in includes:
            for line in self.files[path].splitlines():
                self._parse(line)

    def _values(self, words: list[str]) -> list[str]:
        out = []
        for word in words:
            if word.startswith('"'):
                text = self.files[word.strip('"')]
                assert text.strip(), f"an empty list: {word}"
                out += text.split()
            else:
                out.append(word)
        return out

    def _parse(self, line: str) -> None:
        words = line.split()
        if not words or words[0].startswith("#") or words[0] == "note":
            return
        if words[0] == "acl":
            name, kind, rest = words[1], words[2], words[3:]
            if rest[:1] == ["-n"]:
                rest = rest[1:]
            assert len(name) < 64, f"squid refuses an acl name this long: {name}"
            defs = self.acls.setdefault(name, [])
            assert all(k == kind for k, *_ in defs), f"acl {name} has two types"
            values = self._values(rest)
            wild = tuple(v for v in values if v.startswith("."))
            nets = [ipaddress.ip_network(v) for v in values] if kind == "dst" else []
            defs.append((kind, frozenset(values), wild, nets))
            return
        assert words[0] == "http_access" and words[1] in ("allow", "deny"), line
        terms = [(w.startswith("!"), w.lstrip("!")) for w in words[2:]]
        only = None
        for neg, name in terms:
            assert name in self.acls, f"an acl used before it's defined: {name}"
            defs = self.acls[name]
            if not neg and defs[0][0] == "proxy_auth" and not any("REQUIRED" in d[1] for d in defs):
                users = frozenset().union(*(d[1] for d in defs))
                only = users if only is None else only & users
        self.access.append((words[1], terms, only))

    def _match(self, name: str, user: str, host: str, method: str) -> bool:
        for kind, values, wild, nets in self.acls[name]:
            if kind == "method":
                if method in values:
                    return True
            elif kind == "proxy_auth":
                if user in self.users and ("REQUIRED" in values or user in values):
                    return True
            elif kind == "dstdomain":
                if host in values or any(f".{host}".endswith(v) for v in wild):
                    return True
            elif kind == "dst":
                address = _address(host)
                if address is not None and any(address in net for net in nets):
                    return True
        return False

    def allows(self, user: str, host: str, method: str) -> bool:
        for action, terms, only in self.access:
            if only is not None and user not in only:
                continue
            if all(neg != self._match(name, user, host, method) for neg, name in terms):
                return action == "allow"
        return False  # the base configuration's `http_access deny all`


@functools.cache
def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def squid_of(kube: FakeKube) -> Squid:
    passwd_dir = {"passwd": kube.passwd_text}
    for shard in kube.shards:
        passwd_dir |= shard or {}
    return Squid(kube.files, passwd_dir)


# ---- every kind of box ----


def every_kind_of_box(open_web: bool, flagged: bool) -> list[BoxEgress]:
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
        # Enough of one profile to put it in several shards.
        *(BoxEgress(f"agents-user-k1-s{n}", ("github",), split=True) for n in range(16)),
    ]
    boxes = [replace(b, open_web=open_web, flagged_providers=flagged) for b in boxes]
    return [*boxes, BoxEgress(GATE_NAMESPACE, (), fixed_hosts=("gate.example.org",))]


HOSTS = sorted(
    {h for hosts in PARTS.values() for h in hosts}
    | {
        "example.org",
        "pkg.example.net",
        "gate.example.org",
        "elsewhere.example",
        "blocked.example",
        "x.ads.example",
        "203.0.113.9",
    }
)
REFUSED_BY_RULES = {"blocked.example", "x.ads.example", "203.0.113.9"}


def _fixed():
    n = count()
    return (lambda: f"pw{next(n):040d}"), (lambda: "abcdefghijklmnop")


@pytest.fixture(autouse=True)
def quick_hashes(monkeypatch):
    """The real hash is 5,000 rounds of SHA-512 in Python. These tests check where lines go, not the hash (the
    generator's own tests do that), so a stand-in of the same length and form keeps them quick."""

    def quick(password: str, salt: str, rounds: int | None = None) -> str:
        digest = base64.b64encode(hashlib.sha512(f"{salt}{password}".encode()).digest()).decode()
        return f"$6${salt[:16]}${digest[:86].replace('+', '.')}"

    monkeypatch.setattr(egress_lists, "sha512_crypt", quick)


def _logins(boxes: list[BoxEgress]) -> dict[str, dict]:
    return {b.namespace: {} for b in boxes}


def _run(kube: FakeKube, boxes: list[BoxEgress], layout: str) -> None:
    pw, salt = _fixed()
    reconcile_once(kube, boxes, PROXY, pw, salt, rules=RULES, layout=layout)


def _users(boxes: list[BoxEgress]) -> list[str]:
    return [u for b in boxes for u in (b.user, b.ctl_user)] + ["box-nobody"]


def _decisions(kube: FakeKube, boxes: list[BoxEgress]) -> dict[tuple[str, str, str], bool]:
    squid = squid_of(kube)
    return {
        (user, host, method): squid.allows(user, host, method)
        for user in _users(boxes)
        for host in HOSTS
        for method in ("CONNECT", "GET")
    }


# ---- the same allow and deny, the same logins ----


@pytest.mark.parametrize("open_web", [False, True])
@pytest.mark.parametrize("flagged", [False, True])
def test_every_login_reaches_exactly_what_it_does_per_box(open_web, flagged):
    boxes = every_kind_of_box(open_web, flagged)
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    want = _decisions(per_box, boxes)
    # The check isn't empty: every login reaches something, and only the open web without a split reaches every host
    # the host rules don't refuse.
    for box in boxes:
        reached = {h for (u, h, m), ok in want.items() if ok and u == box.user and m == "CONNECT"}
        assert reached
        assert (reached == set(HOSTS) - REFUSED_BY_RULES) == (
            open_web and not box.split and box.fixed_hosts is None
        )
    for layout in GROUPED:
        fresh = FakeKube(_logins(boxes))
        _run(fresh, boxes, layout)
        assert _decisions(fresh, boxes) == want, layout
        assert fresh.logins == per_box.logins  # the same users and passwords
        # In the other order, so a box with extras comes first in its group: they mustn't reach the others.
        backwards = FakeKube(_logins(boxes))
        _run(backwards, boxes[::-1], layout)
        assert _decisions(backwards, boxes) == want, layout
    # Switched over from per-box, in each order, and back: the same at every step.
    kube = per_box
    steps = (
        "shared",
        "sharded",
        "unsharding",
        "shared",
        "per-box",
        "sharded",
        "unsharding",
        "per-box",
    )
    for layout in steps:
        _run(kube, boxes, layout)
        assert _decisions(kube, boxes) == want, layout


def test_switching_layout_never_changes_a_login():
    """Real passwords, as the generator makes them: switching layout, the right way round, writes no login Secret."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    reconcile_once(kube, boxes, PROXY, rules=RULES)
    logins = {ns: dict(v) for ns, v in kube.logins.items()}
    for layout in ("shared", "sharded", "unsharding", "shared", "per-box"):
        kube.writes.clear()
        result = reconcile_once(kube, boxes, PROXY, rules=RULES, layout=layout)
        assert result.logins_made == 0 and kube.logins == logins, layout
        assert not any(w[0] == "login" for w in kube.writes)


def test_the_shared_layout_leaves_squid_passwd_as_it_is():
    boxes = every_kind_of_box(False, False)
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    shared = FakeKube(_logins(boxes))
    shared.shards = [
        None
    ] * PASSWD_SHARDS  # never made: the shared layout needs nothing new in the cluster
    _run(shared, boxes, "shared")
    assert shared.passwd_text == per_box.passwd_text
    assert not any(w[0] == "shard" for w in shared.writes)
    own = {k for k in shared.files if not k.startswith("_")}
    # The gate's own rules (`_gate.conf`), and a rule for each box's extras: nothing else of any box's own.
    assert own == {"k1-f.conf", "k1-g.conf", "box-k1-0000000000000022.conf"}
    assert "_gate.conf" in shared.files and "_groups.conf" in shared.files


def test_the_sharded_layout_spreads_the_hash_lines_and_adds_none_to_squid_passwd():
    boxes = every_kind_of_box(False, False)
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, "sharded")
    assert kube.passwd_text == ""
    lines = set()
    for n, shard in enumerate(kube.shards):
        lines |= set(shard[f"passwd-{n}"].splitlines())
        assert f"rules-{n}.conf" in shard
    assert lines == set(per_box.passwd_text.splitlines())  # the same lines, byte for byte
    assert sum(1 for n, shard in enumerate(kube.shards) if shard[f"passwd-{n}"]) > 4


def test_switching_to_sharded_keeps_every_current_line_until_its_box_goes():
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, "per-box")
    old_lines = set(kube.passwd_text.splitlines())
    kube.writes.clear()
    _run(kube, boxes, "sharded")
    assert set(kube.passwd_text.splitlines()) == old_lines
    order = [w[0] for w in kube.writes]
    assert order.index("shard") < order.index(
        "files"
    )  # new hashes and rules before any box's own rules go

    gone, new = boxes[0], BoxEgress("agents-user-k1-new", ())
    kube.logins[new.namespace] = {}
    rest = [*boxes[1:], new]
    _run(kube, rest, "sharded")
    assert gone.user not in kube.passwd_text and new.user not in kube.passwd_text
    in_shards = {u for n, s in enumerate(kube.shards) for u in passwd_hashes(s[f"passwd-{n}"])}
    assert gone.user not in in_shards and new.user in in_shards
    for shard in kube.shards:
        assert all(gone.user not in v.split() for v in shard.values())

    kube.writes.clear()
    _run(kube, rest, "sharded")
    assert kube.writes == []  # nothing changed, so squid isn't reloaded


def test_unsharding_keeps_the_logins_made_while_sharded_and_empties_the_shards():
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, "sharded")  # every box made while sharded: its hash lines only in a shard
    logins = {ns: dict(v) for ns, v in kube.logins.items()}
    lines = {line for n, s in enumerate(kube.shards) for line in s[f"passwd-{n}"].splitlines()}
    want = _decisions(kube, boxes)
    kube.writes.clear()
    reconcile_once(kube, boxes, PROXY, rules=RULES, layout="unsharding")
    assert kube.logins == logins and not any(w[0] == "login" for w in kube.writes)
    assert set(kube.passwd_text.splitlines()) == lines
    assert kube.shards == [{} for _ in range(PASSWD_SHARDS)]
    order = [w[0] for w in kube.writes]
    assert max(order.index("files"), order.index("passwd")) < order.index("shard")
    assert _decisions(kube, boxes) == want
    for layout in ("shared", "per-box"):  # and from there on, still no new login
        reconcile_once(kube, boxes, PROXY, rules=RULES, layout=layout)
        assert kube.logins == logins, layout


def test_the_per_box_layout_never_touches_a_shard():
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    kube.shards = [None] * PASSWD_SHARDS
    _run(kube, boxes, "per-box")
    assert not any(w[0] == "shard" for w in kube.writes)


def test_a_missing_shard_fails_the_pass_before_anything_is_written():
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    kube.shards[7] = None
    for layout in ("sharded", "unsharding"):
        with pytest.raises(HTTPError):
            _run(kube, boxes, layout)
        assert kube.writes == []


def test_an_unknown_layout_is_refused():
    with pytest.raises(EgressConfigError):
        reconcile_once(FakeKube({}), [], PROXY, layout="grouped")


@pytest.mark.parametrize("layout", GROUPED)
def test_a_box_whose_login_cant_be_read_keeps_what_it_reaches(layout):
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, layout)
    before = _decisions(kube, boxes)

    class Flaky(FakeKube):
        def login(self, namespace):
            if namespace in ("agents-user-k1-c", "agents-user-k1-f"):
                raise RuntimeError("api down")
            return super().login(namespace)

    flaky = Flaky(kube.logins)
    flaky.files, flaky.passwd_text, flaky.shards = kube.files, kube.passwd_text, kube.shards
    assert reconcile_once(flaky, boxes, PROXY, rules=RULES, layout=layout).skipped == 2
    assert _decisions(flaky, boxes) == before


@pytest.mark.parametrize("layout", GROUPED)
def test_a_pass_that_would_overfill_an_object_writes_nothing(monkeypatch, layout):
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    monkeypatch.setattr(egress_lists, "OBJECT_LIMIT", 2_000)
    with pytest.raises(EgressConfigError):
        _run(kube, boxes, layout)
    assert not any(w[0] in ("shard", "files", "passwd") for w in kube.writes)


# ---- groups: short names, exact members, and the AI deny ----


def _acl_names(kube: FakeKube) -> set[str]:
    texts = list(kube.files.values()) + [
        v for shard in kube.shards if shard for v in shard.values()
    ]
    return {
        line.split()[1] for text in texts for line in text.splitlines() if line.startswith("acl ")
    }


@pytest.mark.parametrize("layout", GROUPED)
def test_a_groups_acl_names_are_short_whatever_its_parts(layout):
    """squid refuses a whole configuration over one acl name too long, which would stop egress for every box: a
    group's names are a short hash, never its parts, which are only in a comment."""
    every_part = tuple(
        p for p in sorted(PARTS) if p not in ("base", "ai-providers", "provider-clis")
    )
    boxes = [
        BoxEgress("agents-user-k1-long", every_part, split=True, flagged_providers=True),
        BoxEgress("agents-user-k1-long2", every_part, split=True, flagged_providers=True),
        BoxEgress("agents-user-k1-long3", every_part, open_web=True, flagged_providers=True),
    ]
    kube = FakeKube(_logins(boxes))
    if layout == "unsharding":
        _run(kube, boxes, "sharded")
    _run(kube, boxes, layout)
    names = _acl_names(kube)
    assert names and max(len(n) for n in names) <= 24, sorted(names, key=len)[-3:]
    assert not any("github" in n or "python" in n for n in names)
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    assert _decisions(kube, boxes) == _decisions(per_box, boxes)


class _OddBox(BoxEgress):
    """A box whose lists differ from every other box with its parts (one host more): it must never share their
    group's rules."""

    def agent_hosts(self) -> list[str]:
        return sorted({*super().agent_hosts(), "odd.example"})


def _group_members(kube: FakeKube) -> set[str]:
    """Every login named in a group's file of users, in `squid-boxes` and in every shard."""
    texts = [
        v
        for k, v in kube.files.items()
        if k.startswith("_group-") and k.endswith((".agents", ".ctl"))
    ]
    for shard in kube.shards:
        texts += [v for k, v in (shard or {}).items() if k.endswith((".agents", ".ctl"))]
    return {user for text in texts for user in text.split()}


@pytest.mark.parametrize("odd_first", [False, True])
@pytest.mark.parametrize("layout", GROUPED)
def test_a_box_whose_lists_differ_from_its_groups_never_joins_it(layout, odd_first):
    """Security's check: a box whose lists aren't exactly its group's first box's keeps rules of its own (the
    per-box path), in either order, so it's never let into hosts its own lists don't hold, and never lets the group's
    other boxes into its own."""
    normal = [BoxEgress(f"agents-user-k1-n{n}", ("github",), split=True) for n in range(3)]
    odd = _OddBox("agents-user-k1-odd", ("github",), split=True)
    boxes = [odd, *normal] if odd_first else [*normal, odd]
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, layout)
    assert _decisions(kube, boxes) == _decisions(per_box, boxes)
    members = _group_members(kube)
    if odd_first:  # the odd box is the first: every other box keeps rules of its own instead
        assert not members & {b.user for b in normal}
    else:
        assert odd.user not in members and odd.ctl_user not in members
        assert {b.user for b in normal} <= members
        assert f"{odd.box_id}.conf" in kube.files
    squid = squid_of(kube)
    for box in normal:
        assert not squid.allows(box.user, "odd.example", "CONNECT")
    assert squid.allows(odd.user, "odd.example", "CONNECT")


@pytest.mark.parametrize("layout", GROUPED)
def test_parts_whose_names_run_together_are_two_groups(monkeypatch, layout):
    """`("a_b",)` and `("a", "b")` read alike joined by `_`; their groups are keyed apart, so neither box is let
    into the other's hosts."""
    monkeypatch.setitem(PARTS, "a_b", ("ab.example",))
    monkeypatch.setitem(PARTS, "a", ("a.example",))
    monkeypatch.setitem(PARTS, "b", ("b.example",))
    one = BoxEgress("agents-user-k1-one", ("a_b",), split=True)
    two = BoxEgress("agents-user-k1-two", ("a", "b"), split=True)
    assert one.profile == two.profile and one.group_key != two.group_key
    boxes = [one, two]
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, layout)
    squid = squid_of(kube)
    assert not squid.allows(one.user, "a.example", "CONNECT")
    assert not squid.allows(two.user, "ab.example", "CONNECT")
    assert squid.allows(one.user, "ab.example", "CONNECT") and squid.allows(
        two.user, "b.example", "CONNECT"
    )


AI_REFUSED = sorted(set(PARTS["ai-providers"]) - set(PARTS["provider-clis"]))


@pytest.mark.parametrize("open_web", [False, True])
@pytest.mark.parametrize("layout", ["per-box", *GROUPED])
def test_an_ai_provider_host_in_a_split_boxs_extras(layout, open_web):
    """Security's check: on a split box every AI call goes through the controller. With an AI provider host among a
    split box's extras, every layout lets each login reach exactly what `per-box` does: on the open web the agents'
    login is still refused every AI provider host, that one included, whatever rule allows it; the controller's
    reaches it."""
    ai_host = "api.anthropic.com"
    assert ai_host in AI_REFUSED
    boxes = [
        BoxEgress(
            "agents-user-k1-x", ("github",), (ai_host, "example.org"), split=True, open_web=open_web
        ),
        BoxEgress("agents-user-k1-y", ("github",), split=True, open_web=open_web),
        BoxEgress("agents-user-k1-z", ("github",), ("example.org",), open_web=open_web),
    ]
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    kube = FakeKube(_logins(boxes))
    if layout == "unsharding":
        _run(kube, boxes, "sharded")
    _run(kube, boxes, layout)
    assert _decisions(kube, boxes) == _decisions(per_box, boxes)
    squid = squid_of(kube)
    x, y = boxes[0], boxes[1]
    if open_web:
        for box in (x, y):
            assert not any(squid.allows(box.user, h, "CONNECT") for h in AI_REFUSED), box.namespace
            assert squid.allows(box.user, "example.org", "CONNECT")
    assert squid.allows(x.ctl_user, ai_host, "CONNECT")
    assert not squid.allows(y.user, ai_host, "CONNECT")


@pytest.mark.parametrize("layout", ["per-box", *GROUPED])
def test_every_split_boxs_agents_are_refused_the_ai_providers_on_the_open_web(layout):
    """Security's check, over every kind of box: on the open web, no rule in any layout lets a split box's agents'
    login reach an AI provider host (the refusal comes before every allow it could match), and exactly as `per-box`
    for every other login."""
    boxes = every_kind_of_box(True, True)
    kube = FakeKube(_logins(boxes))
    if layout == "unsharding":
        _run(kube, boxes, "sharded")
    _run(kube, boxes, layout)
    squid = squid_of(kube)
    for box in boxes:
        if box.split and box.fixed_hosts is None:
            assert not any(squid.allows(box.user, h, "CONNECT") for h in AI_REFUSED), box.namespace


# ---- leaving the sharded layout ----


def _run_loop(kube: FakeKube, rounds: int = 3) -> list[float]:
    clock = {"now": 0.0}
    passes: list[float] = []
    boxes = [BoxEgress("agents-user-k1-a", ())]
    kube.logins = _logins(boxes)

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    real = egress_lists.reconcile_once

    def counted(*args, **kwargs):  # type: ignore[no-untyped-def]
        passes.append(clock["now"])
        return real(*args, **kwargs)

    original = egress_lists.reconcile_once
    egress_lists.reconcile_once = counted
    try:
        egress_lists.run(
            kube, lambda: boxes, PROXY, stop=lambda: clock["now"] >= 3.0 * rounds, sleep=sleep,
            clock=lambda: clock["now"],
        )  # fmt: skip
    finally:
        egress_lists.reconcile_once = original
    return passes


def _sharded_loop(kube: FakeKube, boxes: list[BoxEgress], rounds: int = 3) -> None:
    clock = {"now": 0.0}

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    egress_lists.run(
        kube, lambda: boxes, PROXY, stop=lambda: clock["now"] >= 3.0 * rounds, sleep=sleep,
        clock=lambda: clock["now"], load_rules=lambda: RULES,
    )  # fmt: skip


@pytest.mark.parametrize("reads", [None, {}, {"login-shards": "16"}, {"login-shards": "x"}])
def test_before_squid_says_it_reads_the_shards_the_shared_layout_is_written_quietly(reads, caplog):
    """No setting: the sharded layout puts a new box's hash lines only in the shards, so until squid's wrapper says it
    reads all of them (`squid-reads`), the generator writes the shared layout: every hash line in `squid-passwd`, no
    shard touched, every login reaching what it does per box, and nothing paged (that's the usual case)."""
    caplog.set_level("INFO", logger="switch_hosted_controller.egress_lists")
    boxes = every_kind_of_box(False, False)
    per_box = FakeKube(_logins(boxes))
    _run(per_box, boxes, "per-box")
    kube = FakeKube(_logins(boxes))
    kube.squid_reads_data = reads
    _sharded_loop(kube, boxes)
    assert "_groups.conf" in kube.files and not any(w[0] == "shard" for w in kube.writes)
    assert kube.shards == [{} for _ in range(PASSWD_SHARDS)]
    squid = Squid(kube.files, {"passwd": kube.passwd_text})  # squid reading `squid-passwd` alone
    assert _decisions(kube, boxes) == _decisions(per_box, boxes)
    assert all(box.user in squid.users for box in boxes)
    assert "Egress ALERT" not in caplog.text
    assert "the shared layout (squid hasn't said it reads the login shards)" in caplog.text


def _users_in(kube: FakeKube) -> set[str]:
    users = set(passwd_hashes(kube.passwd_text))
    for n, shard in enumerate(kube.shards):
        users |= set(passwd_hashes((shard or {}).get(f"passwd-{n}", "")))
    return users


def test_sharded_unproven_while_the_shards_hold_logins_adds_nothing_but_takes_removed_logins_out(
    caplog,
):
    """Proven once and written, then squid's word gone (its pod restarted, say): the shards hold logins, so neither
    layout can be written without cutting a box off. Nothing is added or changed (a new box waits), and it pages; but
    a box removed meanwhile loses its login on the next pass, from the shards and `squid-passwd` alike."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _sharded_loop(kube, boxes, rounds=1)
    assert any(w[0] == "shard" for w in kube.writes)
    gone = boxes[2]
    assert gone.user in _users_in(kube)
    files = dict(kube.files)
    kube.squid_reads_data = None
    kube.writes.clear()
    kube.logins["agents-user-k1-new"] = {}
    rest = [b for b in boxes if b is not gone]
    _sharded_loop(kube, [*rest, BoxEgress("agents-user-k1-new", ())])
    users = _users_in(kube)
    assert gone.user not in users and gone.ctl_user not in users
    assert "box-k1-new" not in users  # nothing added
    assert all(b.user in users for b in rest)
    assert kube.files == files and not any(w[0] in ("files", "login") for w in kube.writes)
    assert "Egress ALERT: the login shards hold logins" in caplog.text


def test_a_refused_shard_still_lets_a_removed_box_lose_its_login_from_every_readable_one(caplog):
    """An unrelated login shard returns 403 while squid says it reads them all: the pass can't be written whole, but
    the removed box's login goes from every shard egress can read, on that pass."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _sharded_loop(kube, boxes, rounds=1)
    gone = boxes[2]
    unrelated = next(n for n in range(PASSWD_SHARDS) if n != gone.shard)
    kube.refused = {unrelated}
    kube.writes.clear()
    _sharded_loop(kube, [b for b in boxes if b is not gone], rounds=1)
    users = _users_in(kube)
    assert gone.user not in users and gone.ctl_user not in users
    assert not any(w[0] in ("files", "login") for w in kube.writes)
    assert "removed login(s) taken out" in caplog.text


def test_shards_used_then_all_refused_and_squid_reads_gone_holds_in_the_same_process(caplog):
    """`sharded_known`: in one process, the shards are used, then every one returns 403 and `squid-reads` goes. There's
    nothing in the cluster to say shards were ever used, but this process saw them, so it never takes them as empty
    and writes the shared layout over them: nothing is written, and it pages."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    clock = {"now": 0.0}
    passes = {"n": 0}
    real = egress_lists.reconcile_once

    def counted(*args, **kwargs):  # type: ignore[no-untyped-def]
        passes["n"] += 1
        result = real(*args, **kwargs)
        if passes["n"] == 1:  # after the first, sharded pass
            kube.refused = set(range(PASSWD_SHARDS))
            kube.squid_reads_data = None
            kube.writes.clear()
        return result

    def sleep(seconds: float) -> None:
        clock["now"] += seconds

    original = egress_lists.reconcile_once
    egress_lists.reconcile_once = counted
    try:
        egress_lists.run(
            kube, lambda: boxes, PROXY, stop=lambda: clock["now"] >= 90, sleep=sleep,
            clock=lambda: clock["now"], load_rules=lambda: RULES,
        )  # fmt: skip
    finally:
        egress_lists.reconcile_once = original
    assert passes["n"] == 1
    assert not any(w[0] == "files" for w in kube.writes)
    assert "can't be read" in caplog.text


def test_sharded_proven_writes_the_shards():
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _sharded_loop(kube, boxes, rounds=1)
    assert kube.passwd_text == "" and any(w[0] == "shard" for w in kube.writes)


def test_the_api_reads_squid_reads_by_name_and_takes_403_and_404_as_not_there():
    path = "/api/v1/namespaces/egress-proxy/configmaps/squid-reads"
    assert EgressKubeApi(
        FakeCall({("GET", path): {"data": {"login-shards": "32"}}})
    ).squid_reads() == {"login-shards": "32"}
    for code in (403, 404):
        call = FakeCall({("GET", path): HTTPError("u", code, "x", {}, None)})
        assert EgressKubeApi(call).squid_reads() is None


def test_the_way_back_from_sharded_is_squid_saying_0_and_its_logins_move_back(caplog):
    """There's no setting to leave `sharded`. Squid's wrapper says `login-shards: "0"` while squid still reads the
    shards: the generator moves every login back into `squid-passwd` (no login changes) and empties the shards, then
    writes `shared`. Only after that may the cluster stop mounting them."""
    caplog.set_level("INFO", logger="switch_hosted_controller.egress_lists")
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _sharded_loop(kube, boxes, rounds=1)
    logins = {ns: dict(v) for ns, v in kube.logins.items()}
    want = _decisions(kube, boxes)
    kube.squid_reads_data = {"login-shards": "0"}
    _sharded_loop(kube, boxes, rounds=1)
    assert kube.shards == [{} for _ in range(PASSWD_SHARDS)]
    assert kube.logins == logins
    assert _decisions(kube, boxes) == want
    assert "the unsharding layout" in caplog.text
    kube.writes.clear()
    _sharded_loop(kube, boxes, rounds=1)
    assert "the shared layout (squid is leaving the login shards, and they're empty)" in caplog.text
    assert not any(w[0] == "shard" for w in kube.writes)
    assert "Egress ALERT" not in caplog.text


@pytest.mark.parametrize("missing", [None, 403])
def test_a_cluster_without_shards_runs_the_shared_layout(missing, caplog):
    kube = FakeKube({})
    if missing is None:
        kube.shards = [None] * PASSWD_SHARDS  # never made
    else:

        class Refused(FakeKube):
            def passwd_shard_or_none(self, n):
                return None  # the account may not read them: a cluster that never had them

        kube = Refused({})
    kube.squid_reads_data = None
    assert _run_loop(kube) != []
    assert "Egress ALERT" not in caplog.text


@pytest.mark.parametrize("reads", [None, {"login-shards": "32"}, {"login-shards": "0"}])
def test_a_login_shard_past_the_last_this_generator_knows_stops_every_layout(reads, caplog):
    """`squid-passwd-<PASSWD_SHARDS>` exists only if a newer generator with more shards made it: this one, rolled back
    to, would neither read nor empty it, so a removed box's login there would stay live. It writes nothing, with an
    alert, until that shard is gone (as the newer generator's unsharding, or platform, leaves it)."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    kube.squid_reads_data = reads
    kube.shards.append({f"passwd-{PASSWD_SHARDS}": "box-gone:$6$x$y\n"})
    kube.writes.clear()
    assert _run_loop(kube) == []
    assert kube.writes == []
    alerts = [r.getMessage() for r in caplog.records if "Egress ALERT" in r.getMessage()]
    assert len(alerts) == 1 and passwd_shard_secret(PASSWD_SHARDS) in alerts[0]
    kube.shards.pop()
    assert _run_loop(kube) != []


def test_the_probe_past_the_last_shard_takes_403_and_404_as_no():
    path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(PASSWD_SHARDS)}"
    for code in (403, 404):
        api = EgressKubeApi(FakeCall({("GET", path): HTTPError("u", code, "x", {}, None)}))
        assert egress_lists.shards_beyond(api) is False
    api = EgressKubeApi(FakeCall({("GET", path): {"data": {}}}))
    assert egress_lists.shards_beyond(api) is True


def test_the_shard_check_reads_each_shard_by_name_and_takes_403_as_empty_only_where_shards_never_were():
    calls = {}
    for n in range(PASSWD_SHARDS):
        path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(n)}"
        calls[("GET", path)] = HTTPError("u", 403 if n % 2 else 404, "x", {}, None)
    reads = "/api/v1/namespaces/egress-proxy/configmaps/squid-reads"
    calls[("GET", reads)] = HTTPError("u", 404, "x", {}, None)
    api = EgressKubeApi(FakeCall(calls))
    assert (
        egress_lists.shards_left(api) == []
    )  # no shard, no `squid-reads`: a cluster that never had them
    with pytest.raises(egress_lists.ShardsUnreadable):
        egress_lists.shards_left(api, sharded_known=True)
    path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(4)}"
    calls[("GET", path)] = {"data": {"passwd-4": base64.b64encode(b"box-a:$6$x$y\n").decode()}}
    with pytest.raises(
        egress_lists.ShardsUnreadable
    ):  # a shard exists: the refused ones may hold logins
        egress_lists.shards_left(EgressKubeApi(FakeCall(calls)))
    for n in range(PASSWD_SHARDS):
        if n % 2:
            path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(n)}"
            calls[("GET", path)] = HTTPError("u", 404, "x", {}, None)
    assert egress_lists.shards_left(EgressKubeApi(FakeCall(calls))) == [4]


# ---- 20,000 boxes ----


def _many(total: int) -> list[BoxEgress]:
    """Mostly box-keyed split boxes on the default parts, as provisioning makes them, and a spread of the rest:
    person-keyed, unsplit, other parts, and one in a hundred with the most extras a box may have."""
    boxes = []
    for n in range(total):
        namespace = f"agents-box-k1-{n:016x}" if n % 5 else f"agents-user-k1-{n:016x}"
        parts = ("github",) if n % 7 else ("github", "python")
        extras = tuple(f"h{i}.pkg-{n}.example.org" for i in range(10)) if n % 100 == 0 else ()
        boxes.append(BoxEgress(namespace, parts, extras, split=n % 20 != 0))
    return boxes


def _sizes(kube: FakeKube) -> dict[str, int]:
    sizes = {
        BOXES_CONFIGMAP: egress_lists._object_size(kube.files),
        PASSWD_SECRET: len(kube.passwd_text.encode()),
    }
    for n, shard in enumerate(kube.shards):
        sizes[passwd_shard_secret(n)] = egress_lists._object_size(shard)
    return sizes


def test_twenty_thousand_boxes_fit_with_room_to_spare_sharded():
    boxes = _many(20_000)
    kube = FakeKube(_logins(boxes))
    kube.files = {}
    _run(kube, boxes, "sharded")
    sizes = _sizes(kube)
    assert max(sizes.values()) < OBJECT_LIMIT // 2, sizes
    assert sizes[BOXES_CONFIGMAP] < OBJECT_LIMIT // 8, sizes
    # Per box, the same boxes' own files alone would be several times what `squid-boxes` can hold, and their hash
    # lines three times what `squid-passwd` can.
    flat = {k: v for b in boxes for k, v in egress_lists.box_files(b).items()}
    assert egress_lists._object_size(flat) > 4 * OBJECT_LIMIT
    lines = sum(
        egress_lists._object_size({"": s[f"passwd-{n}"]}) for n, s in enumerate(kube.shards)
    )
    assert lines > 3 * OBJECT_LIMIT


def test_the_shared_layout_holds_as_many_boxes_as_squid_passwd_can():
    """`shared` changes nothing about the hash lines, so `squid-passwd` still fills, at about 3,900 boxes when most
    are split (two logins each): by then `squid-boxes` must not be what stops it."""
    boxes = _many(3_500)
    kube = FakeKube(_logins(boxes))
    kube.files = {}
    _run(kube, boxes, "shared")
    sizes = _sizes(kube)
    assert sizes[BOXES_CONFIGMAP] < OBJECT_LIMIT // 2, sizes
    assert sizes[PASSWD_SECRET] < OBJECT_LIMIT, sizes


# ---- the Kubernetes calls ----


def test_the_api_reads_and_patches_each_shard_by_name():
    path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(3)}"
    data = {"passwd-3": base64.b64encode(b"box-a:$6$x$y\n").decode()}
    call = FakeCall({("GET", path): {"data": data}})
    api = EgressKubeApi(call)
    assert api.passwd_shard(3) == {"passwd-3": "box-a:$6$x$y\n"}
    api.patch_passwd_shard(3, {"passwd-3": "box-b:h\n", "old.3.agents": None})
    assert call.calls[-1] == (
        "PATCH",
        path,
        {"data": {"passwd-3": base64.b64encode(b"box-b:h\n").decode(), "old.3.agents": None}},
    )
    assert passwd_shard_secret(0) == "squid-passwd-0"
    assert passwd_shard_secret(PASSWD_SHARDS - 1) == "squid-passwd-31"


def test_a_missing_shard_is_named_in_the_log(caplog):
    path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(5)}"
    api = EgressKubeApi(FakeCall({("GET", path): HTTPError("u", 404, "x", {}, None)}))
    with pytest.raises(HTTPError):
        api.passwd_shard(5)
    assert "squid-passwd-5 is missing" in caplog.text


# ---- squid itself: the image the system lane pins, or SWITCH_SQUID_IMAGE. Needs docker; in CI it must run ----

# As `deploy/hosted/system-lane/lane.sh` pins it (`test_the_squid_image_is_the_lanes`).
LANE_SQUID_IMAGE = (
    "ubuntu/squid@sha256:c9f5212b147a766529c7b026e2bebed37b998d33d0066b658596af5eba7cc65c"
)
SQUID_IMAGE = os.environ.get("SWITCH_SQUID_IMAGE", "") or LANE_SQUID_IMAGE
IN_CI = os.environ.get("CI", "").lower() == "true"
BASE_CONF = """\
http_port 3128
pid_filename /tmp/squid.pid
max_filedescriptors 4096
cache deny all
access_log stdio:/tmp/squid-access.log
cache_log /tmp/squid-cache.log
auth_param basic program /usr/lib/squid/basic_ncsa_auth /tmp/passwd
auth_param basic realm switch-test
acl SSL_ports port 443
acl CONNECT method CONNECT
http_access deny CONNECT !SSL_ports
include /tmp/includes.conf
http_access deny all
"""
# As the cluster's squid would in the sharded layout: every Secret's hash lines in one file, and every box file then
# every shard's rules. With no shards, as today.
RUN = """\
set -e
cat /etc/squid/passwd/passwd /etc/squid/passwd/passwd-* > /tmp/passwd 2>/dev/null || true
: > /tmp/includes.conf
for f in /etc/squid/boxes/*.conf /etc/squid/passwd/*.conf; do
  [ -e "$f" ] && echo "include $f" >> /tmp/includes.conf
done
if squid -k parse -f /etc/squid-test/squid.conf 2>&1 | grep -E "FATAL|ERROR"; then exit 3; fi
exec squid -N -f /etc/squid-test/squid.conf
"""


def _write(folder: Path, files: dict[str, str]) -> None:
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _connect_status(port: int, user: str, password: str, host: str) -> int:
    auth = base64.b64encode(f"{user}:{password}".encode()).decode()
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(
            f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\nProxy-Authorization: Basic {auth}\r\n\r\n".encode()
        )
        return int(s.recv(256).split()[1])


AI_HOST, AI_HOST_2 = "api.anthropic.com", "api.openai.com"
NARROWED_HOST = "github.com"


class _NarrowBox(BoxEgress):
    """A box whose lists are narrower than every other box with its parts (one host fewer)."""

    def agent_hosts(self) -> list[str]:
        return [h for h in super().agent_hosts() if h != NARROWED_HOST]


def test_the_real_squid_boxes_are_what_the_model_says_too():
    """What the real-squid test checks against squid itself, checked here against the model on every layout, so a
    disagreement between them shows as the real test failing, never as these assumptions being wrong."""
    for layout in ("per-box", *GROUPED):
        for open_web in (False, True):
            ai_extras = BoxEgress(
                "agents-user-k1-aix", ("github",), (AI_HOST, "example.org"), split=True, open_web=open_web,
                flagged_providers=True,
            )  # fmt: skip
            narrow = _NarrowBox(
                "agents-user-k1-narrow", ("github",), split=True, flagged_providers=True
            )
            boxes = [*every_kind_of_box(open_web, True), ai_extras, narrow]
            kube = FakeKube(_logins(boxes))
            if layout == "unsharding":
                _run(kube, boxes, "sharded")
            _run(kube, boxes, layout)
            squid = squid_of(kube)
            for box in (b for b in boxes if b.split and b.fixed_hosts is None):
                for host in (AI_HOST, AI_HOST_2):
                    if open_web or host not in box.extras:
                        assert not squid.allows(box.user, host, "CONNECT"), (
                            layout,
                            box.namespace,
                            host,
                        )
            assert squid.allows(ai_extras.ctl_user, AI_HOST, "CONNECT")
            member = next(b for b in boxes if b.namespace == "agents-user-k1-s0")
            assert squid.allows(member.user, NARROWED_HOST, "CONNECT")
            assert not squid.allows(narrow.user, NARROWED_HOST, "CONNECT"), (layout, open_web)
            if (
                layout != "per-box" and not open_web
            ):  # it shares parts with the s-boxes, yet keeps its own rules
                assert narrow.user not in _group_members(kube) and member.user in _group_members(
                    kube
                )


def test_the_squid_image_is_the_lanes():
    lane = (Path(__file__).parents[2] / "system-lane" / "lane.sh").read_text()
    assert f"squid_image={LANE_SQUID_IMAGE}\n" in lane


@pytest.mark.skipif(
    not shutil.which("docker") and not IN_CI,
    reason="needs docker (runs in CI: the hosted-squid job)",
)
@pytest.mark.parametrize("open_web", [False, True])
@pytest.mark.parametrize("layout", ["per-box", "shared", "sharded", "unsharding"])
def test_squid_reads_each_layout_and_lets_each_login_reach_its_own_list(
    tmp_path, monkeypatch, layout, open_web
):
    assert shutil.which("docker"), "CI runs real squid on every layout: docker is missing"
    monkeypatch.setattr(egress_lists, "sha512_crypt", sha512_crypt)  # squid checks real hashes
    # Every kind of box, a split box with an AI provider host among its extras, and a box whose lists are narrower
    # than its group's (it must stay on its own rules).
    ai_extras = BoxEgress(
        "agents-user-k1-aix", ("github",), (AI_HOST, "example.org"), split=True, open_web=open_web,
        flagged_providers=True,
    )  # fmt: skip
    narrow = _NarrowBox("agents-user-k1-narrow", ("github",), split=True, flagged_providers=True)
    boxes = [*every_kind_of_box(open_web, True), ai_extras, narrow]
    kube = FakeKube(_logins(boxes))
    pw, salt = _fixed()
    if layout == "unsharding":  # the way out of `sharded`: squid reads what it leaves
        reconcile_once(kube, boxes, PROXY, pw, salt, rules=RULES, layout="sharded")
    reconcile_once(kube, boxes, PROXY, pw, salt, rules=RULES, layout=layout)
    passwords = {}
    for login in kube.logins.values():
        for url in login.values():
            user, password = url.removeprefix("http://").split("@")[0].split(":")
            passwords[user] = password
    _write(tmp_path / "boxes", kube.files)
    passwd_dir = {"passwd": kube.passwd_text}
    for shard in kube.shards if layout in ("sharded", "unsharding") else []:
        passwd_dir |= shard
    _write(tmp_path / "passwd", passwd_dir)
    _write(tmp_path / "conf", {"squid.conf": BASE_CONF, "run.sh": RUN})
    port = _free_port()
    name = f"squid-layouts-{os.getpid()}-{layout}-{'open' if open_web else 'lists'}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:3128",
         "-v", f"{tmp_path / 'boxes'}:/etc/squid/boxes:ro", "-v", f"{tmp_path / 'passwd'}:/etc/squid/passwd:ro",
         "-v", f"{tmp_path / 'conf'}:/etc/squid-test:ro", "--entrypoint", "sh", SQUID_IMAGE, "/etc/squid-test/run.sh"],
        check=True, capture_output=True,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                _connect_status(port, "box-nobody", "x", "example.org")
                break
            except (OSError, IndexError):
                if time.monotonic() > deadline:
                    logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
                    pytest.fail(f"squid didn't start:\n{logs.stdout}{logs.stderr}")
                time.sleep(0.5)
        model = squid_of(kube)
        sample = ["registry.npmjs.org", "github.com", "pypi.org", AI_HOST, AI_HOST_2, "api.githubcopilot.com",
                  "example.org", "pkg.example.net", "gate.example.org", "elsewhere.example", "blocked.example"]  # fmt: skip
        users = sorted(passwords)
        for user in users:
            for host in sample:
                status = _connect_status(port, user, passwords[user], host)
                assert status != 407, (user, host)  # every login is known to squid
                assert (status != 403) == model.allows(user, host, "CONNECT"), (user, host, status)
        assert _connect_status(port, users[0], "wrong", "registry.npmjs.org") == 407

        # Security's checks, on real squid's own decisions, not only the model's:
        def reaches(user: str, host: str) -> bool:
            return _connect_status(port, user, passwords[user], host) != 403

        split = [b for b in boxes if b.split and b.fixed_hosts is None]
        for box in split:
            # 1. a split box's agents never reach an AI provider host on the open web, its extras' one included;
            #    on lists, not one their own lists don't hold.
            for host in (AI_HOST, AI_HOST_2):
                if open_web or host not in box.extras:
                    assert not reaches(box.user, host), (layout, box.namespace, host)
        # 2. the controller of the box with the AI host among its extras still reaches it.
        assert reaches(ai_extras.ctl_user, AI_HOST), layout
        # 3. a box whose lists are narrower than its group's never reaches the group's hosts it doesn't hold, while
        #    the group's own boxes do.
        member = next(b for b in boxes if b.namespace == "agents-user-k1-s0")
        assert reaches(member.user, NARROWED_HOST) and not reaches(narrow.user, NARROWED_HOST), (
            layout
        )
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# ---- QA's two lows ----


@pytest.mark.parametrize("layout", GROUPED)
def test_two_groups_with_the_same_tag_are_refused_before_anything_is_written(monkeypatch, layout):
    """Two groups whose tags came out the same would share acl names and files: the pass is refused, nothing
    written."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    monkeypatch.setattr(egress_lists, "group_tag", lambda key: "gsame")
    with pytest.raises(EgressConfigError):
        _run(kube, boxes, layout)
    assert not any(w[0] in ("shard", "files", "passwd") for w in kube.writes)


def test_a_boxs_login_shard_and_login_stay_when_its_parts_change():
    """The shard is from the box's id alone: new parts move its rules to another group, never its hash lines to
    another shard, and never give it a new login."""
    before = BoxEgress("agents-user-k1-move", ("github",), split=True)
    after = replace(before, parts=("github", "python"), open_web=True)
    assert before.shard == after.shard and before.group_key != after.group_key
    kube = FakeKube(_logins([before]))
    _run(kube, [before], "sharded")
    logins = {ns: dict(v) for ns, v in kube.logins.items()}
    held = [n for n, s in enumerate(kube.shards) if before.user in s.get(f"passwd-{n}", "")]
    kube.writes.clear()
    _run(kube, [after], "sharded")
    assert kube.logins == logins and not any(w[0] == "login" for w in kube.writes)
    assert (
        [n for n, s in enumerate(kube.shards) if after.user in s.get(f"passwd-{n}", "")]
        == held
        == [before.shard]
    )


# ---- C3: 50,000 boxes fit, and a full layout still takes removed logins out ----


def test_c3_fifty_thousand_boxes_fit_in_32_login_shards():
    """The box ceiling's limit: every object at most three quarters of the API's limit (about half, measured),
    where 16 shards would fill at about 47,000."""
    assert PASSWD_SHARDS == 32
    boxes = _many(50_000)
    kube = FakeKube(_logins(boxes))
    kube.files = {}
    _run(kube, boxes, "sharded")
    sizes = _sizes(kube)
    assert max(sizes.values()) < egress_lists.OBJECT_WARN, sorted(sizes.values())[-3:]
    assert sizes[BOXES_CONFIGMAP] < OBJECT_LIMIT // 3


@pytest.mark.parametrize("layout", ["shared", "sharded"])
def test_c3_a_full_layout_writes_nothing_new_but_takes_removed_logins_out(
    monkeypatch, layout, caplog
):
    """Too full to write: a new box waits (fail closed), and a box removed since loses its login all the same:
    its hash lines go from `squid-passwd` and every shard. Never a removed login kept."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _run(kube, boxes, layout)
    gone, new = boxes[0], BoxEgress("agents-user-k1-new", ())
    kube.logins[new.namespace] = {}
    files_before = dict(kube.files)
    monkeypatch.setattr(egress_lists, "OBJECT_LIMIT", 200)
    with caplog.at_level("ERROR"), pytest.raises(EgressConfigError):
        _run(kube, [*boxes[1:], new], layout)
    users = set(passwd_hashes(kube.passwd_text))
    for n, shard in enumerate(kube.shards):
        users |= set(passwd_hashes((shard or {}).get(f"passwd-{n}", "")))
    assert gone.user not in users and new.user not in users
    assert {b.user for b in boxes[1:] if b.fixed_hosts is None} <= users
    assert kube.files == files_before  # nothing else written
    assert "Egress ALERT" in caplog.text and "removed login(s) taken out" in caplog.text


# ---- sharded by itself once squid reads the shards ----


def test_the_sharded_layout_switches_on_by_itself_once_squid_says_it_reads_the_shards(caplog):
    caplog.set_level("INFO", logger="switch_hosted_controller.egress_lists")
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    kube.squid_reads_data = None
    _sharded_loop(kube, boxes, rounds=1)
    want = _decisions(kube, boxes)
    kube.squid_reads_data = {
        "login-shards": str(PASSWD_SHARDS)
    }  # squid's wrapper says it reads all of them
    kube.writes.clear()
    _sharded_loop(kube, boxes, rounds=1)
    assert any(w[0] == "shard" for w in kube.writes)
    assert _decisions(kube, boxes) == want
    assert "the sharded layout (squid reads the login shards)" in caplog.text
    # squid's word gone while the shards hold logins: nothing written, and that pages.
    kube.squid_reads_data = None
    kube.writes.clear()
    _sharded_loop(kube, boxes, rounds=1)
    assert kube.writes == [] and "Egress ALERT: the login shards hold logins" in caplog.text


# ---- a login shard egress may not read ----


def test_once_sharded_has_run_a_shard_egress_may_not_read_holds_every_write(caplog):
    """The sharded layout has run, then squid's word is gone and egress loses its read right on a shard that holds
    a removed box's login. Taking that shard as empty would write `shared` and leave the line live for as long as
    squid reads it: nothing is written, and it pages."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    _sharded_loop(kube, boxes, rounds=1)
    gone = boxes[2]
    held = gone.shard
    for n, shard in enumerate(kube.shards):  # only the refused shard holds anything now
        if n != held:
            kube.shards[n] = {}
    kube.squid_reads_data = None
    kube.refused = {held}
    kube.writes.clear()
    _sharded_loop(kube, [b for b in boxes if b is not gone])
    assert kube.writes == []
    assert "Egress ALERT: the login shards hold logins or can't be read" in caplog.text
    assert passwd_shard_secret(held) in caplog.text


def test_a_shard_refused_where_squid_reads_is_there_holds_too(caplog):
    """A fresh process that never saw the shards: `squid-reads` there at all (whatever it says) means this cluster has
    had the shards, so a refused one is never taken as empty."""
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    kube.shards = [None] * PASSWD_SHARDS
    kube.refused = {5}
    kube.squid_reads_data = {"login-shards": "16"}
    kube.writes.clear()
    _sharded_loop(kube, boxes)
    assert kube.writes == [] and "can't be read" in caplog.text


def test_on_a_cluster_that_never_had_the_shards_a_refused_shard_is_empty_as_before(caplog):
    boxes = every_kind_of_box(False, False)
    kube = FakeKube(_logins(boxes))
    kube.shards = [None] * PASSWD_SHARDS
    kube.refused = set(range(PASSWD_SHARDS))  # no grant on them at all
    kube.squid_reads_data = None
    _sharded_loop(kube, boxes)
    assert "_groups.conf" in kube.files and "Egress ALERT" not in caplog.text


def test_the_api_tells_a_refused_shard_from_a_missing_one():
    path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(3)}"
    assert (
        EgressKubeApi(
            FakeCall({("GET", path): HTTPError("u", 403, "x", {}, None)})
        ).passwd_shard_or_refused(3)
        == "refused"
    )
    assert (
        EgressKubeApi(
            FakeCall({("GET", path): HTTPError("u", 404, "x", {}, None)})
        ).passwd_shard_or_refused(3)
        is None
    )
