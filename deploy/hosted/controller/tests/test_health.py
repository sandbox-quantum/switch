import os
import subprocess
import sys
from pathlib import Path
from time import time

import pytest

from switch_hosted_controller import cli
from switch_hosted_controller.health import check_health


def test_chart_liveness_age_is_accepted(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "_HEALTH_PATH", tmp_path / "health")
    cli._touch_health()
    assert cli._health(900) == 0


def test_touch_health_does_not_follow_symlink(tmp_path: Path, monkeypatch):
    target = tmp_path / "sensitive.txt"
    target.write_text("secret data")
    health_link = tmp_path / "health"
    health_link.symlink_to(target)
    monkeypatch.setattr(cli, "_HEALTH_PATH", health_link)

    cli._touch_health()

    assert target.read_text() == "secret data"
    assert not health_link.is_symlink()
    assert cli._health(900) == 0


def test_the_heartbeat_is_not_written_through_a_planted_link(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_HEALTH_PATH", tmp_path / "health")
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    (tmp_path / f"health.{os.getpid()}").symlink_to(victim)

    cli._touch_health()

    assert victim.read_text() == "untouched"
    assert cli._health(900) == 0
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "health",
        f"health.{os.getpid()}",
        "victim",
    ]


@pytest.mark.parametrize("contents", [None, "invalid", "nan", "0", str(time() + 7200)])
def test_probe_rejects_missing_invalid_or_stale_heartbeat(tmp_path, contents):
    path = tmp_path / "health"
    if contents is not None:
        path.write_text(contents)
    assert check_health(path, 600) == 1


def test_probe_does_not_load_aws_sdk():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import switch_hosted_controller.health; "
            "assert 'boto3' not in sys.modules; assert 'botocore' not in sys.modules",
        ],
        check=True,
        timeout=5,
    )


def test_default_health_path_is_not_fixed_file_in_world_writable_tmp():
    assert cli._HEALTH_PATH != Path("/tmp/switch-hosted-controller-health")


def test_touch_health_handles_preexisting_directory_without_crashing(tmp_path: Path, monkeypatch):
    health_dir = tmp_path / "health"
    health_dir.mkdir(mode=0o755)
    monkeypatch.setattr(cli, "_HEALTH_PATH", health_dir)

    cli._touch_health()
    assert health_dir.is_file()
    assert cli._health(900) == 0

    health_dir.unlink()
    health_dir.mkdir(mode=0o755)
    (health_dir / "occupied").write_text("1")

    cli._touch_health()
    assert cli._health(900) == 1
    assert [p.name for p in tmp_path.iterdir()] == ["health"]


def test_probe_rejects_symlink_and_world_writable_heartbeat(tmp_path: Path):
    target = tmp_path / "target"
    target.write_text(f"{time()}\n")
    link = tmp_path / "health_link"
    link.symlink_to(target)
    assert check_health(link, 600) == 1

    world_writable = tmp_path / "health_world"
    world_writable.write_text(f"{time()}\n")
    world_writable.chmod(0o666)
    assert check_health(world_writable, 600) == 1
