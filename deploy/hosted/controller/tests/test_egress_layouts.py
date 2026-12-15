"""The egress layouts (`SWITCH_EGRESS_LAYOUT`): `shared` and `sharded` give every login the same allow and deny as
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
    assert passwd_shard_secret(PASSWD_SHARDS - 1) == "squid-passwd-15"


def test_a_missing_shard_is_named_in_the_log(caplog):
    path = f"/api/v1/namespaces/egress-proxy/secrets/{passwd_shard_secret(5)}"
    api = EgressKubeApi(FakeCall({("GET", path): HTTPError("u", 404, "x", {}, None)}))
    with pytest.raises(HTTPError):
        api.passwd_shard(5)
    assert "squid-passwd-5 is missing" in caplog.text


# ---- squid itself (opt-in: SWITCH_SQUID_IMAGE names a squid image, as the system lane pins it) ----

SQUID_IMAGE = os.environ.get("SWITCH_SQUID_IMAGE", "")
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


@pytest.mark.skipif(
    not SQUID_IMAGE or not shutil.which("docker"), reason="needs SWITCH_SQUID_IMAGE and docker"
)
@pytest.mark.parametrize("layout", ["per-box", "shared", "sharded"])
def test_squid_reads_each_layout_and_lets_each_login_reach_its_own_list(
    tmp_path, monkeypatch, layout
):
    monkeypatch.setattr(egress_lists, "sha512_crypt", sha512_crypt)  # squid checks real hashes
    boxes = every_kind_of_box(False, True)
    kube = FakeKube(_logins(boxes))
    pw, salt = _fixed()
    reconcile_once(kube, boxes, PROXY, pw, salt, rules=RULES, layout=layout)
    passwords = {}
    for login in kube.logins.values():
        for url in login.values():
            user, password = url.removeprefix("http://").split("@")[0].split(":")
            passwords[user] = password
    _write(tmp_path / "boxes", kube.files)
    passwd_dir = {"passwd": kube.passwd_text}
    for shard in kube.shards if layout == "sharded" else []:
        passwd_dir |= shard
    _write(tmp_path / "passwd", passwd_dir)
    _write(tmp_path / "conf", {"squid.conf": BASE_CONF, "run.sh": RUN})
    port = _free_port()
    name = f"squid-layouts-{os.getpid()}-{layout}"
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
        sample = ["registry.npmjs.org", "github.com", "pypi.org", "api.anthropic.com", "api.githubcopilot.com",
                  "example.org", "pkg.example.net", "gate.example.org", "elsewhere.example", "blocked.example"]  # fmt: skip
        users = sorted(passwords)
        for user in users:
            for host in sample:
                status = _connect_status(port, user, passwords[user], host)
                assert status != 407, (user, host)  # every login is known to squid
                assert (status != 403) == model.allows(user, host, "CONNECT"), (user, host, status)
        assert _connect_status(port, users[0], "wrong", "registry.npmjs.org") == 407
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
