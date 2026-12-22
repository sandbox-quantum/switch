"""Teardown: the person confirms, Kubernetes goes first, nothing is destroyed while the clusters' load balancers and
disks remain, and it never deletes an AWS resource itself."""

from __future__ import annotations

from pathlib import Path

import pytest
import selfcheck
import teardown
from conftest import NAME, OTHER, World, settings


def answers(*replies: str):  # type: ignore[no-untyped-def]
    queue = list(replies)
    return lambda prompt: queue.pop(0)


def changes(world: World) -> list[list[str]]:
    """Every command that changes something, in order."""
    out = []
    for argv in world.calls:
        if argv[0] == "helm" and "uninstall" in argv:
            out.append(argv)
        elif argv[0] == "kubectl" and "delete" in argv:
            out.append(argv)
        elif argv[0] == "terraform" and ("apply" in argv or "destroy" in argv):
            out.append(argv)
    return out


def quick(world: World, package: Path, *replies: str) -> selfcheck.Report:
    now = [0.0]
    return teardown.teardown(
        settings(package),
        world.run,
        answers(*replies),
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )


def test_it_removes_kubernetes_first_then_applies_the_approved_destroy_plan(
    world: World, package: Path
) -> None:
    report = quick(world, package, NAME, "yes")
    assert not report.failed, report.results
    done = changes(world)
    assert (
        done[-1][:2] == ["terraform", f"-chdir={package / 'terraform'}"]
        and done[-1][-1] == "destroy.plan"
    )
    assert all(argv[0] in ("helm", "kubectl") for argv in done[:-1])
    assert any("uninstall" in a and "switch-boxes" in a for a in done) and any(
        "pvc" in a for a in done
    )


def test_it_never_deletes_an_aws_resource_itself(world: World, package: Path) -> None:
    quick(world, package, NAME, "yes")
    for argv in world.calls:
        if argv[0] == "aws":
            assert not any(
                part.startswith(("delete", "terminate", "release", "remove"))
                for part in argv[1:3]
            ), argv


def test_a_wrong_name_changes_nothing(world: World, package: Path) -> None:
    with pytest.raises(selfcheck.Stop, match="Not confirmed"):
        quick(world, package, "something-else")
    assert changes(world) == []


def test_another_account_stops_it_before_anything(world: World, package: Path) -> None:
    world.account = OTHER
    with pytest.raises(selfcheck.Stop, match="Account doesn't match"):
        quick(world, package, NAME, "yes")
    assert changes(world) == []


def test_a_protected_database_stops_it_before_the_destroy(
    world: World, package: Path
) -> None:
    tfvars = package / "terraform" / "switch.tfvars"
    tfvars.write_text(
        tfvars.read_text().replace(
            "deletion_protection = false", "deletion_protection = true"
        )
    )
    with pytest.raises(selfcheck.Stop, match="deletion_protection = false"):
        quick(world, package, NAME, "yes")
    assert not any(a[0] == "terraform" for a in changes(world))


def test_nothing_is_destroyed_while_the_clusters_disks_remain(
    world: World, package: Path
) -> None:
    world.leftover_volumes = [["vol-1"]]
    with pytest.raises(selfcheck.Stop, match="still there"):
        quick(world, package, NAME, "yes")
    assert not any(a[0] == "terraform" for a in changes(world))


def test_it_waits_for_the_disks_to_go(world: World, package: Path) -> None:
    world.leftover_volumes = [["vol-1"], ["vol-1"], [], []]
    report = quick(world, package, NAME, "yes")
    assert not report.failed


def test_a_destroy_plan_that_does_more_than_delete_stops(
    world: World, package: Path
) -> None:
    world.destroy_actions = ["delete", "create"]
    with pytest.raises(selfcheck.Stop, match="more than delete"):
        quick(world, package, NAME, "yes")
    assert not any(a[-1] == "destroy.plan" and "apply" in a for a in changes(world))


def test_the_destroy_needs_a_yes(world: World, package: Path) -> None:
    with pytest.raises(selfcheck.Stop, match="Not confirmed"):
        quick(world, package, NAME, "no")
    assert not any("apply" in a for a in changes(world))


def test_anything_still_tagged_fails_and_keys_waiting_are_expected(
    world: World, package: Path
) -> None:
    world.tagged = [
        "arn:aws:kms:us-east-2:000000000000:key/abc",
        "arn:aws:ec2:us-east-2:000000000000:natgateway/nat-1",
    ]
    report = {r.name: r for r in quick(world, package, NAME, "yes").results}
    assert (
        report["left behind"].status == selfcheck.FAIL
        and "natgateway" in report["left behind"].words
    )
    assert report["waiting to be deleted by AWS"].status == selfcheck.WARN


def test_a_rerun_after_the_clusters_are_gone_still_destroys_and_checks(
    world: World, package: Path
) -> None:
    world.eks_clusters = []
    report = quick(world, package, NAME, "yes")
    assert not report.failed
    assert not any(a[0] in ("helm", "kubectl") for a in changes(world))


def test_it_refuses_to_run_without_a_person_at_a_terminal(
    package: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert teardown.main([]) == 2
    assert "run it yourself" in capsys.readouterr().err
