"""`switch-hosted-migration`'s own checks, before anything touches the
database: a box cluster must be configured, `--operator` must be on the operators list, and the
copy report must be exactly its four counts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from switch_core import hosted_migration_cli as cli
from switch_core.visibility.hosted_migration import Leftovers, MigrationRecord


def _report(tmp_path: Path, body: object) -> Path:
    path = tmp_path / "report.json"
    path.write_text(json.dumps(body))
    return path


def test_a_copy_report_is_exactly_its_keys(tmp_path: Path) -> None:
    report = cli.read_copy_report(
        _report(
            tmp_path,
            {
                "machine_id": "m-1",
                "workspaces": ["t-1"],
                "files": 3,
                "bytes": 10,
                "symlinks_skipped": 1,
                "refused": 2,
                "checksum_mismatches": 0,
                "source_volume_id": "vol-0123456789abcdef0",
                "seconds": 5,
            },
        )
    )
    assert report.machine_id == "m-1" and report.workspaces == ("t-1",)
    assert (report.files, report.bytes, report.symlinks_skipped) == (3, 10, 1)
    assert (report.refused, report.checksum_mismatches, report.seconds) == (2, 0, 5)
    assert report.source_volume_id == "vol-0123456789abcdef0"


@pytest.mark.parametrize(
    "body",
    [
        {"machine_id": "m-1", "workspaces": ["t-1"], "files": 3, "bytes": 10},
        {
            "machine_id": "m-1",
            "workspaces": "t-1",
            "files": 3,
            "bytes": 10,
            "symlinks_skipped": 0,
        },
        {
            "machine_id": "m-1",
            "files": 3,
            "bytes": 10,
            "symlinks_skipped": 0,
            "names": ["a"],
        },
        {"machine_id": 7, "files": 3, "bytes": 10, "symlinks_skipped": 0},
        ["m-1", 3, 10, 0],
    ],
)
def test_anything_else_is_refused(tmp_path: Path, body: object) -> None:
    with pytest.raises(cli.CommandError):
        cli.read_copy_report(_report(tmp_path, body))


def test_a_report_too_large_to_be_counts_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "report.json"
    path.write_text(" " * (cli.MAX_REPORT_BYTES + 1))
    with pytest.raises(cli.CommandError, match="too large"):
        cli.read_copy_report(path)


def test_the_operator_must_be_on_the_list(tmp_path: Path) -> None:
    listed = tmp_path / "operators.json"
    listed.write_text(json.dumps({"operators": ["op-1"]}))
    listed.chmod(0o600)
    config = SimpleNamespace(visibility_operators_path=str(listed))
    cli._require_operator(config, "op-1")  # type: ignore[arg-type]
    with pytest.raises(cli.CommandError, match="operators list"):
        cli._require_operator(config, "someone-else")  # type: ignore[arg-type]


def test_the_record_is_exactly_its_eight_keys() -> None:
    empty = cli.record_body(
        MigrationRecord(None, None, None, None, None, None, None, 0)
    )
    assert empty == {
        **dict.fromkeys(
            [
                "machine_id",
                "owner_keyed_id",
                "step",
                "v1_instance_id",
                "v1_data_volume_id",
                "snapshot_id",
                "done_at",
            ]
        ),
        "attempt": 0,
    }
    done = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    full = cli.record_body(
        MigrationRecord(
            "m-1",
            "k1.user.abc",
            "done",
            "i-0123456789abcdef0",
            "vol-0123456789abcdef0",
            "snap-0123456789abcdef0",
            done,
            2,
        )
    )
    assert set(full) == set(empty)
    assert full["attempt"] == 2
    assert full["done_at"] == done.isoformat()
    assert json.loads(json.dumps(full)) == full


def test_record_takes_a_person_and_no_operator() -> None:
    arguments = cli._parser().parse_args(["record", "u-1"])
    assert arguments.command == "record" and arguments.person == "u-1"
    assert not hasattr(arguments, "operator")


async def test_without_a_box_cluster_nothing_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server with no box cluster configured refuses every command before it touches the database."""
    monkeypatch.setattr(cli, "load_hosted_settings", lambda _path: None)
    monkeypatch.setattr(cli, "load_keyed_id_key", lambda _config: None)
    monkeypatch.setattr(cli, "set_box_cluster", lambda _settings, _key: False)

    def no_database(_config: object) -> None:
        raise AssertionError("the database was touched")

    monkeypatch.setattr(cli, "create_engine_from_config", no_database)
    config = SimpleNamespace(hosted_controller_config_path=None)
    arguments = cli._parser().parse_args(["plan", "u-1"])
    with pytest.raises(cli.CommandError, match="no box cluster is configured"):
        await cli._run(config, arguments)  # type: ignore[arg-type]


def test_the_leftovers_commands_parse_and_the_close_needs_an_operator() -> None:
    assert cli._parser().parse_args(["leftovers"]).command == "leftovers"
    closed = cli._parser().parse_args(
        ["leftovers-destroyed", "m-1", "--operator", "op-1", "--execute"]
    )
    assert (closed.machine_id, closed.operator, closed.execute) == ("m-1", "op-1", True)
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["leftovers-destroyed", "m-1"])


def test_a_leftovers_item_prints_the_machine_its_time_and_the_resources() -> None:
    item = Leftovers(
        "m-1",
        datetime(2026, 11, 30, tzinfo=UTC),
        {
            "instance_id": "i-0abc",
            "data_volume_id": "vol-0abc",
            "snapshot_id": None,
            "copy_source_volume_id": None,
        },
    )
    assert cli.leftovers_body(item) == {
        "machine_id": "m-1",
        "handed_over_at": "2026-11-30T00:00:00+00:00",
        "instance_id": "i-0abc",
        "data_volume_id": "vol-0abc",
        "snapshot_id": None,
        "copy_source_volume_id": None,
    }
