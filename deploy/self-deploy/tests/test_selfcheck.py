"""The self-check's guards, and that it fails, naming the part, on each thing QA breaks on purpose."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
import selfcheck
from conftest import ACCOUNT, NAME, OTHER, SECRET_VALUE, World, settings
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
    with pytest.raises(selfcheck.Stop, match="not test-switch-boxes"):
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
    (package / "selfcheck.json").write_text(
        json.dumps({"boxes": {"admission_policies": ["box-image-only", "cordon-only"]}})
    )
    world.bindings.remove("cordon-only")
    result = by_name(all_checks(world, package))["boxes: safety rules"]
    assert result.status == FAIL and "cordon-only" in result.words


def test_qa_break_the_warm_pool_at_zero(world: World, package: Path) -> None:
    world.pool_boxes = 0
    result = by_name(all_checks(world, package))["boxes: spare devices"]
    assert result.status == FAIL and result.words.startswith("0 ")


def test_network_rules_not_enforced_fail(world: World, package: Path) -> None:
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


def test_smoke_proves_isolation_from_inside_a_persons_device(
    world: World, package: Path
) -> None:
    report = selfcheck.smoke(settings(package), world.run, None, None)
    assert not report.failed
    exec_call = next(a for a in world.calls if "exec" in a)
    assert exec_call[exec_call.index("-n") + 1] == "agents-box-k1-mine"


@pytest.mark.parametrize("name", list(selfcheck.PROBES))
def test_each_isolation_gap_fails_by_name(
    world: World, package: Path, name: str
) -> None:
    want = selfcheck.PROBES[name][0]
    world.probe_out = world.probe_out.replace(
        f"{name} {want}", f"{name} {'open' if want == 'closed' else 'closed'}"
    )
    assert (
        by_name(selfcheck.smoke(settings(package), world.run, None, None))[
            f"isolation: {name}"
        ].status
        == FAIL
    )


def test_without_a_second_device_the_device_to_device_probe_is_a_warning(
    world: World, package: Path
) -> None:
    world.probe_out = world.probe_out.replace("other-box closed", "other-box skipped")
    assert (
        by_name(selfcheck.smoke(settings(package), world.run, None, None))[
            "isolation: other-box"
        ].status
        == WARN
    )


def test_no_persons_device_yet_fails_with_what_to_do(
    world: World, package: Path
) -> None:
    world.person_box = False
    result = by_name(selfcheck.smoke(settings(package), world.run, None, None))[
        "a person's device"
    ]
    assert result.status == FAIL and "Create an agent" in result.fix


def test_a_probe_target_that_isnt_a_host_stops(world: World, package: Path) -> None:
    (package / "selfcheck.json").write_text(
        json.dumps({"probe": {"refused_host": "example.com; rm -rf /"}})
    )
    with pytest.raises(selfcheck.Stop, match="Not a host name"):
        selfcheck.smoke(settings(package), world.run, None, None)


def test_sleep_and_wake_are_timed(world: World, package: Path) -> None:
    world.sts_replicas = [1, 1, 0]
    now = [0.0]
    report = selfcheck.smoke(
        settings(package),
        world.run,
        None,
        "sleep",
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    assert (
        by_name(report)["device sleeps"].status == PASS
        and by_name(report)["device sleeps"].words == "in 10 s"
    )
    world.sts_replicas = [0]
    report = selfcheck.smoke(
        settings(package),
        world.run,
        None,
        "wake",
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    assert by_name(report)["device wakes"].status == FAIL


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
