import base64
import hashlib
import json
import logging
import re
from itertools import count
from pathlib import Path
from urllib.error import HTTPError

import pytest

from switch_hosted_controller.egress_lists import (
    AI_PROVIDERS_LIST,
    AI_REFUSED_LIST,
    CONTROLLER_PROVIDER_PARTS,
    GHE_COPILOT_HOST_RE,
    PARTS,
    PASSWD_SHARDS,
    PROVIDER_PARTS,
    BoxEgress,
    EgressConfigError,
    EgressKubeApi,
    box_files,
    flagged_providers_from_env,
    hash_matches,
    load_egress,
    login_from_url,
    new_password,
    parse_egress,
    passwd_hashes,
    reconcile_once,
    sha512_crypt,
    shared_files,
)

BOXES = {
    "11111111-1111-1111-1111-111111111111": "agents-user-ada",
    "22222222-2222-2222-2222-222222222222": "agents-user-bo",
}
PROXY = "squid.egress-proxy.svc:3128"


def reached(files, acl):  # type: ignore[no-untyped-def]
    """The hosts squid's acl `acl` matches in a box's files: every list its `dstdomain` lines name, the shared ones
    (`shared_files()`) included, as squid would read them."""
    every = files | shared_files()
    conf = next(v for k, v in files.items() if k.endswith(".conf"))
    hosts: set[str] = set()
    for line in conf.splitlines():
        if line.startswith(f"acl {acl} dstdomain -n "):
            for name in re.findall(r'"/etc/squid/boxes/([^"]+)"', line):
                hosts |= set(every[name].split())
            hosts |= {w for w in line.split()[4:] if not w.startswith('"')}
    return hosts


def write(tmp_path, doc, mode=0o600):
    path = tmp_path / "egress.json"
    path.write_text(json.dumps(doc))
    path.chmod(mode)
    return path


# ---- SHA-512 crypt, against the specification's own vectors ----


def test_sha512_crypt_matches_the_specification():
    assert sha512_crypt("Hello world!", "saltstring") == (
        "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1"
    )
    assert sha512_crypt("Hello world!", "saltstringsaltstring", rounds=10000) == (
        "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vOuZeHBy/"
        "YTBmSK6H9qs/y3RnOaw5v."
    )


def test_a_new_password_is_32_random_bytes_and_safe_in_a_url():
    a, b = new_password(), new_password()
    assert a != b and len(a) == 43
    assert all(c.isalnum() or c in "-_" for c in a)


# ---- the operator's egress file ----


def test_boxes_not_in_the_file_get_the_default_and_the_file_overrides(tmp_path):
    path = write(
        tmp_path,
        {
            "agents-user-ada": {
                "parts": ["github", "github-downloads"],
                "extras": ["example.org"],
                "split": True,
            }
        },
    )
    ada, bo = load_egress(path, BOXES, ("github",))
    assert ada == BoxEgress(
        "agents-user-ada", ("github", "github-downloads"), ("example.org",), True
    )
    assert bo == BoxEgress("agents-user-bo", ("github",))


@pytest.mark.parametrize(
    "doc",
    [
        {"agents-user-zed": {}},  # not in the box map
        {"kube-system": {}},
        {"agents-user-ada": {"parts": ["ai-providers"]}},  # follows the split rule, never chosen
        {"agents-user-ada": {"parts": ["base"]}},
        {"agents-user-ada": {"parts": ["everything"]}},
        {"agents-user-ada": {"extras": ["not a host"]}},
        {"agents-user-ada": {"extras": ["10.0.0.1"]}},
        {"agents-user-ada": {"extras": ["evil.com\nhttp_access allow all"]}},
        {"agents-user-ada": {"extras": [f"h{i}.example.org" for i in range(11)]}},
        {"agents-user-ada": {"split": "yes"}},
        {"agents-user-ada": {"parts": ["github"], "owner": "x"}},
        [],
    ],
)
def test_a_bad_egress_file_is_refused_whole(tmp_path, doc):
    with pytest.raises(EgressConfigError):
        load_egress(write(tmp_path, doc), BOXES, ())


def test_an_egress_file_others_can_read_is_refused(tmp_path):
    with pytest.raises(EgressConfigError):
        load_egress(write(tmp_path, {}, mode=0o644), BOXES, ())


def test_a_bad_default_part_is_refused(tmp_path):
    with pytest.raises(EgressConfigError):
        load_egress(write(tmp_path, {}), BOXES, ("ai-providers",))


# ---- what each box's list holds ----


def test_an_unsplit_box_keeps_the_provider_hosts_on_its_own_login_as_today():
    box = BoxEgress("agents-user-bo", ())
    assert set(box.agent_hosts()) == (
        set(PARTS["base"]) | set(PARTS["provider-clis"]) | set(PARTS["ai-providers"])
    )
    files = box_files(box)
    assert set(files) == {"bo.conf", "bo.list"}
    assert "github.com" not in files["bo.list"].split()


def test_a_split_box_moves_the_provider_hosts_to_the_controllers_login_only():
    box = BoxEgress("agents-user-ada", ("github",), split=True)
    # Only Google's token endpoint, which the agents' own Antigravity renews its login at too.
    assert set(box.agent_hosts()) & set(PARTS["ai-providers"]) == {"oauth2.googleapis.com"}
    assert set(PARTS["ai-providers"]) <= set(box.ctl_hosts())
    files = box_files(box)
    assert files["ada.conf"].splitlines()[1:] == [
        "acl b_ada proxy_auth box-ada",
        'acl l_ada dstdomain -n "/etc/squid/boxes/ada.list"',
        "http_access allow CONNECT b_ada l_ada",
        "acl c_ada proxy_auth box-ada-ctl",
        'acl lc_ada dstdomain -n "/etc/squid/boxes/ada.ctl.list"',
        'acl lc_ada dstdomain -n "/etc/squid/boxes/_ai-providers.list"',
        "http_access allow CONNECT c_ada lc_ada",
    ]
    assert reached(files, "lc_ada") == set(box.ctl_hosts())
    assert reached(files, "l_ada") == set(box.agent_hosts())
    assert "aiplatform.googleapis.com" in reached(files, "lc_ada")
    # A Codex ChatGPT sign-in: the gateway calls its backend and renews it at OpenAI's sign-in, on its own login.
    # OpenCode Go: the gateway calls opencode.ai with the key, so the agents never reach it.
    for host in ("chatgpt.com", "auth.openai.com", "platform.claude.com", "opencode.ai"):
        assert host in reached(files, "lc_ada")
        assert host not in reached(files, "l_ada")


def test_every_box_lets_its_agents_cursor_and_antigravity_reach_their_providers():
    """Those two CLIs keep their login on the box and call their providers themselves. Their browser sign-in runs in
    the controller, which on a split box goes out on its own login: so both logins name their hosts."""
    for split in (False, True):
        box = BoxEgress("agents-user-ada", (), split=split)
        files = box_files(box)
        for host in (
            "api2.cursor.sh",
            "agentn.api5.cursor.sh",
            "cloudcode-pa.googleapis.com",
            "www.googleapis.com",
        ):
            assert host in files["ada.list"].split()
            if split:
                assert host in files["ada.ctl.list"].split()
    with pytest.raises(EgressConfigError):
        parse_egress(json.dumps({"agents-user-ada": {"parts": ["provider-clis"]}}), BOXES, ())


def test_with_the_flagged_providers_on_every_box_lets_its_agents_reach_each_kept_key_providers_hosts():
    """Copilot, Droid, Cline and Junie run on a box with the person's own key in the agents' environment: the
    agents' CLI calls the provider itself, so on a split box its hosts are on the agents' login, not only the
    controller's. Where the deployment turns the flagged providers on, each provider's part is on for every box and
    isn't an operator's choice."""
    assert PROVIDER_PARTS == tuple(sorted(PROVIDER_PARTS, key=list(PARTS).index))
    assert {
        name for name in PARTS if name.startswith("provider-") and name != "provider-clis"
    } == set(PROVIDER_PARTS) | set(CONTROLLER_PROVIDER_PARTS)
    for split in (False, True):
        box = BoxEgress("agents-user-ada", (), split=split, flagged_providers=True)
        files = box_files(box)
        for host in (
            "api.githubcopilot.com",
            "api.factory.ai",
            # Droid's run hosts, which its own connectivity check fails without.
            "prem.factory.ai",
            "prem.eu.factory.ai",
            "api.cline.bot",
            "junie.jetbrains.com",
            # Qwen Code on the subscription sign-in the box keeps.
            "api.qwen.ai",
            "auth.qwen.ai",
        ):
            assert host in files["ada.list"].split()
            if split:
                assert host in files["ada.ctl.list"].split()
    # None of them opens GitHub itself: that stays the operator's `github` part.
    assert (
        "github.com" not in BoxEgress("agents-user-ada", (), flagged_providers=True).agent_hosts()
    )
    for part in (*PROVIDER_PARTS, *CONTROLLER_PROVIDER_PARTS):
        with pytest.raises(EgressConfigError):
            parse_egress(json.dumps({"agents-user-ada": {"parts": [part]}}), BOXES, ())


def test_copilots_device_sign_in_reaches_github_from_a_split_boxs_controller_only():
    """The controller runs Copilot's device sign-in, which asks github.com for a device code and the token. Squid
    can't bind it to those paths, so github.com goes on the controller's login alone, and only where the flagged
    providers are on: never the agents', which keep the operator's `github` part for that."""
    split = BoxEgress("agents-user-ada", (), split=True, flagged_providers=True)
    files = box_files(split)
    assert "github.com" in files["ada.ctl.list"].split()
    assert "github.com" not in files["ada.list"].split()
    assert "github.com" not in split.agent_hosts()
    # Off, the controller's login is as before.
    assert "github.com" not in BoxEgress("agents-user-ada", (), split=True).ctl_hosts()
    # An unsplit box's one login is its agents' too, so it doesn't get it.
    unsplit = BoxEgress("agents-user-ada", (), split=False, flagged_providers=True)
    assert "github.com" not in box_files(unsplit)["ada.list"].split()


def test_with_the_flagged_providers_off_no_box_reaches_their_hosts():
    """Off (prod today), every box's lists are as before the flagged providers: none of their hosts, split or not."""
    flagged_parts = (*PROVIDER_PARTS, *CONTROLLER_PROVIDER_PARTS)
    flagged = {host for part in flagged_parts for host in PARTS[part]} - set().union(
        *(PARTS[n] for n in PARTS if n not in flagged_parts)
    )
    assert flagged
    for split in (False, True):
        files = box_files(BoxEgress("agents-user-ada", (), split=split))
        listed = set(files["ada.list"].split()) | set(files.get("ada.ctl.list", "").split())
        assert not flagged & listed
    for box in parse_egress("{}", BOXES, ()):
        assert not box.flagged_providers


def test_parse_egress_turns_the_flagged_providers_on_for_every_box_but_the_gate():
    boxes = parse_egress(
        json.dumps({"_gate": {"hosts": ["example.com"]}}), BOXES, (), flagged_providers=True
    )
    for box in boxes:
        if box.fixed_hosts is None:
            assert box.flagged_providers
            assert "api.cline.bot" in box.agent_hosts()
        else:
            assert box.agent_hosts() == ["example.com"]


def test_the_flagged_providers_follow_switch_cores_feature_flags():
    assert not flagged_providers_from_env({})
    assert not flagged_providers_from_env(
        {"FEATURE_FLAGS_ENABLED": "agent_management,switch_cloud"}
    )
    assert flagged_providers_from_env(
        {"FEATURE_FLAGS_ENABLED": "agent_management, additional_agent_providers"}
    )


def test_an_open_web_split_box_still_lets_its_agents_reach_their_kept_key_providers():
    files = box_files(
        BoxEgress("agents-user-ada", (), split=True, open_web=True, flagged_providers=True)
    )
    denied = next(line for line in files["ada.conf"].splitlines() if line.startswith("acl ai_ada"))
    for part in PROVIDER_PARTS:
        for host in PARTS[part]:
            assert host not in denied.split()


GHE_ACL = f"acl l_ada_ghe dstdom_regex -n -i {GHE_COPILOT_HOST_RE}"


def test_a_ghe_tenants_copilot_hosts_are_one_acl_on_both_logins_where_the_flagged_providers_are_on():
    """Copilot with a GHE.com tenant's token: every box's agents and controller may reach the tenant's API and
    Copilot API through one regex acl, on or off the open web, split or not. Off, and on the gate, there is none."""
    for split in (False, True):
        for open_web in (False, True):
            box = BoxEgress(
                "agents-user-ada", (), split=split, open_web=open_web, flagged_providers=True
            )
            lines = box_files(box)["ada.conf"].splitlines()
            assert [line for line in lines if "ghe" in line and line.startswith("acl ")] == [
                GHE_ACL
            ]
            allows = [line for line in lines if line.endswith(" l_ada_ghe")]
            expected = [] if open_web else ["http_access allow CONNECT b_ada l_ada_ghe"]
            if split:
                expected.append("http_access allow CONNECT c_ada l_ada_ghe")
            assert allows == expected
            # It comes before the rules that use it.
            assert lines.index(GHE_ACL) < min((lines.index(a) for a in allows), default=len(lines))
            # The tenant's hosts are never on a list: nothing under ghe.com is.
            listed = box.agent_hosts() + (box.ctl_hosts() if split else [])
            assert not [h for h in listed if h.endswith("ghe.com")]
    for split in (False, True):
        assert "ghe" not in box_files(BoxEgress("agents-user-ada", (), split=split))["ada.conf"]
    gate = parse_egress(
        json.dumps({"_gate": {"hosts": ["example.com"]}}), BOXES, (), flagged_providers=True
    )
    for box in gate:
        if box.fixed_hosts is not None:
            assert not any("ghe" in text for text in box_files(box).values())


@pytest.mark.parametrize(
    "host",
    [
        "api.octocorp.ghe.com",
        "copilot-api.octocorp.ghe.com",
        "api.octo-corp-2.ghe.com",
        "copilot-api.a.ghe.com",
        f"api.{'a' * 63}.ghe.com",
        "API.OctoCorp.GHE.com",  # host names are case-insensitive, as squid's -i
    ],
)
def test_the_ghe_acl_takes_a_tenants_api_and_copilot_api(host):
    assert re.search(GHE_COPILOT_HOST_RE, host, re.IGNORECASE)


@pytest.mark.parametrize(
    "host",
    [
        # Other hosts of a tenant, and ghe.com itself.
        "octocorp.ghe.com",
        "www.octocorp.ghe.com",
        "uploads.octocorp.ghe.com",
        "copilot-telemetry-service.octocorp.ghe.com",
        "api.ghe.com",
        "ghe.com",
        # More than one label for the tenant, or none that is a valid label.
        "api.a.b.ghe.com",
        "api..ghe.com",
        "api.-octocorp.ghe.com",
        "api.octocorp-.ghe.com",
        "api.octo_corp.ghe.com",
        f"api.{'a' * 64}.ghe.com",
        # Look-alikes: another domain, a suffix, a prefix, a missing dot.
        "api.octocorp.ghe.com.evil.example",
        "api.octocorp.ghe.co",
        "api.octocorp.ghe.community",
        "api.octocorp.evilghe.com",
        "api.octocorp-ghe.com",
        "api.octocorpghe.com",
        "api-octocorp.ghe.com",
        "xapi.octocorp.ghe.com",
        "copilot-apix.octocorp.ghe.com",
        "evil.example/api.octocorp.ghe.com",
        "api.octocorp.ghe.com.",
        "api.github.com",
    ],
)
def test_the_ghe_acl_refuses_every_other_host(host):
    assert not re.search(GHE_COPILOT_HOST_RE, host, re.IGNORECASE)


def test_github_downloads_are_off_unless_asked_for_on_their_own():
    assert (
        "raw.githubusercontent.com" not in BoxEgress("agents-user-ada", ("github",)).agent_hosts()
    )
    assert (
        "raw.githubusercontent.com"
        in BoxEgress("agents-user-ada", ("github-downloads",)).agent_hosts()
    )


# ---- the generator ----


class FakeKube:
    def __init__(self, logins):
        self.logins = logins  # namespace -> dict, or absent for a missing Secret
        self.files: dict[str, str] = {"gone.conf": "old", "gone.list": "old"}
        self.passwd_text = ""
        self.writes = []
        # The login shards, as the cluster makes them before sharding is switched on: empty. None is one not made.
        self.shards: list[dict[str, str] | None] = [{} for _ in range(PASSWD_SHARDS)]
        # `squid-reads`, as squid's wrapper writes it once it has loaded every login shard. None: not there.
        self.squid_reads_data: dict[str, str] | None = {"login-shards": str(PASSWD_SHARDS)}
        self.refused: set[int] = set()  # login shards this account may not read (403)

    def login(self, namespace):
        return dict(self.logins[namespace]) if namespace in self.logins else None

    def set_login(self, namespace, values):
        self.writes.append(("login", namespace))
        self.logins[namespace] = dict(values)

    def boxes_files(self):
        return dict(self.files)

    def patch_boxes_files(self, changes):
        self.writes.append(("files", sorted(changes)))
        for key, value in changes.items():
            if value is None:
                self.files.pop(key, None)
            else:
                self.files[key] = value

    def passwd(self):
        return self.passwd_text

    def set_passwd(self, text):
        self.writes.append(("passwd",))
        self.passwd_text = text

    def passwd_shard(self, n):
        if n in self.refused:
            raise HTTPError("u", 403, "forbidden", {}, None)
        if self.shards[n] is None:
            raise HTTPError("u", 404, "not found", {}, None)
        return dict(self.shards[n])

    def squid_reads(self):
        return None if self.squid_reads_data is None else dict(self.squid_reads_data)

    def passwd_shard_or_refused(self, n):
        if n in self.refused:
            return "refused"
        return self.passwd_shard_or_none(n)

    def passwd_shard_or_none(self, n):
        if n >= len(self.shards):
            return None
        return None if self.shards[n] is None else dict(self.shards[n])

    def patch_passwd_shard(self, n, changes):
        self.writes.append(("shard", n))
        for key, value in changes.items():
            if value is None:
                self.shards[n].pop(key, None)
            else:
                self.shards[n][key] = value


def fixed():
    n = count()
    return (lambda: f"pw{next(n):040d}"), (lambda: "abcdefghijklmnop")


def test_the_generator_makes_logins_writes_the_files_and_removes_a_gone_box():
    kube = FakeKube({"agents-user-ada": {}, "agents-user-bo": {}})
    boxes = [BoxEgress("agents-user-ada", ("github",), split=True), BoxEgress("agents-user-bo", ())]
    pw, salt = fixed()
    result = reconcile_once(kube, boxes, PROXY, pw, salt)
    assert (result.boxes, result.logins_made, result.skipped) == (2, 2, 0)
    ada = kube.logins["agents-user-ada"]
    # Only the keys P7 lets the generator write: the two URLs, each with its login in it.
    assert set(ada) == {"https_proxy", "ctl_https_proxy"}
    assert set(kube.logins["agents-user-bo"]) == {"https_proxy"}
    password = login_from_url(ada["https_proxy"], "box-ada", PROXY)
    ctl_password = login_from_url(ada["ctl_https_proxy"], "box-ada-ctl", PROXY)
    assert password and ctl_password and password != ctl_password
    hashes = passwd_hashes(kube.passwd_text)
    assert hashes["box-ada"] == sha512_crypt(password, "abcdefghijklmnop")
    assert hash_matches(ctl_password, hashes["box-ada-ctl"])
    assert set(kube.files) == {
        "ada.conf",
        "ada.list",
        "ada.ctl.list",
        "bo.conf",
        "bo.list",
        AI_PROVIDERS_LIST,
        AI_REFUSED_LIST,
    }  # gone.* removed
    lines = kube.passwd_text.splitlines()
    assert [line.split(":")[0] for line in lines] == ["box-ada", "box-ada-ctl", "box-bo"]
    assert all(line.split(":", 1)[1].startswith("$6$") for line in lines)
    assert password not in kube.passwd_text and ctl_password not in kube.passwd_text  # hashes only


def test_a_second_run_changes_nothing_so_squid_isnt_reloaded():
    kube = FakeKube({"agents-user-ada": {}, "agents-user-bo": {}})
    boxes = [BoxEgress("agents-user-ada", ()), BoxEgress("agents-user-bo", ())]
    reconcile_once(kube, boxes, PROXY)
    before = dict(kube.logins["agents-user-ada"])
    kube.writes.clear()
    result = reconcile_once(kube, boxes, PROXY)
    assert kube.writes == [] and result.logins_made == 0 and not result.passwd_changed
    assert (
        kube.logins["agents-user-ada"] == before
    )  # the box keeps its password and its HTTPS_PROXY


def test_unsplitting_a_box_removes_its_controller_login():
    kube = FakeKube({"agents-user-ada": {}})
    reconcile_once(kube, [BoxEgress("agents-user-ada", (), split=True)], PROXY)
    reconcile_once(kube, [BoxEgress("agents-user-ada", ())], PROXY)
    assert not any(k.startswith("ctl_") for k in kube.logins["agents-user-ada"])
    assert "box-ada-ctl" not in kube.passwd_text and "ada.ctl.list" not in kube.files


def test_a_box_without_its_login_secret_is_skipped_and_the_others_carry_on():
    kube = FakeKube({"agents-user-bo": {}})
    result = reconcile_once(
        kube, [BoxEgress("agents-user-ada", ()), BoxEgress("agents-user-bo", ())], PROXY
    )
    assert result.skipped == 1
    assert "ada.conf" not in kube.files and "bo.conf" in kube.files
    assert "box-ada" not in kube.passwd_text


def test_no_password_ever_reaches_a_log_line(caplog):
    kube = FakeKube({"agents-user-ada": {}})
    with caplog.at_level(logging.DEBUG):
        reconcile_once(kube, [BoxEgress("agents-user-ada", ("github",), split=True)], PROXY)

        class Broken(FakeKube):
            def set_login(self, namespace, values):
                raise RuntimeError(f"api down for {namespace}")

        reconcile_once(Broken({"agents-user-ada": {}}), [BoxEgress("agents-user-ada", ())], PROXY)
    login = kube.logins["agents-user-ada"]
    hashes = passwd_hashes(kube.passwd_text)
    for secret in (
        login_from_url(login["https_proxy"], "box-ada", PROXY),
        login_from_url(login["ctl_https_proxy"], "box-ada-ctl", PROXY),
        hashes["box-ada"],
        hashes["box-ada-ctl"],
        login["https_proxy"],
    ):
        assert secret not in caplog.text
        assert secret[:12] not in caplog.text
    assert "agents-user-ada" in caplog.text  # ids and counts are logged


# ---- the Kubernetes calls ----


SHARD_PATH_RE = re.compile(r"/secrets/(box-map|pool-map|box-owners|box-removals)-[0-9]+$")


class FakeCall:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        response = self.responses.get((method, path), {})
        if (method, path) not in self.responses and SHARD_PATH_RE.search(path):
            response = HTTPError(path, 403, "forbidden", None, None)  # today's cluster: no shards
        if isinstance(response, Exception):
            raise response
        return response


def test_the_api_touches_only_the_three_named_objects():
    call = FakeCall(
        {("GET", "/api/v1/namespaces/agents-user-ada/secrets/switch-proxy-login"): {"data": {}}}
    )
    api = EgressKubeApi(call)
    api.login("agents-user-ada")
    api.set_login("agents-user-ada", {"https_proxy": "http://box-ada:pw@h:1"})
    api.boxes_files()
    api.patch_boxes_files({"ada.conf": "x", "gone.conf": None})
    api.passwd()
    api.set_passwd("box-ada:$6$x$y\n")
    paths = {path for _, path, _ in call.calls}
    assert paths == {
        "/api/v1/namespaces/agents-user-ada/secrets/switch-proxy-login",
        "/api/v1/namespaces/egress-proxy/configmaps/squid-boxes",
        "/api/v1/namespaces/egress-proxy/secrets/squid-passwd",
    }
    assert {method for method, _, _ in call.calls} == {"GET", "PATCH"}
    assert (
        "PATCH",
        "/api/v1/namespaces/egress-proxy/configmaps/squid-boxes",
        {"data": {"ada.conf": "x", "gone.conf": None}},
    ) in call.calls


def test_a_missing_login_secret_reads_as_none_and_other_errors_raise():
    path = "/api/v1/namespaces/agents-user-ada/secrets/switch-proxy-login"
    assert (
        EgressKubeApi(FakeCall({("GET", path): HTTPError("u", 404, "x", {}, None)})).login(
            "agents-user-ada"
        )
        is None
    )
    with pytest.raises(HTTPError):
        EgressKubeApi(FakeCall({("GET", path): HTTPError("u", 403, "x", {}, None)})).login(
            "agents-user-ada"
        )
    with pytest.raises(ValueError):
        EgressKubeApi(FakeCall({})).login("kube-system")


def test_a_passing_api_error_keeps_the_box_on_its_current_list():
    kube = FakeKube({"agents-user-ada": {}, "agents-user-bo": {}})
    boxes = [BoxEgress("agents-user-ada", ("github",)), BoxEgress("agents-user-bo", ())]
    reconcile_once(kube, boxes, PROXY)
    files, passwd = dict(kube.files), kube.passwd_text

    class Flaky(FakeKube):
        def login(self, namespace):
            if namespace == "agents-user-ada":
                raise TimeoutError("api slow")
            return super().login(namespace)

    flaky = Flaky(kube.logins)
    flaky.files, flaky.passwd_text = dict(files), passwd
    result = reconcile_once(flaky, boxes, PROXY)
    assert result.skipped == 1
    assert (
        flaky.files == files and flaky.passwd_text == passwd
    )  # ada not cut off, nothing rewritten


def test_the_loop_rereads_the_files_and_a_refused_file_changes_nothing(caplog):
    kube = FakeKube({"agents-user-ada": {}})
    loads = iter(
        [
            [BoxEgress("agents-user-ada", ())],
            EgressConfigError("agents-user-ada: an extra is not a host name"),
        ]
    )

    def load():
        value = next(loads)
        if isinstance(value, Exception):
            raise value
        return value

    passes = iter([False, False, True])
    from switch_hosted_controller.egress_lists import run

    kube.squid_reads_data = None  # squid reads no login shards: the shared layout
    run(kube, load, PROXY, stop=lambda: next(passes), sleep=lambda s: None)
    writes = len(kube.writes)
    assert writes > 0 and "_groups.conf" in kube.files
    assert "refused, nothing changed" in caplog.text


# ---- the gate's own login ----


def test_the_gate_gets_its_own_login_with_only_its_listed_hosts(tmp_path):
    from switch_hosted_controller.egress_lists import GATE_NAMESPACE

    boxes = load_egress(write(tmp_path, {"_gate": {"hosts": ["pypi.org"]}}), BOXES, ())
    gate = next(b for b in boxes if b.namespace == GATE_NAMESPACE)
    assert gate.user == "gate-check" and gate.agent_hosts() == ["pypi.org"]
    files = box_files(gate)
    assert set(files) == {"_gate.conf", "_gate.list"}
    assert "acl b__gate proxy_auth gate-check" in files["_gate.conf"]
    assert files["_gate.list"] == "pypi.org\n"  # no base, no providers: only what its check needs
    kube = FakeKube({GATE_NAMESPACE: {}, "agents-user-ada": {}, "agents-user-bo": {}})
    reconcile_once(kube, boxes, PROXY)
    assert kube.logins[GATE_NAMESPACE]["https_proxy"].startswith("http://gate-check:")


@pytest.mark.parametrize(
    "gate",
    [
        {},
        {"hosts": []},
        {"hosts": ["not a host"]},
        {"hosts": ["a.org"], "extra": 1},
        [],
        {"hosts": [f"h{i}.org" for i in range(11)]},
    ],
)
def test_a_bad_gate_entry_is_refused(tmp_path, gate):
    with pytest.raises(EgressConfigError):
        load_egress(write(tmp_path, {"_gate": gate}), BOXES, ())


def test_the_api_may_write_the_gates_login_and_nothing_else_outside_box_namespaces():
    call = FakeCall({})
    EgressKubeApi(call).login("switch-node-gate")
    assert call.calls[0][1] == "/api/v1/namespaces/switch-node-gate/secrets/switch-proxy-login"
    with pytest.raises(ValueError):
        EgressKubeApi(call).login("egress-proxy")


# ---- the box template check ----


def env(name, key, secret="switch-proxy-login"):
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


GOOD_SPLIT = {
    "containers": [
        {
            "name": "agents",
            "env": [env("HTTPS_PROXY", "https_proxy"), env("https_proxy", "https_proxy")],
        },
        {"name": "controller", "env": [env("SWITCH_CONTROLLER_GATEWAY_PROXY", "ctl_https_proxy")]},
    ]
}


def test_a_well_formed_box_template_passes():
    from switch_hosted_controller.egress_lists import check_box_pod_spec

    assert check_box_pod_spec(GOOD_SPLIT, split=True) == []
    unsplit = {"containers": [{"name": "box", "env": [env("HTTPS_PROXY", "https_proxy")]}]}
    assert check_box_pod_spec(unsplit, split=False) == []


@pytest.mark.parametrize(
    ("spec", "split", "says"),
    [
        (
            {"containers": [{"name": "agents", "env": [env("X", "ctl_https_proxy")]}]},
            True,
            "controller's login",
        ),
        (
            {
                "containers": [
                    {"name": "agents", "envFrom": [{"secretRef": {"name": "switch-proxy-login"}}]}
                ]
            },
            False,
            "envFrom",
        ),
        (
            {
                "volumes": [{"name": "v", "secret": {"secretName": "switch-proxy-login"}}],
                "containers": [],
            },
            False,
            "mounts",
        ),
        (
            {
                "volumes": [
                    {
                        "name": "v",
                        "projected": {"sources": [{"secret": {"name": "switch-proxy-login"}}]},
                    }
                ],
                "containers": [],
            },
            False,
            "mounts",
        ),
        (
            {"containers": [{"name": "agents", "env": [env("P", "password")]}]},
            False,
            "no container may take",
        ),
        (
            {"containers": [{"name": "controller", "env": [env("P", "ctl_https_proxy")]}]},
            False,
            "isn't split",
        ),
        (
            {
                "initContainers": [{"name": "init", "env": [env("P", "ctl_https_proxy")]}],
                "containers": [],
            },
            True,
            "controller's login",
        ),
    ],
)
def test_the_template_check_refuses_every_way_a_container_could_get_the_wrong_login(
    spec, split, says
):
    from switch_hosted_controller.egress_lists import check_box_pod_spec

    problems = check_box_pod_spec(spec, split)
    assert problems and any(says in p for p in problems), problems


def test_the_template_check_command_reads_a_rendered_statefulset(tmp_path, capsys):
    from switch_hosted_controller.egress_lists import check_template_main

    good = tmp_path / "good.json"
    good.write_text(json.dumps({"kind": "StatefulSet", "spec": {"template": {"spec": GOOD_SPLIT}}}))
    assert check_template_main([str(good), "--split"]) == 0
    assert check_template_main([str(good)]) == 1  # the controller's key on a box that isn't split
    assert "REFUSE" in capsys.readouterr().err


@pytest.mark.parametrize(
    "env",
    [
        {"name": "GITHUB_TOKEN", "value": "ghp_x"},
        {"name": "DB_PASSWORD", "value": "x"},
        {"name": "anthropic_api_key", "value": "sk-x"},
        {"name": "CLIENT_SECRET", "value": "x"},
        {"name": "HTTPS_PROXY", "value": "http://box-ada:pw@squid.egress-proxy.svc:3128"},
        {"name": "https_proxy", "value": "http://u:p@h:1"},
    ],
)
def test_the_template_check_refuses_a_credential_as_a_plain_value(env):
    from switch_hosted_controller.egress_lists import check_box_pod_spec

    problems = check_box_pod_spec({"containers": [{"name": "agents", "env": [env]}]}, split=False)
    assert problems and "plain value" in problems[0]


def test_a_proxy_without_a_login_and_references_are_fine():
    from switch_hosted_controller.egress_lists import check_box_pod_spec

    spec = {
        "containers": [
            {
                "name": "agents",
                "env": [
                    {"name": "HTTPS_PROXY", "value": "http://squid.egress-proxy.svc:3128"},
                    {"name": "NO_PROXY", "value": "10.0.0.1,.svc,.cluster.local,localhost"},
                    {
                        "name": "GITHUB_TOKEN",
                        "valueFrom": {"secretKeyRef": {"name": "other", "key": "t"}},
                    },
                    {"name": "EMPTY_KEY", "value": ""},
                ],
            }
        ]
    }
    assert check_box_pod_spec(spec, split=False) == []


# ---- step 2, in the cluster: P7's two keys, the API reads, split by default (A1's blocker) ----


def test_a_login_is_kept_while_its_url_and_squids_hash_agree():
    kube = FakeKube({"agents-user-ada": {}})
    box = [BoxEgress("agents-user-ada", (), split=True)]
    reconcile_once(kube, box, PROXY)
    before = dict(kube.logins["agents-user-ada"])
    kube.writes.clear()
    reconcile_once(kube, box, PROXY)
    assert kube.writes == [] and kube.logins["agents-user-ada"] == before


@pytest.mark.parametrize(
    "damage", ["no_line", "other_hash", "not_6", "other_user_url", "other_proxy"]
)
def test_a_login_that_doesnt_check_out_is_replaced_not_reused(damage):
    """A stale or missing `squid-passwd` line, or a URL that isn't ours, gets a new login."""
    kube = FakeKube({"agents-user-ada": {}})
    box = [BoxEgress("agents-user-ada", ())]
    reconcile_once(kube, box, PROXY)
    url = kube.logins["agents-user-ada"]["https_proxy"]
    if damage == "no_line":
        kube.passwd_text = ""
    elif damage == "other_hash":
        kube.passwd_text = f"box-ada:{sha512_crypt('something-else', 'abcdefghijklmnop')}\n"
    elif damage == "not_6":
        kube.passwd_text = "box-ada:$1$abc$def\n"
    elif damage == "other_user_url":
        kube.logins["agents-user-ada"]["https_proxy"] = url.replace("box-ada:", "box-bo:")
    else:
        kube.logins["agents-user-ada"]["https_proxy"] = url.replace(PROXY, "evil.example:3128")
    result = reconcile_once(kube, box, PROXY)
    new_url = kube.logins["agents-user-ada"]["https_proxy"]
    assert result.logins_made == 1 and new_url != url
    password = login_from_url(new_url, "box-ada", PROXY)
    assert hash_matches(password, passwd_hashes(kube.passwd_text)["box-ada"])


def test_an_older_eight_key_secret_keeps_its_url_and_loses_the_rest():
    """A Secret an older generator filled: the URL stays (so the box's HTTPS_PROXY doesn't change), and the
    username, password and hash keys P7 doesn't allow are removed."""
    password = "a" * 43
    url = f"http://box-ada:{password}@{PROXY}"
    line_hash = sha512_crypt(password, "abcdefghijklmnop")
    kube = FakeKube(
        {
            "agents-user-ada": {
                "username": "box-ada",
                "password": password,
                "hash": line_hash,
                "https_proxy": url,
            }
        }
    )
    kube.passwd_text = f"box-ada:{line_hash}\n"
    reconcile_once(kube, [BoxEgress("agents-user-ada", ())], PROXY)
    assert kube.logins["agents-user-ada"] == {"https_proxy": url}
    assert passwd_hashes(kube.passwd_text) == {"box-ada": line_hash}


def test_hash_matches_reads_the_hashs_own_salt_at_the_default_cost_only():
    assert hash_matches("Hello world!", sha512_crypt("Hello world!", "saltstring"))
    assert hash_matches("Hello world!", sha512_crypt("Hello world!", "saltstring", rounds=5000))
    # Any other cost is not trusted (a tampered line could stall every pass), so it never matches.
    assert not hash_matches(
        "Hello world!", sha512_crypt("Hello world!", "saltstring", rounds=10000)
    )
    assert not hash_matches("Hello world!", "$6$rounds=999999999$saltstring$x")
    assert not hash_matches("Hello world", sha512_crypt("Hello world!", "saltstring"))
    for bad in ("", "x", "$1$a$b", "$6$rounds=x$a$b", "$6$a"):
        assert not hash_matches("Hello world!", bad)


def test_login_from_url_takes_only_our_exact_form():
    assert login_from_url(f"http://box-ada:pw-1_x@{PROXY}", "box-ada", PROXY) == "pw-1_x"
    for bad in (
        None,
        3,
        f"http://box-ada:@{PROXY}",
        f"http://box-ada:p w@{PROXY}",
        f"http://box-ada:pw@{PROXY}/x",
        f"https://box-ada:pw@{PROXY}",
        f"http://box-adam:pw@{PROXY}",
    ):
        assert login_from_url(bad, "box-ada", PROXY) is None


def test_a_box_with_no_entry_is_split_by_default_and_an_entry_can_say_otherwise():
    ada, bo = parse_egress(
        json.dumps({"agents-user-bo": {"split": False}}), BOXES, (), default_split=True
    )
    assert ada.split and not bo.split
    kube = FakeKube({"agents-user-ada": {}, "agents-user-bo": {}})
    reconcile_once(kube, [ada, bo], PROXY)
    # Template v2.3's controller reads ctl_https_proxy: a provisioned box gets it with no entry of its own.
    assert set(kube.logins["agents-user-ada"]) == {"https_proxy", "ctl_https_proxy"}
    assert set(kube.logins["agents-user-bo"]) == {"https_proxy"}
    # The default can be turned off.
    ada, bo = parse_egress("{}", BOXES, (), default_split=False)
    assert not ada.split and not bo.split


def test_empty_settings_give_every_box_the_defaults():
    ada, bo = parse_egress("{}", BOXES, ("github",), default_split=True)
    assert ada == BoxEgress("agents-user-ada", ("github",), split=True)
    assert bo == BoxEgress("agents-user-bo", ("github",), split=True)


def test_settings_that_arent_json_are_refused():
    with pytest.raises(EgressConfigError):
        parse_egress("{not json", BOXES, ())


def _b64(text):
    import base64

    return base64.b64encode(text.encode()).decode()


BOX_MAP_PATH = "/api/v1/namespaces/switch-hosted/secrets/box-map"
SETTINGS_PATH = "/api/v1/namespaces/egress-lists/secrets/egress-settings"


def test_the_box_map_is_read_by_name_through_the_api():
    call = FakeCall(
        {
            ("GET", BOX_MAP_PATH): {
                "data": {
                    "11111111-1111-1111-1111-111111111111": _b64("agents-user-ada"),
                    "22222222-2222-2222-2222-222222222222": _b64("agents-user-bo\n"),
                }
            }
        }
    )
    assert EgressKubeApi(call).box_map() == BOXES
    assert call.calls == [("GET", BOX_MAP_PATH, None), ("GET", BOX_MAP_PATH + "-1", None)]


@pytest.mark.parametrize(
    "data",
    [
        {"not-a-machine": _b64("agents-user-ada")},
        {"11111111-1111-1111-1111-111111111111": _b64("kube-system")},
        {
            "11111111-1111-1111-1111-111111111111": _b64("agents-user-ada"),
            "22222222-2222-2222-2222-222222222222": _b64("agents-user-ada"),
        },
        {"11111111-1111-1111-1111-111111111111": "not base64!"},
    ],
)
def test_a_bad_box_map_is_refused_whole(data):
    with pytest.raises(EgressConfigError):
        EgressKubeApi(FakeCall({("GET", BOX_MAP_PATH): {"data": data}})).box_map()


def test_the_settings_are_read_by_name_and_must_hold_one_key():
    call = FakeCall({("GET", SETTINGS_PATH): {"data": {"egress.json": _b64("{}")}}})
    assert EgressKubeApi(call).settings() == "{}"
    assert call.calls == [("GET", SETTINGS_PATH, None)]
    for data in ({}, {"egress.json": _b64("{}"), "other": _b64("x")}, {"other": _b64("{}")}):
        with pytest.raises(EgressConfigError):
            EgressKubeApi(FakeCall({("GET", SETTINGS_PATH): {"data": data}})).settings()


@pytest.mark.parametrize("code", [403, 404])
def test_an_unreadable_box_map_or_settings_writes_nothing(caplog, code):
    """A 403 or 404 on either read logs, and nothing is written that pass."""
    from switch_hosted_controller.egress_lists import run

    for path in (BOX_MAP_PATH, SETTINGS_PATH):
        responses = {
            ("GET", BOX_MAP_PATH): {
                "data": {"11111111-1111-1111-1111-111111111111": _b64("agents-user-ada")}
            },
            ("GET", SETTINGS_PATH): {"data": {"egress.json": _b64("{}")}},
        }
        responses[("GET", path)] = HTTPError("u", code, "x", {}, None)
        call = FakeCall(responses)
        api = EgressKubeApi(call)
        passes = iter([False, True])
        with caplog.at_level(logging.ERROR):
            run(
                api,
                lambda: parse_egress(api.settings(), api.box_map(), (), True),
                PROXY,
                stop=lambda: next(passes),
                sleep=lambda s: None,
            )
        assert {method for method, _, _ in call.calls} == {"GET"}  # no PATCH at all
        assert "refused, nothing changed" in caplog.text
        caplog.clear()


def test_main_uses_the_fresh_token_client_and_reads_through_the_api(tmp_path, monkeypatch):
    from switch_hosted_controller import egress_lists, workers_main

    (tmp_path / "token").write_text("t1")
    (tmp_path / "ca.crt").write_text("x")
    monkeypatch.setattr(workers_main.ssl, "create_default_context", lambda cafile=None: object())
    seen = {}

    def fake_run(kube, load, proxy, stop, load_rules):  # no layout: it follows what squid reads
        seen["kube"], seen["proxy"] = kube, proxy

    monkeypatch.setattr(egress_lists, "run", fake_run)
    monkeypatch.setattr(egress_lists.signal, "signal", lambda *a: None)
    env = {"KUBERNETES_SERVICE_HOST": "10.100.0.1"}
    assert egress_lists.main(env, sa_dir=tmp_path) == 0
    assert isinstance(seen["kube"]._call.__self__, workers_main.InClusterKubeApi)
    assert seen["proxy"] == "squid.egress-proxy.svc:3128"
    assert not hasattr(egress_lists, "ENV_LAYOUT") and not hasattr(egress_lists, "layout_from_env")


def test_the_fresh_token_client_rereads_a_rotated_token(tmp_path, monkeypatch):
    from switch_hosted_controller import box_scaler, workers_main

    token = tmp_path / "token"
    token.write_text("first")
    monkeypatch.setattr(workers_main.ssl, "create_default_context", lambda cafile=None: object())
    sent = []

    def call(self, method, path, *a, **k):  # type: ignore[no-untyped-def]
        sent.append(self._token)
        if path.rsplit("/", 1)[-1].startswith("box-map-"):
            raise HTTPError(path, 404, "not found", {}, None)  # no shard made yet
        return {}

    monkeypatch.setattr(box_scaler.KubeApi, "_call", call)
    api = workers_main.InClusterKubeApi("https://10.100.0.1:443", token, "ca")
    EgressKubeApi(api._call).box_map()
    first = len(sent)
    token.write_text("second")
    EgressKubeApi(api._call).box_map()
    assert set(sent[:first]) == {"first"} and set(sent[first:]) == {"second"}


@pytest.mark.parametrize(
    "env",
    [
        {"KUBERNETES_SERVICE_HOST": "10.100.0.1", "SWITCH_EGRESS_DEFAULT_SPLIT": "yes"},
        {"SWITCH_EGRESS_DEFAULT_SPLIT": "true"},  # not in a cluster
        {"KUBERNETES_SERVICE_HOST": "10.100.0.1", "SWITCH_EGRESS_PROXY": "not a proxy"},
    ],
)
def test_main_refuses_to_start_on_a_bad_setting(tmp_path, env):
    from switch_hosted_controller import egress_lists

    assert egress_lists.main(env, sa_dir=tmp_path) == 2


def test_an_entry_without_split_takes_the_default():
    ada, _ = parse_egress(
        json.dumps({"agents-user-ada": {"parts": []}}), BOXES, (), default_split=True
    )
    assert ada.split
    ada, _ = parse_egress(
        json.dumps({"agents-user-ada": {"parts": []}}), BOXES, (), default_split=False
    )
    assert not ada.split


def test_split_is_on_unless_the_setting_turns_it_off():
    from switch_hosted_controller.egress_lists import default_split_from_env

    assert default_split_from_env({}) is True
    assert default_split_from_env({"SWITCH_EGRESS_DEFAULT_SPLIT": "true"}) is True
    assert default_split_from_env({"SWITCH_EGRESS_DEFAULT_SPLIT": "false"}) is False


def test_a_box_map_value_with_stray_characters_is_refused():
    """Strict base64: a value with a character outside the alphabet is refused, not quietly cleaned up."""
    value = _b64("agents-user-ada")
    data = {"11111111-1111-1111-1111-111111111111": value[:4] + "!" + value[4:]}
    with pytest.raises(EgressConfigError):
        EgressKubeApi(FakeCall({("GET", BOX_MAP_PATH): {"data": data}})).box_map()


def test_set_login_sends_each_old_key_as_null_beside_the_two_urls():
    """The real PATCH body clears an older generator's keys, so after the patch the Secret holds only what P7
    allows. Without the nulls a merge patch would leave them, and P7 would refuse it."""
    path = "/api/v1/namespaces/agents-user-ada/secrets/switch-proxy-login"
    old = {k: _b64("old") for k in ("username", "password", "hash", "ctl_username", "https_proxy")}
    call = FakeCall({("GET", path): {"data": old}})
    values = {
        "https_proxy": f"http://box-ada:a@{PROXY}",
        "ctl_https_proxy": f"http://box-ada-ctl:b@{PROXY}",
    }
    EgressKubeApi(call).set_login("agents-user-ada", values)
    method, patched, body = call.calls[-1]
    assert (method, patched) == ("PATCH", path)
    assert body == {
        "data": {
            "https_proxy": _b64(values["https_proxy"]),
            "ctl_https_proxy": _b64(values["ctl_https_proxy"]),
            "username": None,
            "password": None,
            "hash": None,
            "ctl_username": None,
        }
    }


# ---- the short check: a change reaches squid's files within seconds ----


class NoShards:
    """A cluster that never had the sharded layout: no login shard to read, and squid says nothing of them."""

    def passwd_shard_or_none(self, n):
        return None

    def squid_reads(self):
        return None


def _clocked_run(monkeypatch, loads, fail_passes=()):
    """`run` on a fake clock that moves 3 s each check; returns the times full passes ran."""
    from switch_hosted_controller import egress_lists

    clock = {"now": 0.0}
    passes: list[float] = []
    calls = {"n": 0}

    def fake_reconcile(kube, boxes, proxy, rules, layout, cache=None):
        calls["n"] += 1
        if calls["n"] in fail_passes:
            raise RuntimeError("API down")
        passes.append(clock["now"])

    monkeypatch.setattr(egress_lists, "reconcile_once", fake_reconcile)
    loads = list(loads)

    def load():
        return loads.pop(0) if len(loads) > 1 else loads[0]

    def sleep(seconds):
        clock["now"] += seconds

    egress_lists.run(
        NoShards(),  # type: ignore[arg-type]
        load,
        PROXY,
        stop=lambda: clock["now"] >= 66,
        sleep=sleep,
        clock=lambda: clock["now"],
    )
    return passes


def test_an_unchanged_map_gets_a_full_pass_only_each_interval(monkeypatch):
    ada = [BoxEgress("agents-user-ada", ())]
    assert _clocked_run(monkeypatch, [ada]) == [0.0, 30.0, 60.0]


def test_a_new_or_removed_box_gets_a_full_pass_at_the_next_check(monkeypatch):
    ada = [BoxEgress("agents-user-ada", ())]
    both = ada + [BoxEgress("agents-user-bob", ())]
    # bob appears at the 3rd check (6 s) and is removed at the 5th (12 s).
    passes = _clocked_run(monkeypatch, [ada, ada, both, both, ada])
    assert passes[:3] == [0.0, 6.0, 12.0]


def test_a_failed_pass_backs_off_then_recovers(monkeypatch, caplog):
    ada = [BoxEgress("agents-user-ada", ())]
    passes = _clocked_run(monkeypatch, [ada], fail_passes=(1, 2, 3))
    # Fails at 0, retried at 3 (+3), 9 (+6), then succeeds at 21 (+12); then each interval.
    assert passes == [21.0, 51.0]
    assert caplog.text.count("pass failed") == 3


def test_a_refused_map_is_logged_once_per_interval_not_every_check(monkeypatch, caplog):
    from switch_hosted_controller import egress_lists

    clock = {"now": 0.0}

    def load():
        raise EgressConfigError("box-map: an entry is not a user box namespace")

    def sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(egress_lists, "reconcile_once", lambda *a, **k: pytest.fail("no pass"))
    egress_lists.run(
        NoShards(),  # type: ignore[arg-type]
        load,
        PROXY,
        stop=lambda: clock["now"] >= 66,
        sleep=sleep,
        clock=lambda: clock["now"],
    )
    assert caplog.text.count("refused, nothing changed") == 3  # at 0, 30 and 60 s


# ---- the open web (SWITCH_EGRESS_OPEN) ----


def _conf(box):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.egress_lists import box_files

    files = box_files(box)
    return files, files[f"{box.box_id}.conf"].splitlines()


def test_an_open_split_box_reaches_any_host_but_the_ai_providers_and_its_controller_keeps_its_list():
    box = BoxEgress("agents-user-ada", ("github",), split=True, open_web=True)
    files, conf = _conf(box)
    assert "http_access allow b_ada" in conf
    deny = conf.index("http_access deny b_ada ai_ada")
    assert deny < conf.index("http_access allow b_ada")  # the AI providers are refused first
    # Google's token endpoint is left to the agents: their own Antigravity renews its login there.
    assert 'acl ai_ada dstdomain -n "/etc/squid/boxes/_ai-refused.list"' in conf
    assert reached(files, "ai_ada") == set(PARTS["ai-providers"]) - {"oauth2.googleapis.com"}
    assert "ada.list" not in files  # no list limits the agents
    # The controller's login is unchanged.
    assert sorted(reached(files, "lc_ada")) == box.ctl_hosts()
    assert "http_access allow CONNECT c_ada lc_ada" in conf


def test_an_open_unsplit_box_keeps_its_ai_providers_on_its_own_login():
    """An unsplit box has no controller login: its agents call the AI providers themselves, as today."""
    _, conf = _conf(BoxEgress("agents-user-ada", (), split=False, open_web=True))
    assert "http_access allow b_ada" in conf and not any(" ai_" in line for line in conf)


def test_with_the_open_web_off_a_box_is_exactly_as_before():
    from switch_hosted_controller.egress_lists import box_files

    before = BoxEgress("agents-user-ada", ("github",), split=True)
    files = box_files(before)
    assert files["ada.list"].split() == before.agent_hosts()
    assert "http_access allow CONNECT b_ada l_ada" in files["ada.conf"]
    assert "http_access allow b_ada\n" not in files["ada.conf"]


def test_the_open_setting_reaches_every_box_with_a_login_but_never_the_gate():
    from switch_hosted_controller.egress_lists import GATE_NAMESPACE, parse_egress

    settings = json.dumps({"_gate": {"hosts": ["pypi.org"]}, "agents-user-ada": {"parts": []}})
    listed = {
        b.namespace: b for b in parse_egress(settings, BOXES, ("github",), True, open_web=True)
    }
    assert listed[GATE_NAMESPACE].open_web is False and listed[GATE_NAMESPACE].fixed_hosts == (
        "pypi.org",
    )
    assert all(b.open_web for n, b in listed.items() if n != GATE_NAMESPACE)
    # Parts are still checked, so a setting that's wrong today is still refused.
    with pytest.raises(EgressConfigError):
        parse_egress(
            json.dumps({"agents-user-ada": {"parts": ["everything"]}}),
            BOXES,
            (),
            True,
            open_web=True,
        )


def test_the_open_setting_is_true_or_false_and_off_when_unset():
    from switch_hosted_controller.egress_lists import open_web_from_env

    assert open_web_from_env({}) is False
    assert open_web_from_env({"SWITCH_EGRESS_OPEN": "true"}) is True
    assert open_web_from_env({"SWITCH_EGRESS_OPEN": "false"}) is False
    with pytest.raises(EgressConfigError):
        open_web_from_env({"SWITCH_EGRESS_OPEN": "yes"})


def test_main_reads_the_open_setting_and_refuses_a_bad_one(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    from switch_hosted_controller import egress_lists, workers_main

    (tmp_path / "token").write_text("t1")
    (tmp_path / "ca.crt").write_text("x")
    monkeypatch.setattr(workers_main.ssl, "create_default_context", lambda cafile=None: object())
    monkeypatch.setattr(egress_lists, "run", lambda kube, load, proxy, stop, load_rules: None)
    monkeypatch.setattr(egress_lists.signal, "signal", lambda *a: None)
    env = {"KUBERNETES_SERVICE_HOST": "10.100.0.1", "SWITCH_EGRESS_OPEN": "maybe"}
    assert egress_lists.main(env, sa_dir=tmp_path) == 2
    assert egress_lists.main({**env, "SWITCH_EGRESS_OPEN": "true"}, sa_dir=tmp_path) == 0


# ---- box-keyed boxes (warm pool): no login until their owner's settings are read ----


def test_a_box_keyed_box_gets_no_login_never_the_defaults():
    from switch_hosted_controller.egress_lists import parse_egress

    boxes = {
        "11111111-1111-1111-1111-111111111111": "agents-user-ada",
        "22222222-2222-2222-2222-222222222222": "agents-box-k1-00000000000000aa",
    }
    listed = parse_egress("{}", boxes, ("github",), True)
    assert [b.namespace for b in listed] == [
        "agents-user-ada"
    ]  # a person-keyed box keeps the defaults, as before


def test_settings_keyed_by_a_box_keyed_name_are_refused():
    from switch_hosted_controller.egress_lists import parse_egress

    boxes = {"22222222-2222-2222-2222-222222222222": "agents-box-k1-00000000000000aa"}
    with pytest.raises(EgressConfigError):
        parse_egress(json.dumps({"agents-box-k1-00000000000000aa": {"parts": []}}), boxes, (), True)


# ---- the starter's one-key login check is the only mount of the login Secret allowed ----


def _starter_pod(**change):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.egress_lists import LOGIN_CHECK_VOLUME

    pod = {
        "initContainers": [
            {
                "name": "starter",
                "volumeMounts": [
                    {"name": "login-check", "mountPath": "/etc/switch/login", "readOnly": True}
                ],
            }
        ],
        "containers": [{"name": "controller"}, {"name": "agents"}],
        "volumes": [json.loads(json.dumps(LOGIN_CHECK_VOLUME))],
    }
    for fn in change.values():
        fn(pod)
    return pod


def test_the_starters_login_check_is_allowed():
    from switch_hosted_controller.egress_lists import check_box_pod_spec

    assert check_box_pod_spec(_starter_pod(), split=True) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["volumes"][0]["secret"]["items"].append(
            {"key": "ctl_https_proxy", "path": "c"}
        ),
        lambda p: p["volumes"][0]["secret"].pop("items"),  # the whole Secret
        lambda p: (
            p["containers"][0]
            .setdefault("volumeMounts", [])
            .append({"name": "login-check", "mountPath": "/x", "readOnly": True})
        ),
        lambda p: p["initContainers"][0]["volumeMounts"][0].update(readOnly=False),
        lambda p: p["initContainers"][0].update(name="other"),
        lambda p: p["volumes"].append(
            {"name": "again", "secret": {"secretName": "switch-proxy-login"}}
        ),
    ],
)
def test_any_other_mount_of_the_login_secret_is_refused(change):  # type: ignore[no-untyped-def]
    from switch_hosted_controller.egress_lists import check_box_pod_spec

    assert check_box_pod_spec(_starter_pod(c=change), split=True) != []


# ---- step 5: a box-keyed box takes its owner's settings (box-owners) ----

BK = "agents-box-k1-00000000000000aa"
OWNER = "k1-0123456789abcdef"
BOXES_BK = {"22222222-2222-2222-2222-222222222222": BK}


def test_an_owner_with_saved_settings_gives_their_settings():
    from switch_hosted_controller.egress_lists import parse_egress

    settings = json.dumps(
        {f"agents-user-{OWNER}": {"parts": [], "extras": ["example.org"], "split": True}}
    )
    (box,) = parse_egress(settings, BOXES_BK, ("github",), True, owners={BK: OWNER})
    assert box.namespace == BK and box.parts == () and box.extras == ("example.org",) and box.split


def test_an_owner_without_saved_settings_gets_the_defaults():
    from switch_hosted_controller.egress_lists import parse_egress

    (box,) = parse_egress("{}", BOXES_BK, ("github",), True, owners={BK: OWNER})
    assert box.parts == ("github",) and box.split


def test_no_box_owners_entry_gives_no_login():
    from switch_hosted_controller.egress_lists import parse_egress

    assert parse_egress("{}", BOXES_BK, ("github",), True, owners={}) == []
    assert parse_egress("{}", BOXES_BK, ("github",), True, owners={BK: "not-a-keyed-id"}) == []


def test_a_person_keyed_box_keeps_its_namespace_keyed_settings_never_the_defaults():
    from switch_hosted_controller.egress_lists import parse_egress

    person = f"agents-user-{OWNER}"
    boxes = {"11111111-1111-1111-1111-111111111111": person, **BOXES_BK}
    settings = json.dumps({person: {"parts": [], "split": True}})
    listed = {
        b.namespace: b for b in parse_egress(settings, boxes, ("github",), True, owners={BK: OWNER})
    }
    assert (
        listed[person].parts == () and listed[BK].parts == ()
    )  # the same person's setting, on both boxes


def test_settings_for_someone_with_no_box_at_all_are_still_refused():
    from switch_hosted_controller.egress_lists import parse_egress

    with pytest.raises(EgressConfigError):
        parse_egress(
            json.dumps({"agents-user-k1-ffffffffffffffff": {"parts": []}}),
            BOXES_BK,
            (),
            True,
            owners={BK: OWNER},
        )


def test_a_box_keyed_boxs_squid_id_is_the_box_never_the_person():
    box = BoxEgress(BK, ())
    assert box.box_id == "box-k1-00000000000000aa"
    assert OWNER not in box.box_id and OWNER not in box.user
    person = BoxEgress(f"agents-user-{OWNER}", ())
    assert person.box_id == OWNER  # unchanged for a person-keyed box
    assert box.user != person.user


def test_box_owners_is_read_by_name_and_a_bad_entry_is_skipped_alone(caplog):
    from switch_hosted_controller.egress_lists import EgressKubeApi

    path = ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-owners")
    assert EgressKubeApi(FakeCall({path: {"data": {BK: _b64(OWNER)}}})).box_owners() == {BK: OWNER}
    other = "agents-box-k1-00000000000000bb"
    secret_looking = "not-an-id-" + "x" * 20
    for bad in ({"agents-user-ada": _b64(OWNER)}, {other: _b64(secret_looking)}, {"???": _b64("")}):
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            got = EgressKubeApi(FakeCall({path: {"data": {BK: _b64(OWNER), **bad}}})).box_owners()
        assert got == {BK: OWNER}  # the good entry stays
        assert "box-owners ALERT" in caplog.text
        assert (
            secret_looking not in caplog.text and OWNER not in caplog.text
        )  # values are never logged


def test_a_bad_box_owners_entry_drops_only_that_boxs_egress():
    """One bad entry in the add-only list takes away that box's login, and leaves every other box's alone."""
    from switch_hosted_controller.egress_lists import EgressKubeApi, box_files, parse_egress

    other = "agents-box-k1-00000000000000bb"
    person = f"agents-user-{OWNER}"
    boxes = {
        "11111111-1111-1111-1111-111111111111": person,
        "22222222-2222-2222-2222-222222222222": BK,
        "33333333-3333-3333-3333-333333333333": other,
    }
    path = ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-owners")
    owners = EgressKubeApi(
        FakeCall({path: {"data": {BK: _b64(OWNER), other: _b64("bad owner")}}})
    ).box_owners()
    for open_web in (False, True):
        listed = parse_egress("{}", boxes, ("github",), True, open_web, owners)
        assert {b.namespace for b in listed} == {
            person,
            BK,
        }  # no login for the bad entry's box only
        for box in listed:
            assert "00000000000000bb" not in "".join(box_files(box).values())


def test_with_the_open_web_an_owned_box_keyed_box_is_open_and_an_unowned_one_gets_nothing():
    from switch_hosted_controller.egress_lists import parse_egress

    (box,) = parse_egress("{}", BOXES_BK, ("github",), True, open_web=True, owners={BK: OWNER})
    assert box.open_web and box.namespace == BK
    assert parse_egress("{}", BOXES_BK, ("github",), True, open_web=True, owners={}) == []


# ---- boxes the scaler holds without a proxy login (`egress-held`) ----

HELD_PATH = ("GET", "/api/v1/namespaces/switch-hosted/configmaps/egress-held")


def test_egress_held_is_read_by_name_and_a_key_not_a_box_namespace_is_skipped(caplog):
    from switch_hosted_controller.egress_lists import EgressKubeApi

    api = EgressKubeApi(FakeCall({HELD_PATH: {"data": {BK: "", "kube-system": ""}}}))
    with caplog.at_level(logging.ERROR):
        assert api.egress_held() == {BK}
    assert "egress-held ALERT" in caplog.text


@pytest.mark.parametrize(
    "error", [HTTPError("u", 404, "x", None, None), HTTPError("u", 403, "x", None, None), OSError()]
)
def test_egress_held_unreadable_or_missing_keeps_every_login_and_alerts(error, caplog):
    from switch_hosted_controller.egress_lists import EgressKubeApi, without_held

    with caplog.at_level(logging.ERROR):
        held = EgressKubeApi(FakeCall({HELD_PATH: error})).egress_held()
    assert held is None and "egress-held ALERT" in caplog.text
    boxes = [BoxEgress(BK, ()), BoxEgress("agents-user-ada", ())]
    assert without_held(boxes, held) == boxes  # fail open


def test_a_held_box_gets_no_login_and_no_squid_include_and_others_are_untouched():
    from switch_hosted_controller.egress_lists import parse_egress, without_held

    person = f"agents-user-{OWNER}"
    boxes = {"11111111-1111-1111-1111-111111111111": person, **BOXES_BK}
    listed = without_held(parse_egress("{}", boxes, ("github",), True, owners={BK: OWNER}), {BK})
    assert [b.namespace for b in listed] == [person]
    files = FakeKube({})
    reconcile_once(files, listed, PROXY)
    assert BK not in files.logins
    assert all(
        "00000000000000aa" not in name and "00000000000000aa" not in text
        for name, text in files.files.items()
    )


# ---- retired boxes (`box-removals`) get no login ----


def test_a_retired_box_gets_no_login_and_an_unreadable_list_changes_nothing():
    """A list not made yet is empty; one that can't be read (or any shard of it) fails the read, so squid's files
    stay as they are: never every box's login from a map that couldn't be checked."""
    from switch_hosted_controller.egress_lists import EgressKubeApi

    removals = ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-removals")
    boxmap = ("GET", "/api/v1/namespaces/switch-hosted/secrets/box-map")
    data = {k: _b64(v) for k, v in BOXES.items()}
    api = EgressKubeApi(
        FakeCall({boxmap: {"data": data}, removals: {"data": {"agents-user-bo": _b64("x")}}})
    )
    assert set(api.live_box_map().values()) == {"agents-user-ada"}
    api = EgressKubeApi(
        FakeCall({boxmap: {"data": data}, removals: HTTPError("u", 404, "x", None, None)})
    )
    assert set(api.live_box_map().values()) == {"agents-user-ada", "agents-user-bo"}
    for refused in (
        {removals: HTTPError("u", 403, "x", None, None)},
        {
            removals: {"data": {}},
            ("GET", removals[1] + "-1"): {"data": {}},
            ("GET", removals[1] + "-2"): HTTPError("u", 500, "x", None, None),
        },
    ):
        api = EgressKubeApi(FakeCall({boxmap: {"data": data}, **refused}))
        with pytest.raises(EgressConfigError):
            api.live_box_map()


def test_an_empty_settings_secret_is_what_egress_lists_accepts() -> None:
    from switch_hosted_controller.egress_lists import parse_egress

    assert parse_egress("{}", {}, ()) == []


# ---- host rules ----

RULES = json.dumps(
    {
        "_host_rules": [
            ["site.example.com", "ok"],
            [".example.com", "bad"],
            ["example.com", "bad"],
            ["a.example.com", "bad"],
            ["203.0.113.0/24", "bad"],
            ["otherstuff.com", "ok"],
            ["otherstuff.com", "ok"],
        ],
        "_host_policy": {"ok": "allow", "bad": "block"},
    }
)


def test_host_rules_become_squid_rules_first_match_wins() -> None:
    from switch_hosted_controller.egress_lists import (
        HOST_RULES_CONF,
        SQUID_BOXES_DIR,
        host_rule_files,
        parse_host_rules,
    )

    files = host_rule_files(parse_host_rules(RULES))
    assert files[HOST_RULES_CONF].splitlines()[1:] == [
        "acl switch_box_login proxy_auth REQUIRED",
        f'acl switch_rule_1 dstdomain -n "{SQUID_BOXES_DIR}/_rules-1.list"',
        "note switch_category allow:ok switch_box_login switch_rule_1",
        f'acl switch_rule_2 dstdomain -n "{SQUID_BOXES_DIR}/_rules-2.list"',
        "note switch_category block:bad switch_box_login switch_rule_2 !switch_rule_1",
        "http_access deny switch_box_login switch_rule_2 !switch_rule_1",
        f'acl switch_rule_3 dst "{SQUID_BOXES_DIR}/_rules-3.list"',
        "note switch_category block:bad switch_box_login switch_rule_3 !switch_rule_1 !switch_rule_2",
        "http_access deny switch_box_login switch_rule_3 !switch_rule_1 !switch_rule_2",
        f'acl switch_rule_4 dstdomain -n "{SQUID_BOXES_DIR}/_rules-4.list"',
        "note switch_category allow:ok switch_box_login switch_rule_4 !switch_rule_1 !switch_rule_2 !switch_rule_3",
    ]
    # Repeats and what `.example.com` covers are dropped, which squid would refuse in one list.
    assert files["_rules-2.list"] == ".example.com\n"
    assert files["_rules-3.list"] == "203.0.113.0/24\n"
    assert files["_rules-4.list"] == "otherstuff.com\n"
    # It sorts before every box's own file, so its denies come first.
    assert HOST_RULES_CONF < "_gate.conf" < "_none.conf" < "box-k1-0000000000000001.conf"


def test_no_rules_no_files_and_an_unnamed_category_is_blocked() -> None:
    from switch_hosted_controller.egress_lists import (
        HOST_RULES_CONF,
        host_rule_files,
        parse_host_rules,
    )

    assert host_rule_files(parse_host_rules("{}")) == {}
    files = host_rule_files(
        parse_host_rules(json.dumps({"_host_rules": [["x.example", "unnamed"]]}))
    )
    assert "http_access deny switch_box_login switch_rule_1" in files[HOST_RULES_CONF]
    assert (
        "note switch_category block:unnamed switch_box_login switch_rule_1"
        in files[HOST_RULES_CONF]
    )


def test_a_halt_category_is_refused_like_block_and_tagged_halt() -> None:
    """A threat list (the DNS Firewall's answers, by address) is refused as a block category is, and tagged `halt`
    so the network reporter beside squid posts each hit to Core."""
    from switch_hosted_controller.egress_lists import (
        HOST_RULES_CONF,
        host_rule_files,
        parse_host_rules,
    )

    rules = {
        "_host_rules": [["198.51.100.1", "malware"], ["203.0.113.9", "seen"]],
        "_host_policy": {"malware": "halt", "seen": "watch"},
    }
    conf = host_rule_files(parse_host_rules(json.dumps(rules)))[HOST_RULES_CONF].splitlines()
    assert "note switch_category halt:malware switch_box_login switch_rule_1" in conf
    assert "http_access deny switch_box_login switch_rule_1" in conf
    assert "note switch_category watch:seen switch_box_login switch_rule_2 !switch_rule_1" in conf
    assert not any(
        line.startswith("http_access deny switch_box_login switch_rule_2") for line in conf
    )


def test_only_a_request_with_a_box_login_is_tagged_by_a_host_rule() -> None:
    """A request refused before its login (squid's challenge, a CONNECT to another port, a non-GET on port 80)
    names no box: a `halt` tag on it would have the network reporter page for nothing to halt."""
    from switch_hosted_controller.egress_lists import (
        HOST_RULES_CONF,
        host_rule_files,
        parse_host_rules,
    )

    rules = {
        "_host_rules": [
            ["198.51.100.1", "malware"],
            ["c2.example", "feed"],
            ["ok.example", "fine"],
        ],
        "_host_policy": {"malware": "halt", "feed": "halt", "fine": "allow"},
    }
    conf = host_rule_files(parse_host_rules(json.dumps(rules)))[HOST_RULES_CONF].splitlines()
    assert "acl switch_box_login proxy_auth REQUIRED" in conf
    notes = [line for line in conf if line.startswith("note switch_category ")]
    assert len(notes) == 3
    for note in notes:
        assert note.split()[3] == "switch_box_login", note


@pytest.mark.parametrize(
    "settings",
    [
        {"_host_rules": [["*.example.com", "bad"]]},  # one form only: .example.com
        {"_host_rules": [["example.com"]]},
        {"_host_rules": [["exa mple.com", "bad"]]},
        {"_host_rules": [["example.com\nhttp_access allow all", "bad"]]},
        {"_host_rules": [["example.com", "Bad"]]},
        {"_host_rules": {"example.com": "bad"}},
        {"_host_policy": {"bad": "drop"}},
    ],
)
def test_bad_host_rules_refuse_the_settings(settings: dict) -> None:
    from switch_hosted_controller.egress_lists import EgressConfigError, parse_host_rules

    with pytest.raises(EgressConfigError):
        parse_host_rules(json.dumps(settings))


def test_the_box_settings_ignore_the_host_rules() -> None:
    boxes = parse_egress(RULES, {}, ())
    assert boxes == []


def test_numeric_prefixed_domain_rules_use_dstdomain() -> None:
    from switch_hosted_controller.egress_lists import (
        HOST_RULES_CONF,
        SQUID_BOXES_DIR,
        _is_address,
        host_rule_files,
        parse_host_rules,
    )

    for domain in ("1337x.to", ".1337x.to", "3cx.com", "007.com", "4chan.org", "1password.com"):
        assert not _is_address(domain)

    rules_json = json.dumps(
        {
            "_host_rules": [
                ["1337x.to", "malware"],
                [".3cx.com", "malware"],
                ["203.0.113.7", "malware"],
            ],
            "_host_policy": {"malware": "block"},
        }
    )
    rules = parse_host_rules(rules_json)
    files = host_rule_files(rules)

    assert (
        f'acl switch_rule_1 dstdomain -n "{SQUID_BOXES_DIR}/_rules-1.list"'
        in files[HOST_RULES_CONF]
    )
    assert files["_rules-1.list"] == "1337x.to\n.3cx.com\n"
    assert f'acl switch_rule_2 dst "{SQUID_BOXES_DIR}/_rules-2.list"' in files[HOST_RULES_CONF]
    assert files["_rules-2.list"] == "203.0.113.7/32\n"


def test_a_pass_writes_the_host_rules_beside_the_box_files() -> None:
    from switch_hosted_controller.egress_lists import HOST_RULES_CONF, parse_host_rules

    kube = FakeKube({"agents-user-ada": {}})
    boxes = [BoxEgress("agents-user-ada", ())]
    reconcile_once(kube, boxes, PROXY, rules=parse_host_rules(RULES))
    assert HOST_RULES_CONF in kube.files and "_rules-1.list" in kube.files
    reconcile_once(kube, boxes, PROXY)
    assert HOST_RULES_CONF not in kube.files and "_rules-1.list" not in kube.files


def test_the_controller_reaches_every_provider_its_gateway_forwards_and_the_agents_none_of_them():
    """Anthropic, OpenAI and Vertex: the gateway's providers are on the controller's list, and refused to a split
    box's agents even with the open web, so their calls go through the gateway, which holds the key."""
    box = BoxEgress("agents-user-ada", (), split=True, open_web=True)
    files, conf = _conf(box)
    [_] = [line for line in conf if line.startswith("acl ai_ada dstdomain -n ")]
    for host in PARTS["ai-providers"]:
        assert host in reached(files, "lc_ada")
        if host not in PARTS["provider-clis"]:
            assert host in reached(files, "ai_ada")
    closed = BoxEgress("agents-user-bea", (), split=True)
    closed_files, _ = _conf(closed)
    for host in set(PARTS["ai-providers"]) - set(PARTS["provider-clis"]):
        assert host not in reached(closed_files, "l_bea")
        assert host in reached(closed_files, "lc_bea")


# ---- the gateway's regional hosts ----

_CLOUD_REGIONS = (
    Path(__file__).resolve().parents[4]
    / "console/packages/agent-controller/src/box/cloud-regions.ts"
)
_GATEWAY_HOSTS = (
    "api.anthropic.com",
    "api.openai.com",
    "aiplatform.googleapis.com",
    "chatgpt.com",
    "opencode.ai",
    "api.x.ai",
    "openrouter.ai",
    "api.groq.com",
    "generativelanguage.googleapis.com",
)


def _ts_regions(name: str) -> list[str]:
    text = _CLOUD_REGIONS.read_text()
    match = re.search(rf"export const {name}: readonly string\[\] = \[(.*?)\];", text, re.S)
    assert match, f"{name} is not in {_CLOUD_REGIONS}"
    regions = re.findall(r"'([^']*)'", match.group(1))
    assert regions and all(re.fullmatch(r"[a-z0-9-]+", r) for r in regions)
    return regions


def test_the_ai_providers_part_holds_every_region_the_gateway_may_call_and_no_other():
    """Bedrock's (runtime and Mantle) and Vertex's regional hosts, one for each region in the gateway's lists
    (`cloud-regions.ts`): a region the gateway accepts reaches its host, and no regional host is open that the
    gateway would never call."""
    bedrock = {f"bedrock-runtime.{r}.amazonaws.com" for r in _ts_regions("BEDROCK_REGIONS")}
    mantle = {f"bedrock-mantle.{r}.api.aws" for r in _ts_regions("MANTLE_REGIONS")}
    vertex = {f"{r}-aiplatform.googleapis.com" for r in _ts_regions("VERTEX_REGIONS")}
    vertex_multi = {
        f"aiplatform.{r}.rep.googleapis.com" for r in _ts_regions("VERTEX_MULTI_REGIONS")
    }
    part = set(PARTS["ai-providers"])
    assert len(PARTS["ai-providers"]) == len(part)
    assert {h for h in part if h.startswith("bedrock-runtime.")} == bedrock
    assert {h for h in part if h.startswith("bedrock-mantle.")} == mantle
    assert set(_ts_regions("MANTLE_REGIONS")) <= set(_ts_regions("BEDROCK_REGIONS"))
    assert {h for h in part if h.endswith("-aiplatform.googleapis.com")} == vertex
    assert {h for h in part if h.endswith(".rep.googleapis.com")} == vertex_multi
    assert vertex_multi == {"aiplatform.us.rep.googleapis.com", "aiplatform.eu.rep.googleapis.com"}
    assert set(_GATEWAY_HOSTS) <= part
    assert all(not h.startswith("*") and not h.startswith(".") for h in part)  # never a wildcard


def test_only_the_controllers_login_reaches_the_new_model_hosts():
    """xAI, OpenRouter, Groq, Gemini and every regional Bedrock and Vertex host: on a split box the controller's
    login reaches them and the agents' never does, closed or on the open web."""
    new = [h for h in PARTS["ai-providers"] if h not in PARTS["provider-clis"]]
    for box in (
        BoxEgress("agents-user-ada", ("github", "python"), split=True, flagged_providers=True),
        BoxEgress("agents-user-ada", (), split=True, open_web=True, flagged_providers=True),
    ):
        files = box_files(box)
        agents_reach = reached(files, "l_ada")
        for host in new:
            assert host in reached(files, "lc_ada")
            assert host not in agents_reach
            if box.open_web:
                assert host in reached(files, "ai_ada")
    assert "europe-west1-aiplatform.googleapis.com" in new
    assert "aiplatform.eu.rep.googleapis.com" in new
    assert "bedrock-runtime.eu-central-1.amazonaws.com" in new
    assert "bedrock-mantle.eu-west-1.api.aws" in new


def test_the_regional_hosts_are_written_once_not_into_every_box():
    """`squid-boxes` is one ConfigMap (at most 1 MiB): the shared list holds the part, so a box's own files stay
    small however many regions there are."""
    kube = FakeKube({f"agents-user-b{n}": {} for n in range(50)})
    boxes = [BoxEgress(f"agents-user-b{n}", ("github",), split=n % 2 == 0) for n in range(50)]
    pw, salt = fixed()
    reconcile_once(kube, boxes, PROXY, pw, salt)
    assert kube.files[AI_PROVIDERS_LIST].split() == sorted(PARTS["ai-providers"])
    for name, text in kube.files.items():
        if not name.startswith("_"):
            assert all(r not in text for r in ("amazonaws.com", "api.aws", "aiplatform")), name


# ---- C1: a pass reads and hashes only new, changed and due logins ----


def _counting_hashes(monkeypatch):  # type: ignore[no-untyped-def]
    """The real sha512-crypt, counted."""
    from switch_hosted_controller import egress_lists

    calls = {"n": 0}
    real = egress_lists.sha512_crypt

    def counted(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(egress_lists, "sha512_crypt", counted)
    return calls


class CountingKube(FakeKube):
    def __init__(self, logins):  # type: ignore[no-untyped-def]
        super().__init__(logins)
        self.reads: list[str] = []

    def login(self, namespace):  # type: ignore[no-untyped-def]
        self.reads.append(namespace)
        return super().login(namespace)


def test_c1_an_unchanged_pass_reads_no_login_and_hashes_nothing(monkeypatch):
    from switch_hosted_controller.egress_lists import LoginCache

    now = {"t": 0.0}
    cache = LoginCache(lambda: now["t"])
    boxes = [BoxEgress(f"agents-user-k1-{n:x}", ("github",), split=True) for n in range(5)]
    kube = CountingKube({b.namespace: {} for b in boxes})
    hashes = _counting_hashes(monkeypatch)
    first = reconcile_once(kube, boxes, PROXY, cache=cache)
    assert first.logins_made == 5 and len(kube.reads) == 5 and hashes["n"] == 10
    files, passwd = dict(kube.files), kube.passwd_text
    kube.reads.clear()
    hashes["n"] = 0
    now["t"] = 30.0
    second = reconcile_once(kube, boxes, PROXY, cache=cache)
    assert kube.reads == [] and hashes["n"] == 0 and second.logins_read == 0
    assert kube.files == files and kube.passwd_text == passwd  # squid's files exactly as before
    assert second.seconds >= 0.0


def test_c1_a_new_box_is_read_and_a_removed_one_drops_out_the_same_pass(monkeypatch):
    from switch_hosted_controller.egress_lists import LoginCache

    cache = LoginCache(lambda: 0.0)
    a, b = (BoxEgress(f"agents-user-k1-{x}", (), split=True) for x in "ab")
    kube = CountingKube({a.namespace: {}, b.namespace: {}})
    reconcile_once(kube, [a], PROXY, cache=cache)
    kube.reads.clear()
    reconcile_once(kube, [b], PROXY, cache=cache)  # a removed, b new
    assert kube.reads == [b.namespace]
    assert a.user not in kube.passwd_text and b.user in kube.passwd_text
    assert len(cache) == 1


def test_c1_a_login_is_checked_again_when_squids_hash_changes_and_when_its_time_is_up(monkeypatch):
    from switch_hosted_controller.egress_lists import LOGIN_RECHECK_S, LoginCache

    now = {"t": 0.0}
    cache = LoginCache(lambda: now["t"])
    box = BoxEgress("agents-user-k1-a", ())
    kube = CountingKube({box.namespace: {}})
    reconcile_once(kube, [box], PROXY, cache=cache)
    logins = dict(kube.logins)
    hashes = _counting_hashes(monkeypatch)
    # Its time up: read again, but a login this generator made (or one already proven) isn't hashed again.
    kube.reads.clear()
    now["t"] = LOGIN_RECHECK_S
    reconcile_once(kube, [box], PROXY, cache=cache)
    assert kube.reads == [box.namespace] and hashes["n"] == 0 and kube.logins == logins
    # Up again: the same.
    kube.reads.clear()
    now["t"] = 2 * LOGIN_RECHECK_S
    reconcile_once(kube, [box], PROXY, cache=cache)
    assert kube.reads == [box.namespace] and hashes["n"] == 0 and kube.logins == logins
    # squid's copy lost the line: read again at once (as today, a login with no hash gets a new one).
    kube.passwd_text = ""
    kube.reads.clear()
    reconcile_once(kube, [box], PROXY, cache=cache)
    assert kube.reads == [box.namespace] and box.user in kube.passwd_text
    # A login changed by hand is read at its next check, and isn't trusted: it gets a new login.
    kube.logins[box.namespace] = {"https_proxy": f"http://{box.user}:changed@{PROXY}"}
    now["t"] = 4 * LOGIN_RECHECK_S
    assert reconcile_once(kube, [box], PROXY, cache=cache).logins_made == 1
    assert "changed" not in kube.logins[box.namespace]["https_proxy"]


def test_c1_without_a_cache_every_pass_reads_every_login_as_before(monkeypatch):
    box = BoxEgress("agents-user-k1-a", ())
    kube = CountingKube({box.namespace: {}})
    reconcile_once(kube, [box], PROXY)
    reconcile_once(kube, [box], PROXY)
    assert kube.reads == [box.namespace] * 2


def test_c1_the_run_loop_keeps_one_cache_across_passes(monkeypatch):
    from switch_hosted_controller import egress_lists

    caches = []

    def fake_reconcile(kube, boxes, proxy, rules, layout, cache=None):  # type: ignore[no-untyped-def]
        caches.append(cache)

    monkeypatch.setattr(egress_lists, "reconcile_once", fake_reconcile)
    clock = {"now": 0.0}
    ada = [BoxEgress("agents-user-ada", ())]
    egress_lists.run(
        NoShards(),  # type: ignore[arg-type]
        lambda: ada,
        PROXY,
        stop=lambda: clock["now"] >= 66,
        sleep=lambda s: clock.__setitem__("now", clock["now"] + s),
        clock=lambda: clock["now"],
    )
    assert len(caches) >= 2 and all(c is caches[0] and c is not None for c in caches)


# ---- the first pass after a restart: new boxes before the re-proof ----


class OrderedKube(FakeKube):
    """Every login read and every write squid reads, in order, and whether the new box's hash was in squid's copy
    at each write."""

    def __init__(self, logins, watch: str):  # type: ignore[no-untyped-def]
        super().__init__(logins)
        self.events: list[tuple[str, str]] = []
        self.watch = watch

    def login(self, namespace):  # type: ignore[no-untyped-def]
        self.events.append(("read", namespace))
        return super().login(namespace)

    def set_login(self, namespace, values):  # type: ignore[no-untyped-def]
        self.events.append(("login", namespace))
        super().set_login(namespace, values)

    def set_passwd(self, text):  # type: ignore[no-untyped-def]
        super().set_passwd(text)
        self.events.append(("passwd", "has-new" if f"{self.watch}:" in text else ""))

    def patch_passwd_shard(self, n, changes):  # type: ignore[no-untyped-def]
        super().patch_passwd_shard(n, changes)
        held = any(f"{self.watch}:" in (v or "") for v in changes.values())
        self.events.append(("shard", "has-new" if held else ""))


def _quick_counted(monkeypatch):  # type: ignore[no-untyped-def]
    """A stand-in for sha512-crypt of the same form, quick enough for 10,000 boxes, counted."""
    from switch_hosted_controller import egress_lists

    calls = {"n": 0}

    def quick(password: str, salt: str, rounds: int | None = None) -> str:
        calls["n"] += 1
        digest = base64.b64encode(hashlib.sha512(f"{salt}{password}".encode()).digest()).decode()
        return f"$6${salt[:16]}${digest[:86].replace('+', '.')}"

    monkeypatch.setattr(egress_lists, "sha512_crypt", quick)
    return calls


@pytest.mark.parametrize("layout", ["per-box", "sharded"])
def test_after_a_restart_a_new_box_gets_its_login_before_the_others_are_proved_again(
    layout, monkeypatch
):
    """A restarted generator knows no login, so its first pass proves all 10,000 again (minutes of hashing). A box
    made meanwhile mustn't wait behind that: its login is written, and its hash is in squid's copy, in the first
    write, before any other box's login is even read; a removed box's lines go in that write too. Then the rest are
    read and checked, and nothing they hold changes."""
    from switch_hosted_controller.egress_lists import LoginCache

    _quick_counted(monkeypatch)
    old = [
        BoxEgress(f"agents-box-k1-{n:016x}", ("github",), split=n % 20 != 0) for n in range(10_000)
    ]
    gone, new = old[7], BoxEgress("agents-box-k1-ffffffffffffffff", ("github",), split=True)
    kube = OrderedKube({b.namespace: {} for b in old}, watch=new.user)
    reconcile_once(kube, old, PROXY, layout=layout, cache=LoginCache())  # before the restart
    logins = {ns: dict(v) for ns, v in kube.logins.items()}
    kube.logins[new.namespace] = {}
    kube.events.clear()
    now = [b for b in old if b is not gone] + [new]
    result = reconcile_once(
        kube, now, PROXY, layout=layout, cache=LoginCache()
    )  # a fresh cache: restarted

    first_old_read = next(
        i for i, (kind, ns) in enumerate(kube.events) if kind == "read" and ns != new.namespace
    )
    before = kube.events[:first_old_read]
    assert ("read", new.namespace) in before and ("login", new.namespace) in before
    assert any(kind in ("passwd", "shard") and mark == "has-new" for kind, mark in before)
    assert result.deferred == len(now) - 1
    # Every other box was then read and proved, and kept its login; the removed box's lines are gone.
    assert sum(1 for kind, _ in kube.events if kind == "read") == len(now)
    assert all(kube.logins[b.namespace] == logins[b.namespace] for b in now if b is not new)
    text = kube.passwd_text + "".join(s.get(f"passwd-{n}", "") for n, s in enumerate(kube.shards))
    assert f"{gone.user}:" not in text and f"{new.user}:" in text


def test_a_warm_cache_makes_one_write_a_pass():
    from switch_hosted_controller.egress_lists import LoginCache

    boxes = [BoxEgress(f"agents-user-k1-{n:x}", ()) for n in range(5)]
    kube = OrderedKube({b.namespace: {} for b in boxes}, watch="box-k1-new")
    cache = LoginCache(lambda: 0.0)
    assert (
        reconcile_once(kube, boxes, PROXY, cache=cache).deferred == 0
    )  # nothing known to squid yet: no deferral
    kube.logins["agents-user-k1-new"] = {}
    kube.events.clear()
    result = reconcile_once(kube, [*boxes, BoxEgress("agents-user-k1-new", ())], PROXY, cache=cache)
    assert result.deferred == 0 and [k for k, _ in kube.events].count("passwd") == 1


@pytest.mark.parametrize(
    "layout", ["per-box", "sharded"]
)  # `shared` keeps every hash in one Secret: not 10,000
def test_c1_an_unchanged_pass_over_ten_thousand_boxes_reads_and_hashes_nothing(layout, monkeypatch):
    """At scale: 10,000 boxes, most split. The second pass with nothing changed reads no login Secret, works out no
    hash and writes nothing, where without the cache it would read all 10,000 and hash about 19,500 passwords."""
    from switch_hosted_controller import egress_lists
    from switch_hosted_controller.egress_lists import LoginCache

    hashes = {"n": 0}

    def quick(password: str, salt: str, rounds: int | None = None) -> str:
        hashes["n"] += 1
        digest = base64.b64encode(hashlib.sha512(f"{salt}{password}".encode()).digest()).decode()
        return f"$6${salt[:16]}${digest[:86].replace('+', '.')}"

    monkeypatch.setattr(egress_lists, "sha512_crypt", quick)
    boxes = [
        BoxEgress(f"agents-box-k1-{n:016x}", ("github",), split=n % 20 != 0) for n in range(10_000)
    ]
    kube = CountingKube({b.namespace: {} for b in boxes})
    now = {"t": 0.0}
    cache = LoginCache(lambda: now["t"])
    reconcile_once(kube, boxes, PROXY, layout=layout, cache=cache)
    assert len(kube.reads) == 10_000 and hashes["n"] == sum(2 if b.split else 1 for b in boxes)
    kube.reads.clear()
    kube.writes.clear()
    hashes["n"] = 0
    now["t"] = 30.0
    second = reconcile_once(kube, boxes, PROXY, layout=layout, cache=cache)
    assert kube.reads == [] and hashes["n"] == 0 and second.logins_read == 0
    assert kube.writes == []


def test_c1_each_pass_logs_its_time_as_structured_fields(caplog):
    """The controller has no metrics client: the pass time goes out as fixed key=value fields in the pass's log line,
    and as `extra` on the record for a structured handler."""
    from switch_hosted_controller.egress_lists import LoginCache

    kube = FakeKube({"agents-user-ada": {}})
    with caplog.at_level(logging.INFO, logger="switch_hosted_controller.egress_lists"):
        reconcile_once(kube, [BoxEgress("agents-user-ada", ())], PROXY, cache=LoginCache())
    (record,) = [r for r in caplog.records if "egress_pass_seconds=" in r.getMessage()]
    assert re.search(
        r"egress_pass_seconds=\d+\.\d{3} egress_logins_read=1 egress_boxes=1", record.getMessage()
    )
    assert record.egress_logins_read == 1 and record.egress_boxes == 1  # type: ignore[attr-defined]
    assert isinstance(record.egress_pass_seconds, float)  # type: ignore[attr-defined]


def test_while_holding_a_map_not_read_whole_takes_no_login_out(caplog):
    """Removals while egress holds happen only on a box map and box-removals read whole (`require_complete`): a list
    read in part makes the load fail, so the pass, and its removals, never run, and no live box loses its login."""
    from switch_hosted_controller import egress_lists, list_shards

    kube = FakeKube({"agents-user-ada": {}, "agents-user-bo": {}})
    boxes = [BoxEgress("agents-user-ada", ()), BoxEgress("agents-user-bo", ())]
    reconcile_once(kube, boxes, PROXY, layout="sharded")
    kube.squid_reads_data = None  # the shards hold logins, squid's word gone: egress holds
    before = (kube.passwd_text, [dict(s or {}) for s in kube.shards])
    kube.writes.clear()

    def incomplete():  # type: ignore[no-untyped-def]
        raise list_shards.ListIncomplete(
            "box-map"
        )  # past its seal, a shard this account can't read

    clock = {"now": 0.0}
    egress_lists.run(
        kube,
        incomplete,
        PROXY,
        stop=lambda: clock["now"] >= 30,
        sleep=lambda s: clock.__setitem__("now", clock["now"] + s),
        clock=lambda: clock["now"],
    )
    assert kube.writes == []
    assert (kube.passwd_text, [dict(s or {}) for s in kube.shards]) == before
    assert "refused, nothing changed" in caplog.text
