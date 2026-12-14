import json
import os
import subprocess
import sys
from pathlib import Path
from time import time
from unittest.mock import patch

import pytest

from switch_hosted_controller import cli
from switch_hosted_controller.health import check_health

FIXTURES = Path(__file__).parent / "fixtures"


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


def test_touch_health_does_not_crash_when_target_is_a_directory(tmp_path: Path, monkeypatch):
    health_dir = tmp_path / "health"
    health_dir.mkdir()
    monkeypatch.setattr(cli, "_HEALTH_PATH", health_dir)

    cli._touch_health()

    assert health_dir.is_dir()
    assert cli._health(900) == 1


def test_touch_and_check_health_reject_file_owned_by_another_user(tmp_path: Path, monkeypatch):
    health_file = tmp_path / "health"
    health_file.write_text(f"{time()}\n")
    monkeypatch.setattr(cli, "_HEALTH_PATH", health_file)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)

    cli._touch_health()

    assert cli._health(900) == 1
    assert check_health(health_file, 900) == 1


def test_touch_health_handles_replace_permission_error_without_crashing(
    tmp_path: Path, monkeypatch
):
    health_file = tmp_path / "health"
    monkeypatch.setattr(cli, "_HEALTH_PATH", health_file)
    with patch.object(Path, "replace", side_effect=PermissionError("operation not permitted")):
        cli._touch_health()
    assert list(tmp_path.iterdir()) == []


def test_reconcile_once_and_health_use_controller_directory(tmp_path: Path):
    raw = json.loads((FIXTURES / "controller.json").read_text())
    raw["state_db_path"] = str(tmp_path / "state.db")
    raw["lock_path"] = str(tmp_path / "controller.lock")
    config_path = tmp_path / "controller.json"
    config_path.write_text(json.dumps(raw))

    with (
        patch("switch_hosted_controller.cli.boto3"),
        patch("switch_hosted_controller.cli.Ec2Cloud"),
    ):
        assert cli.main(["--config", str(config_path), "reconcile-once"]) == 0
    assert (tmp_path / "health").is_file()
    assert cli.main(["--config", str(config_path), "health", "--max-age", "900"]) == 0
