"""The self-check's guards, and that it fails, naming the part, on each thing QA breaks on purpose."""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import selfcheck
from conftest import ACCOUNT, NAME, NOW, OTHER, SECRET_VALUE, World, settings
from selfcheck import FAIL, PASS, WARN


def by_name(report: selfcheck.Report) -> dict[str, selfcheck.Result]:
    return {r.name: r for r in report.results}


def healthy(url: str) -> int:
    return 404 if "/gateway/hosted-" in url else 200


def all_checks(world: World, package: Path, fetch=healthy) -> selfcheck.Report:
    return selfcheck.check_all(settings(package), world.run, fetch)


# ---- the guards


def test_a_login_to_another_account_stops_before_anything_else_runs(
    world: World, package: Path
) -> None:
    world.account = OTHER
    with pytest.raises(selfcheck.Stop, match="Account doesn't match") as stop:
        all_checks(world, package)
    assert ACCOUNT not in str(stop.value) and OTHER not in str(
        stop.value
    )  # last four digits only
    assert world.calls == [world.calls[0]] and world.calls[0][1:3] == [
        "sts",
        "get-caller-identity",
    ]


def test_long_lived_keys_fail(world: World, package: Path) -> None:
    world.arn = f"arn:aws:iam::{ACCOUNT}:user/someone"
    report = selfcheck.preflight(settings(package), world.run)
    assert by_name(report)["short-lived login"].status == FAIL


def test_a_context_for_another_account_or_cluster_stops(
    world: World, package: Path
) -> None:
    world.context_account = OTHER
    with pytest.raises(selfcheck.Stop, match="points at"):
        all_checks(world, package)
    world.context_account = ACCOUNT
    world.contexts["switch-boxes"] = "somebody-elses"
    with pytest.raises(selfcheck.Stop, match="not switch-test-switch-boxes"):
        all_checks(world, package)


def test_the_machines_own_kubeconfig_is_refused(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".kube").mkdir(parents=True)
    (home / ".kube" / "config").write_text("")
    monkeypatch.setattr(Path, "home", lambda: home)
    args = type(
        "Args",
        (),
        {
            "tfvars": "terraform/switch.tfvars",
            "config": "none.json",
            "kubeconfig": str(home / ".kube" / "config"),
            "profile": None,
            "terraform_dir": "terraform",
        },
    )()
    with pytest.raises(selfcheck.Stop, match="machine's own kubeconfig"):
        selfcheck.load_settings(args)


def test_every_kubectl_and_helm_call_names_the_file_and_context(
    world: World, package: Path
) -> None:
    all_checks(world, package)
    for argv in world.calls:
        if argv[0] in ("kubectl", "helm") and "version" not in argv:
            assert "--kubeconfig" in argv and (
                "--context" in argv or "--kube-context" in argv
            ), argv


# ---- preflight


def test_preflight_on_a_ready_account_is_all_clear(world: World, package: Path) -> None:
    report = selfcheck.preflight(settings(package), world.run)
    assert not report.failed, [r for r in report.results if r.status == FAIL]


def test_a_low_quota_fails_with_the_request_to_make(
    world: World, package: Path
) -> None:
    world.vcpu_quota = 16
    result = by_name(selfcheck.preflight(settings(package), world.run))["quota: vCPUs"]
    assert result.status == FAIL
    assert "request-service-quota-increase" in result.fix and "L-1216C47A" in result.fix


def test_a_missing_tool_and_a_region_not_enabled_fail(
    world: World, package: Path
) -> None:
    world.tools_missing = {"cosign"}
    world.region_status = "not-opted-in"
    report = by_name(selfcheck.preflight(settings(package), world.run))
    assert report["tool: cosign"].status == FAIL
    assert report["region"].status == FAIL


def test_preflight_changes_nothing(world: World, package: Path) -> None:
    selfcheck.preflight(settings(package), world.run)
    changing = (
        "create",
        "delete",
        "put",
        "update",
        "apply",
        "request-service-quota-increase",
        "install",
    )
    for argv in world.calls:
        assert not any(word in part for part in argv[1:3] for word in changing), argv


# ---- all: healthy, then each break named


def test_a_healthy_install_is_all_clear(world: World, package: Path) -> None:
    report = all_checks(world, package)
    assert not report.failed, [r for r in report.results if r.status == FAIL]


def test_qa_break_the_web_proxy_scaled_to_zero(world: World, package: Path) -> None:
    world.deployments[("egress-proxy", "squid")]["status"]["readyReplicas"] = 0
    result = by_name(all_checks(world, package))["boxes: web proxy (squid)"]
    assert result.status == FAIL and "0/1" in result.words


def test_qa_break_a_safety_policy_removed(world: World, package: Path) -> None:
    world.bindings.remove("switch-operator-cordon-only")
    result = by_name(all_checks(world, package))["boxes: safety rules"]
    assert result.status == FAIL and "switch-operator-cordon-only" in result.words


def test_qa_break_the_warm_pool_at_zero(world: World, package: Path) -> None:
    world.pool_boxes = 0
    result = by_name(all_checks(world, package))["boxes: spare devices"]
    assert result.status == FAIL and result.words.startswith("0 ")


def test_network_policy_is_read_from_the_vpc_cni_add_on(
    world: World, package: Path
) -> None:
    world.netpol_agent = (
        False  # the add-on's own config decides, whatever the agent is called
    )
    assert (
        by_name(all_checks(world, package))["boxes: network rules enforced"].status
        == PASS
    )
    world.addon_netpol = "false"
    assert (
        by_name(all_checks(world, package))["boxes: network rules enforced"].status
        == FAIL
    )


def test_without_the_add_on_config_the_node_agents_flag_decides(
    world: World, package: Path
) -> None:
    world.addon_netpol = None
    assert (
        by_name(all_checks(world, package))["boxes: network rules enforced"].status
        == PASS
    )


def test_network_rules_not_enforced_fail(world: World, package: Path) -> None:
    world.addon_netpol = None
    world.netpol_agent = False
    assert (
        by_name(all_checks(world, package))["boxes: network rules enforced"].status
        == FAIL
    )


def test_a_missing_autoscaler_fails(world: World, package: Path) -> None:
    del world.deployments[("kube-system", "cluster-autoscaler")]
    assert by_name(all_checks(world, package))["boxes: node autoscaler"].status == FAIL


def test_a_hosted_path_on_the_public_load_balancer_fails(
    world: World, package: Path
) -> None:
    world.ingresses[0]["spec"]["rules"][0]["http"]["paths"].append(
        {"path": "/gateway/hosted-controller"}
    )
    assert (
        by_name(all_checks(world, package))["server: hosted paths private"].status
        == FAIL
    )


def test_a_hosted_path_reaching_core_from_the_internet_fails(
    world: World, package: Path
) -> None:
    result = by_name(
        all_checks(
            world, package, fetch=lambda url: 401 if "hosted-controller" in url else 200
        )
    )
    assert result["server: hosted paths from the internet"].status == FAIL


def test_an_image_not_pinned_by_digest_fails(world: World, package: Path) -> None:
    world.images_pinned = False
    assert by_name(all_checks(world, package))["server: images pinned"].status == FAIL


def test_an_unsigned_release_image_fails(
    world: World, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = world.run

    def run(argv: list[str]) -> selfcheck.Ran:
        if argv[:2] == ["cosign", "verify"] and "/box@" in argv[-1]:
            return selfcheck.Ran(1, "", "no matching signatures")
        return real(argv)

    result = by_name(selfcheck.check_all(settings(package), run, healthy))["signatures"]
    assert result.status == FAIL and "box" in result.words


def test_an_unreachable_web_address_fails_with_what_to_do(
    world: World, package: Path
) -> None:
    def down(url: str) -> int:
        raise OSError("no route")

    result = by_name(all_checks(world, package, fetch=down))["server: web address"]
    assert result.status == FAIL and "DNS" in result.fix


def test_no_list_value_is_ever_printed(world: World, package: Path) -> None:
    out = io.StringIO()
    selfcheck.show(all_checks(world, package), as_json=True, out=out)
    selfcheck.show(all_checks(world, package), as_json=False, out=out)
    assert SECRET_VALUE not in out.getvalue() and "agents-box-k1" not in out.getvalue()


# ---- smoke


def smoke(world: World, package: Path, wait: str | None = None, **kw):  # type: ignore[no-untyped-def]
    now = [0.0]
    args = {
        "new": True,
        "wall": lambda: NOW,
        "clock": lambda: now[0],
        "sleep": lambda s: now.__setitem__(0, now[0] + s),
    }
    args.update(kw)
    box = args.pop("box", None)
    return selfcheck.smoke(settings(package), world.run, box, wait, **args)


def test_smoke_proves_isolation_from_inside_the_new_test_device(
    world: World, package: Path
) -> None:
    report = smoke(world, package)
    assert not report.failed, report.results
    exec_call = next(a for a in world.calls if "exec" in a)
    assert exec_call[exec_call.index("-n") + 1] == "agents-box-k1-mine"
    assert (
        exec_call[exec_call.index("-c") + 1] == "agents"
    )  # the agents' container and proxy, never the controller's


@pytest.mark.parametrize("name", list(selfcheck.PROBES))
def test_each_isolation_gap_fails_by_name(
    world: World, package: Path, name: str
) -> None:
    want = selfcheck.PROBES[name][0]
    world.probe_out = world.probe_out.replace(
        f"{name} {want}", f"{name} {'open' if want == 'closed' else 'closed'}"
    )
    assert by_name(smoke(world, package))[f"isolation: {name}"].status == FAIL


def test_without_a_second_device_the_device_to_device_probe_is_a_warning(
    world: World, package: Path
) -> None:
    world.probe_out = world.probe_out.replace("other-box closed", "other-box skipped")
    assert by_name(smoke(world, package))["isolation: other-box"].status == WARN


def test_smoke_must_be_told_which_device(world: World, package: Path) -> None:
    with pytest.raises(selfcheck.Stop, match="Say which device"):
        selfcheck.smoke(settings(package), world.run, None, None)
    assert world.calls == []


def test_an_older_device_is_never_picked(world: World, package: Path) -> None:
    world.device_age_s = {"agents-box-k1-mine": 3 * 3600.0}
    result = by_name(smoke(world, package))["the test device"]
    assert result.status == FAIL and "0 devices" in result.words
    assert not any("exec" in a for a in world.calls)


def test_two_new_devices_are_refused(
    world: World, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.device_age_s = {"agents-box-k1-mine": 60.0, "agents-box-k1-pool0": 60.0}
    real = selfcheck.box_namespaces
    monkeypatch.setattr(
        selfcheck,
        "box_namespaces",
        lambda s, run: (set(), {"agents-box-k1-mine", "agents-box-k1-pool0"}, set()),
    )
    result = by_name(smoke(world, package))["the test device"]
    assert result.status == FAIL and "2 devices" in result.words
    assert not any("exec" in a for a in world.calls)
    del real


def test_a_named_device_that_isnt_a_persons_is_refused(
    world: World, package: Path
) -> None:
    result = by_name(smoke(world, package, new=False, box="agents-box-k1-pool0"))[
        "the test device"
    ]
    assert result.status == FAIL
    assert not any("exec" in a for a in world.calls)


def test_a_probe_target_that_isnt_a_host_stops(world: World, package: Path) -> None:
    (package / "selfcheck.json").write_text(
        json.dumps({"probe": {"refused_host": "example.com; rm -rf /"}})
    )
    with pytest.raises(selfcheck.Stop, match="Not a host name"):
        smoke(world, package)


def test_sleep_and_wake_are_timed(world: World, package: Path) -> None:
    world.sts_replicas = [1, 1, 0]
    report = smoke(world, package, "sleep")
    assert (
        by_name(report)["device sleeps"].status == PASS
        and by_name(report)["device sleeps"].words == "in 10 s"
    )
    assert not any("exec" in a for a in world.calls)  # asleep, nothing runs inside it
    world.sts_replicas = [0]
    assert by_name(smoke(world, package, "wake"))["device wakes"].status == FAIL


# ---- what the organisation's own tooling adds


def test_access_entries_added_by_others_are_information_with_a_secrets_note(
    world: World, package: Path
) -> None:
    world.access_entries = [f"arn:aws:iam::{ACCOUNT}:role/ScannerRole"]
    report = all_checks(world, package)
    result = by_name(report)["server: access entries added by others"]
    assert (
        result.status == selfcheck.INFO
        and "ScannerRole" in result.words
        and "can read Switch's secrets" in result.words
    )
    assert not report.failed


def test_only_our_own_access_entries_pass(world: World, package: Path) -> None:
    assert by_name(all_checks(world, package))["boxes: access entries"].status == PASS


def test_a_route_table_without_its_internet_route_fails(
    world: World, package: Path
) -> None:
    world.route_tables[0]["Routes"] = [
        r for r in world.route_tables[0]["Routes"] if r.get("GatewayId") == "local"
    ]
    assert by_name(all_checks(world, package))["network routes"].status == FAIL


def test_routes_and_endpoints_added_by_others_are_information(
    world: World, package: Path
) -> None:
    world.route_tables[0]["Routes"].append(
        {"DestinationPrefixListId": "pl-123", "VpcEndpointId": "vpce-1"}
    )
    world.endpoints = [
        {"ServiceName": "com.amazonaws.us-east-2.guardduty-data", "Tags": []}
    ]
    report = by_name(all_checks(world, package))
    assert report["network routes"].status == PASS
    assert report["network routes added by others"].status == selfcheck.INFO
    assert report["VPC endpoints added by others"].status == selfcheck.INFO


# ---- status and the command line


def test_status_says_everything_is_installed(world: World, package: Path) -> None:
    report = selfcheck.status(settings(package), world.run)
    assert not report.failed and report.results[-1].name == "next"


def test_the_command_line_exits_2_on_a_stop_and_1_on_a_fail(
    world: World, package: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world.account = OTHER
    assert selfcheck.main(["all"], run=world.run) == 2
    assert "STOP" in capsys.readouterr().err
    world.account = ACCOUNT
    world.netpol_agent = False
    assert selfcheck.main(["preflight"], run=world.run) in (0, 1)
    assert NAME in (package / "terraform" / "switch.tfvars").read_text()


# ---- what platform-3's run on the dummy found


def test_core_ready_is_the_endpoints_own_status(
    world: World, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = world.run

    def run(argv: list[str]) -> selfcheck.Ran:
        if "--raw" in argv:
            return selfcheck.Ran(
                0,
                json.dumps({"status": "ready", "checks": {"db": {"healthy": True}}}),
                "",
            )
        return real(argv)

    report = selfcheck.check_all(settings(package), run, healthy)
    assert by_name(report)["server: Core ready (database, migrations)"].status == PASS


def test_spare_devices_whose_pods_are_pending_are_not_counted(
    world: World, package: Path
) -> None:
    """The false PASS on the dummy: two spare boxes' StatefulSets, their pods Pending on disks never bound."""
    world.pods_ready = False
    world.pvc_bound = False
    result = by_name(all_checks(world, package))["boxes: spare devices"]
    assert (
        result.status == FAIL
        and result.words.startswith("0 ready")
        and "2: a disk not yet bound" in result.words
    )


def test_a_ready_pod_with_an_unbound_disk_is_not_a_spare(
    world: World, package: Path
) -> None:
    world.pvc_bound = False
    assert by_name(all_checks(world, package))["boxes: spare devices"].status == FAIL


def test_a_missing_storage_class_fails_by_name(world: World, package: Path) -> None:
    world.storage_class_exists = False
    result = by_name(all_checks(world, package))["boxes: device disk StorageClass"]
    assert result.status == FAIL and "gp3" in result.words


def test_a_fixed_404_rule_on_the_public_load_balancer_is_a_refusal(
    world: World, package: Path
) -> None:
    public = world.ingresses[0]
    public["metadata"]["annotations"]["alb.ingress.kubernetes.io/actions.refuse"] = (
        json.dumps(
            {
                "type": "fixed-response",
                "fixedResponseConfig": {
                    "statusCode": "404",
                    "contentType": "text/plain",
                },
            }
        )
    )
    public["spec"]["rules"][0]["http"]["paths"] += [
        {
            "path": p,
            "backend": {
                "service": {"name": "refuse", "port": {"name": "use-annotation"}}
            },
        }
        for p in selfcheck.HOSTED_PATHS
    ]
    assert (
        by_name(all_checks(world, package))["server: hosted paths private"].status
        == PASS
    )


def test_peoples_routes_answer_with_a_sign_in_and_the_box_routes_end_at_the_load_balancer(
    world: World, package: Path
) -> None:
    def fetch(url: str) -> int:
        return (
            401
            if "/gateway/hosted-machines" in url
            else (404 if "/gateway/hosted-" in url else 200)
        )

    report = by_name(all_checks(world, package, fetch=fetch))
    assert report["server: hosted paths from the internet"].status == PASS
    assert report["server: people's cloud-machine routes"].status == PASS


def test_a_signing_identity_per_image_and_as_a_pattern(
    world: World, package: Path
) -> None:
    release = json.loads((package / "release.json").read_text())
    release["signing"] = {
        k: {
            "identity": "^https://example.com/release@.*$",
            "issuer": "https://issuer.example.com",
        }
        for k in ("core", "gateway", "controller", "box", "squid")
    }
    (package / "release.json").write_text(json.dumps(release))
    report = all_checks(world, package)
    assert by_name(report)["signatures"].status == PASS
    verify = [a for a in world.calls if a[:2] == ["cosign", "verify"]]
    assert verify and all("--certificate-identity-regexp" in a for a in verify)


def test_a_spare_whose_pod_isnt_ready_is_not_counted_even_with_its_disk_bound(
    world: World, package: Path
) -> None:
    world.pods_ready = False
    assert by_name(all_checks(world, package))["boxes: spare devices"].status == FAIL


def test_a_healthy_spare_waits_in_its_starter_and_counts(
    world: World, package: Path
) -> None:
    world.spares_waiting = True
    result = by_name(all_checks(world, package))["boxes: spare devices"]
    assert result.status == PASS and "not ready" not in result.words


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"spares_scheduled": False}, "not on a machine yet"),
        ({"starter_restarts": 3}, "starter: restarted 3 times"),
        ({"starter_waiting": "CrashLoopBackOff"}, "starter: CrashLoopBackOff"),
        ({"pvc_bound": False}, "a disk not yet bound"),
    ],
)
def test_a_waiting_spare_that_cant_be_handed_out_is_named(
    world: World, package: Path, change: dict, why: str
) -> None:
    world.spares_waiting = True
    for k, v in change.items():
        setattr(world, k, v)
    result = by_name(all_checks(world, package))["boxes: spare devices"]
    assert result.status == FAIL and why in result.words


TABLE = "{ns}   switch-proxy-login   Opaque   {data}   3h\n"


@pytest.mark.parametrize(
    ("rows", "present"),
    [
        # QA 1: made empty by the provisioner, nothing written yet.
        ([("agents-box-k1-a", 0)], set()),
        # QA 2: egress-lists wrote the login.
        ([("agents-box-k1-a", 1)], {"agents-box-k1-a"}),
        # Tech lead 4: egress-lists cleared it again.
        ([("agents-box-k1-a", 0), ("agents-box-k1-b", 2)], {"agents-box-k1-b"}),
    ],
)
def test_a_login_is_present_when_the_api_servers_table_counts_a_key(
    package: Path, rows: list[tuple[str, int]], present: set[str]
) -> None:
    out = "".join(TABLE.format(ns=ns, data=n) for ns, n in rows)
    asked: list[list[str]] = []

    def run(argv: list[str]) -> selfcheck.Ran:
        asked.append(argv)
        return selfcheck.Ran(0, out, "")

    s = type(
        "S",
        (),
        {
            "config": {"boxes": {"context": "switch-boxes"}},
            "kubectl": lambda self, *a: ["kubectl", *a],
        },
    )()
    assert selfcheck.proxy_logins(s, run) == present  # type: ignore[arg-type]
    # QA 3: the request asks for the table only: no -o (no object, so no value), no --sort-by (which would fetch them).
    assert asked == [
        [
            "kubectl",
            "switch-boxes",
            "get",
            "secrets",
            "-A",
            "--field-selector",
            "metadata.name=switch-proxy-login",
            "--no-headers",
        ]
    ]


def test_a_registry_login_missing_is_a_warning_not_a_stop(
    world: World, package: Path
) -> None:
    real = world.run

    def run(argv: list[str]) -> selfcheck.Ran:
        if argv[:2] == ["cosign", "verify"] and "/box@" in argv[-1]:
            return selfcheck.Ran(
                1,
                "",
                "Error: GET https://registry.example.com/v2/x/manifests/sha256-1.sig: UNAUTHORIZED: authentication required",
            )
        return real(argv)

    results = [
        r
        for r in selfcheck.check_all(settings(package), run, healthy).results
        if r.name == "signatures"
    ]
    assert [r.status for r in results] == [WARN]
    assert "box" in results[0].words and "Log in to the registry" in results[0].fix
    assert "Stop" not in results[0].fix


def test_a_rejected_signature_still_stops_even_with_auth_words_in_it(
    world: World, package: Path
) -> None:
    real = world.run

    def run(argv: list[str]) -> selfcheck.Ran:
        if argv[:2] == ["cosign", "verify"] and "/box@" in argv[-1]:
            return selfcheck.Ran(
                1,
                "",
                "Error: no matching signatures: none of the expected identities matched (credential check)",
            )
        return real(argv)

    result = by_name(selfcheck.check_all(settings(package), run, healthy))["signatures"]
    assert result.status == FAIL and "Stop" in result.fix


@pytest.mark.parametrize("nested", [False, True])
def test_images_json_is_read_flat_or_under_images(tmp_path: Path, nested: bool) -> None:
    copies = {"box": "registry.example.com/switch/box@sha256:" + "1" * 64}
    path = tmp_path / "images.json"
    path.write_text(json.dumps({"images": copies} if nested else copies))
    s = type("S", (), {"config": {"images_file": str(path)}})()
    assert selfcheck.images_file(s) == copies  # type: ignore[arg-type]


def stamp_at(seconds_ago: float) -> str:
    return datetime.fromtimestamp(NOW - seconds_ago, tz=UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def claimed(world: World, package: Path) -> selfcheck.Result:
    report = selfcheck.check_all(settings(package), world.run, healthy, lambda: NOW)
    return by_name(report)["boxes: claimed devices"]


def test_a_healthy_claimed_device_passes(world: World, package: Path) -> None:
    result = claimed(world, package)
    assert result.status == PASS and result.words.startswith("1 of 1")


def test_a_claimed_device_crash_looping_fails(world: World, package: Path) -> None:
    """Today's dummy: the claimed box's controller exits 2 on enrolment and restarts, and every line passed."""
    world.mine_status = {
        "phase": "Running",
        "conditions": [{"type": "Ready", "status": "False"}],
        "containerStatuses": [
            {
                "name": "controller",
                "restartCount": 6,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
            }
        ],
    }
    result = claimed(world, package)
    assert result.status == FAIL and "controller: CrashLoopBackOff" in result.words


def test_a_claimed_device_that_restarted_recently_fails_but_not_long_ago(
    world: World, package: Path
) -> None:
    def status(ago: float) -> dict:
        return {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
            "containerStatuses": [
                {
                    "name": "agents",
                    "restartCount": 1,
                    "state": {"running": {}},
                    "lastState": {"terminated": {"finishedAt": stamp_at(ago)}},
                }
            ],
        }

    world.mine_status = status(60)
    assert claimed(world, package).status == FAIL
    world.mine_status = status(3 * 3600)
    assert claimed(world, package).status == PASS


def test_a_claimed_device_gets_two_minutes_to_be_ready(
    world: World, package: Path
) -> None:
    def status(ago: float) -> dict:
        return {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "False"}],
            "initContainerStatuses": [
                {
                    "name": "starter",
                    "restartCount": 0,
                    "state": {"terminated": {"finishedAt": stamp_at(ago)}},
                }
            ],
        }

    world.mine_status = status(30)
    assert claimed(world, package).status == PASS
    world.mine_status = status(300)
    result = claimed(world, package)
    assert result.status == FAIL and "within 2 minutes" in result.words


def test_a_claimed_device_still_in_its_starter_warns(
    world: World, package: Path
) -> None:
    world.mine_status = {
        "phase": "Pending",
        "conditions": [{"type": "Ready", "status": "False"}],
        "initContainerStatuses": [
            {"name": "starter", "restartCount": 0, "state": {"running": {}}}
        ],
    }
    result = claimed(world, package)
    assert result.status == WARN and "waiting for its enrolment code" in result.words


def test_a_spare_needs_no_proxy_login_until_it_is_claimed(
    world: World, package: Path
) -> None:
    """egress-lists makes a device's login only once it's claimed: a spare without one is healthy."""
    world.spares_waiting = True
    world.proxy_login = False
    result = by_name(all_checks(world, package))["boxes: spare devices"]
    assert result.status == PASS and "not ready" not in result.words


IN_STARTER = {
    "phase": "Pending",
    "conditions": [{"type": "Ready", "status": "False"}],
    "initContainerStatuses": [
        {"name": "starter", "restartCount": 0, "state": {"running": {}}}
    ],
}


@pytest.mark.parametrize(
    ("login", "words"),
    [
        (True, "waiting for its enrolment code"),
        (False, "waiting for its web proxy login"),
        (None, "waiting for its enrolment code"),
    ],
)
def test_a_claimed_device_in_its_starter_says_what_it_waits_for(
    world: World, package: Path, login: bool | None, words: str
) -> None:
    world.proxy_login = login
    world.mine_status = IN_STARTER
    world.mine_nudged_ago = 30
    result = claimed(world, package)
    assert result.status == WARN and words in result.words


@pytest.mark.parametrize(
    ("login", "words"),
    [
        (False, "no web proxy login 2 minutes after it was claimed"),
        (True, "still in its starter 2 minutes after it was claimed"),
    ],
)
def test_a_device_claimed_3_minutes_ago_still_in_its_starter_fails(
    world: World, package: Path, login: bool, words: str
) -> None:
    """QA's case: claimed 3 minutes ago (the scaler's last nudge on its pod), still in its starter."""
    world.proxy_login = login
    world.mine_status = IN_STARTER
    world.mine_nudged_ago = 180
    result = claimed(world, package)
    assert result.status == FAIL and words in result.words


def test_with_no_nudge_the_latest_box_map_write_is_the_clock(
    world: World, package: Path
) -> None:
    world.proxy_login = False
    world.mine_status = IN_STARTER
    world.boxmap_written_ago = 180
    assert claimed(world, package).status == FAIL
    world.boxmap_written_ago = 60
    assert claimed(world, package).status == WARN


def test_with_no_claim_time_at_all_it_stays_a_warning(
    world: World, package: Path
) -> None:
    world.proxy_login = False
    world.mine_status = IN_STARTER
    assert claimed(world, package).status == WARN


def test_the_secrets_read_are_the_lists_and_the_proxy_login_yes_no_only(
    world: World, package: Path
) -> None:
    """Every Secret read, by `secret` or `secrets`: the four lists by name, and one list of the proxy login Secrets
    as the API server's table, which carries names and key counts and no value (the laptop's admin role; the hourly
    job never makes it). Nothing else."""
    world.mine_status = IN_STARTER
    world.mine_nudged_ago = 180
    all_checks(world, package)
    reads = [a for a in world.calls if "get" in a and ("secret" in a or "secrets" in a)]
    by_name_reads = {a[a.index("secret") + 1] for a in reads if "secret" in a}
    lists = [a for a in reads if "secrets" in a]
    assert by_name_reads <= {
        f"{base}{shard}"
        for base in ("box-map", "pool-map", "box-owners", "box-removals")
        for shard in ["", *(f"-{i}" for i in range(1, 16))]
    }
    assert lists and all(
        "metadata.name=switch-proxy-login" in a
        and "-o" not in a
        and "--sort-by" not in a
        and "--raw" not in a
        for a in lists
    )
    assert not any(
        "--raw" in a and "/secrets" in a[a.index("--raw") + 1] for a in world.calls
    )


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ("422 switch", PASS),
        ("404 switch", PASS),
        ("404 other", FAIL),
        ("503 other", FAIL),
        ("200 other", FAIL),
        ("0 unreachable", FAIL),
        (None, WARN),
    ],
)
def test_the_box_server_address_must_answer_enrolment_as_switch(
    world: World, package: Path, answer: str | None, status: str
) -> None:
    world.enrol_answer = answer
    assert (
        by_name(all_checks(world, package))[
            "boxes: box server answers enrolment"
        ].status
        == status
    )
    probe = [a for a in world.calls if selfcheck.ENROL_PROBE_PY in a]
    assert probe and "https://boxes-api.switch.example.com" in probe[0]


#: What answers the probe: the body and status a fake server gives on each path, and what the probe must say.
ANSWERS = {
    "/bridge": (
        422,
        b'{"detail": {"code": "invalid_code", "message": "no"}}',
        "enrol 422 switch",
    ),
    "/envelope": (
        403,
        b'{"error": {"code": "enrollment_refused", "message": "no", "retryable": false}}',
        "enrol 403 switch",
    ),
    # QA E1: FastAPI's own 404 for a route it doesn't have. The controller calls this "not the Switch API".
    "/fastapi404": (404, b'{"detail": "Not Found"}', "enrol 404 other"),
    # QA E2: a load balancer or proxy error page.
    "/html503": (503, b"<html>503 Service Unavailable</html>", "enrol 503 other"),
    "/alb404": (404, b"<html>404</html>", "enrol 404 other"),
    "/empty": (502, b"", "enrol 502 other"),
}


def test_the_enrolment_probe_classifies_what_answers_as_the_controller_does() -> None:
    """The probe itself, against a local server."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            status, body, _ = ANSWERS[self.path.split("/v1/")[0]]
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    probe = selfcheck.ENROL_PROBE_PY.replace("context=ctx", "context=None")
    try:
        for prefix, (_s, _b, want) in ANSWERS.items():
            out = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    probe,
                    f"http://127.0.0.1:{port}{prefix}",
                    "-",
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert out == want, prefix
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    ("body", "switch"),
    [
        ({"error": {"code": "x", "message": "m", "retryable": False}}, True),
        (
            {
                "error": {
                    "code": "x",
                    "message": "m",
                    "retryable": True,
                    "retry_after_s": 5,
                }
            },
            True,
        ),
        ({"error": {"code": "", "message": "m", "retryable": False}}, False),
        ({"error": {"code": "x", "message": "m"}}, False),
        (
            {
                "error": {
                    "code": "x",
                    "message": "m",
                    "retryable": False,
                    "retry_after_s": -1,
                }
            },
            False,
        ),
        ({"detail": {"code": "invalid_code", "message": "m"}}, True),
        ({"detail": {"code": ""}}, False),
        ({"detail": "Not Found"}, False),
        ({"detail": [{"loc": ["body"], "msg": "field required"}]}, False),
        (None, False),
        ([], False),
    ],
)
def test_switch_answer_is_pinned_to_the_box_controllers_rule(
    body: object, switch: bool
) -> None:
    """agent-controller `api.ts` `failure()`: an `errorEnvelopeSchema` envelope, or `{"detail": {"code": <non-empty>}}`."""
    assert selfcheck.switch_answer(body) is switch


@pytest.mark.parametrize(
    "out",
    [
        '{"apiVersion": "v1", "items": []}\n',
        "apiVersion: v1\nitems: []\n",
        "agents-box-k1-a   switch-proxy-login   Opaque   1\n",
    ],
)
def test_proxy_logins_that_arent_the_five_column_table_are_unread(
    world: World, package: Path, out: str
) -> None:
    real = world.run

    def run(argv: list[str]) -> selfcheck.Ran:
        if "--no-headers" in argv:
            return selfcheck.Ran(0, out, "")
        return real(argv)

    report = by_name(selfcheck.check_all(settings(package), run, healthy, lambda: NOW))
    result = report["boxes: claimed devices"]
    assert (
        result.status == WARN and "couldn't read the web proxy logins" in result.words
    )


def test_kubectl_runs_without_the_persons_kuberc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict] = []

    def fake(argv, **kw):  # type: ignore[no-untyped-def]
        seen.append(kw["env"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(selfcheck.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(selfcheck.subprocess, "run", fake)
    selfcheck.run_command(["kubectl", "get", "nodes"])
    selfcheck.run_command(["aws", "--version"])
    assert seen[0]["KUBECTL_KUBERC"] == "false"
    assert seen[1].get("KUBECTL_KUBERC") == os.environ.get("KUBECTL_KUBERC")


def test_no_proxy_login_secret_at_all_is_no_login(package: Path) -> None:
    """On the dummy a spare has no switch-proxy-login Secret, so no row: the same as DATA 0."""
    s = type(
        "S",
        (),
        {
            "config": {"boxes": {"context": "switch-boxes"}},
            "kubectl": lambda self, *a: ["kubectl", *a],
        },
    )()
    out = TABLE.format(ns="agents-box-k1-b", data=2)
    found = selfcheck.proxy_logins(s, lambda argv: selfcheck.Ran(0, out, ""))  # type: ignore[arg-type]
    assert found == {"agents-box-k1-b"} and "agents-box-k1-a" not in found
    assert selfcheck.proxy_logins(s, lambda argv: selfcheck.Ran(0, "", "")) == set()  # type: ignore[arg-type]


def test_every_row_counts_past_kubectls_500_row_pages(package: Path) -> None:
    """kubectl fetches the list 500 at a time (limit=500, then continue) and prints every row: all are counted."""
    s = type(
        "S",
        (),
        {
            "config": {"boxes": {"context": "switch-boxes"}},
            "kubectl": lambda self, *a: ["kubectl", *a],
        },
    )()
    out = "".join(
        TABLE.format(ns=f"agents-box-k1-{i:016x}", data=1 + i % 2) for i in range(1234)
    )
    found = selfcheck.proxy_logins(s, lambda argv: selfcheck.Ran(0, out, ""))  # type: ignore[arg-type]
    assert found is not None and len(found) == 1234


def test_the_autoscaler_under_its_charts_own_name_is_a_warning_not_a_fail(
    world: World, package: Path
) -> None:
    """The dummy: installed without fullnameOverride, so it runs as cluster-autoscaler-aws-cluster-autoscaler."""
    world.deployments[("kube-system", "cluster-autoscaler-aws-cluster-autoscaler")] = (
        world.deployments.pop(("kube-system", "cluster-autoscaler"))
    )
    result = by_name(all_checks(world, package))["boxes: node autoscaler"]
    assert result.status == WARN
    assert "found as cluster-autoscaler-aws-cluster-autoscaler" in result.words
    assert "fullnameOverride=cluster-autoscaler" in result.fix


def test_no_autoscaler_under_any_name_still_fails(world: World, package: Path) -> None:
    world.deployments.pop(("kube-system", "cluster-autoscaler"))
    result = by_name(all_checks(world, package))["boxes: node autoscaler"]
    assert result.status == FAIL and result.words == "not found"
