import json
import os
import subprocess
import sys
from pathlib import Path
from time import time
from unittest.mock import patch

import pytest

from switch_hosted_controller import cli
from switch_hosted_controller.health import (
    check_health,
    default_health_path,
    is_secure_dir,
)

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


def test_default_health_path_is_not_in_shared_tmp():
    assert default_health_path().parent != Path("/tmp")
    assert cli._HEALTH_PATH.parent != Path("/tmp")


def test_touch_and_check_health_reject_shared_or_world_writable_directory(
    tmp_path: Path, monkeypatch
):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    shared_dir.chmod(0o1777)
    try:
        health_file = shared_dir / "health"
        monkeypatch.setattr(cli, "_HEALTH_PATH", health_file)
        cli._touch_health()
        assert not health_file.exists()

        health_file.write_text(f"{time()}\n")
        assert cli._health(900) == 1
    finally:
        shared_dir.chmod(0o700)


def test_is_secure_dir_accepts_root_owned_fsgroup_pvc_mount(tmp_path: Path, monkeypatch):
    import stat as stat_mod
    from types import SimpleNamespace

    pvc_mount = tmp_path / "pvc"
    pvc_mount.mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: 10001)
    monkeypatch.setattr(os, "getegid", lambda: 10001)

    # Kubernetes PVC mounted with fsGroup: 10001 -> root-owned, group 10001, mode 02775
    monkeypatch.setattr(
        os,
        "lstat",
        lambda _p: SimpleNamespace(st_mode=stat_mod.S_IFDIR | 0o2775, st_uid=0, st_gid=10001),
    )
    assert is_secure_dir(pvc_mount) is True

    # Root-owned directory with a different group (e.g. /var/lib) is rejected
    monkeypatch.setattr(
        os,
        "lstat",
        lambda _p: SimpleNamespace(st_mode=stat_mod.S_IFDIR | 0o755, st_uid=0, st_gid=0),
    )
    assert is_secure_dir(pvc_mount) is False

    # Root-owned world-writable / sticky directory (e.g. /tmp) is rejected
    monkeypatch.setattr(
        os,
        "lstat",
        lambda _p: SimpleNamespace(st_mode=stat_mod.S_IFDIR | 0o1777, st_uid=0, st_gid=10001),
    )
    assert is_secure_dir(pvc_mount) is False


def test_touch_health_survives_directory_collision_and_cleans_temp_file(
    tmp_path: Path, monkeypatch
):
    health_dir = tmp_path / "health"
    health_dir.mkdir()
    monkeypatch.setattr(cli, "_HEALTH_PATH", health_dir)

    cli._touch_health()

    assert [path.name for path in tmp_path.iterdir()] == ["health"]
    assert cli._health(900) == 1


def test_check_health_rejects_symlink_or_world_writable_file(tmp_path: Path):
    real = tmp_path / "real"
    real.write_text(f"{time()}\n")
    link = tmp_path / "health-link"
    link.symlink_to(real)
    assert check_health(link, 600) == 1

    real.chmod(0o666)
    assert check_health(real, 600) == 1


def test_cli_reconcile_and_health_use_controller_directory(tmp_path: Path):
    raw = json.loads((FIXTURES / "controller.json").read_text())
    raw["state_db_path"] = str(tmp_path / "state.db")
    raw["lock_path"] = str(tmp_path / "controller.lock")
    config_path = tmp_path / "controller.json"
    config_path.write_text(json.dumps(raw))

    with patch("switch_hosted_controller.cli.boto3"):
        assert cli.main(["--config", str(config_path), "reconcile-once"]) == 0
    health_file = tmp_path / "health"
    assert health_file.is_file()
    assert health_file.stat().st_mode & 0o777 == 0o600
    assert cli.main(["--config", str(config_path), "health", "--max-age", "600"]) == 0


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
