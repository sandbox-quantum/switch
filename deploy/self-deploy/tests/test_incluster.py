"""The hourly in-cluster job: what it reads, how, and what it posts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import selfcheck
from conftest import NOW, SECRET_VALUE, World, settings
from selfcheck import FAIL, PASS

SPEC = json.loads(
    (Path(selfcheck.__file__).parent / "incluster-checks.json").read_text()
)


def intake_accepts(body: dict) -> bool:
    """The intake's contract, as Core's validator has it: a copy, so a change to either is seen here."""
    if set(body) != {"ran_at", "results"} or not isinstance(body["results"], list):
        return False
    if (
        len(body["results"]) > SPEC["max_results"]
        or len(json.dumps(body)) > SPEC["max_bytes"]
    ):
        return False
    return all(
        set(r) == {"check", "state", "reason"}
        and r["check"] in SPEC["checks"]
        and r["state"] in SPEC["states"]
        and re.fullmatch(SPEC["reason_pattern"], r["reason"])
        for r in body["results"]
    )


def in_cluster(tmp_path: Path) -> selfcheck.Settings:
    return selfcheck.in_cluster_settings(tmp_path / "none.json")


def test_every_line_the_job_reports_is_a_fixed_check(
    world: World, tmp_path: Path
) -> None:
    world.spares_waiting = True
    report = selfcheck.check_incluster(in_cluster(tmp_path), world.run, lambda: NOW)
    names = [r.name for r in report.results]
    assert set(names) <= set(selfcheck.INCLUSTER_CHECKS)
    assert set(names) == set(selfcheck.INCLUSTER_CHECKS)


def test_the_job_only_reads_the_api_and_never_probes_enrolment(
    world: World, tmp_path: Path
) -> None:
    """Security's must-fix: the boxes enrol at the public address, and the job's traffic stays in the VPC, so the job
    has no enrolment probe and runs nothing but API reads."""
    calls: list[str] = []

    def api(path: str) -> tuple[int, str]:
        calls.append(path)
        return 404, ""

    run = selfcheck.in_cluster_runner(api)
    report = selfcheck.check_incluster(in_cluster(tmp_path), run, lambda: NOW)
    assert calls and not any("fieldSelector" in c for c in calls)
    assert "boxes: box server answers enrolment" not in {r.name for r in report.results}
    assert run(["python3", "-I", "-c", "print(1)"]).code == 127
    assert (
        run(["kubectl", "--context", "x", "exec", "deploy/y", "--", "python3"]).code
        != 0
    )


def test_the_laptop_run_still_probes_enrolment(world: World, package: Path) -> None:
    """The probe that would have caught today's P1 stays where it matters: install and update."""
    report = selfcheck.check_all(
        settings(package), world.run, lambda url: 200, lambda: NOW
    )
    assert "boxes: box server answers enrolment" in {r.name for r in report.results}


def test_each_kubectl_read_the_checks_make_maps_to_an_api_path(
    world: World, tmp_path: Path
) -> None:
    world.spares_waiting = True
    selfcheck.check_incluster(in_cluster(tmp_path), world.run, lambda: NOW)
    reads = [
        a
        for a in world.calls
        if a[:1] == ["kubectl"] and "exec" not in a and "--no-headers" not in a
    ]
    assert reads
    unmapped = [a for a in reads if selfcheck.kubectl_to_path(a) is None]
    assert unmapped == []


@pytest.mark.parametrize(
    ("args", "path"),
    [
        (
            [
                "-n",
                "switch-hosted",
                "get",
                "deployment",
                "switch-box-operator",
                "-o",
                "json",
            ],
            "/apis/apps/v1/namespaces/switch-hosted/deployments/switch-box-operator",
        ),
        (
            ["get", "pods", "-A", "-l", "app=switch-box", "-o", "json"],
            "/api/v1/pods?labelSelector=app%3Dswitch-box",
        ),
        (
            ["get", "nodes", "-l", "switch.dev/pool=agents", "-o", "json"],
            "/api/v1/nodes?labelSelector=switch.dev/pool%3Dagents",
        ),
        (
            ["get", "storageclass", "gp3", "-o", "json"],
            "/apis/storage.k8s.io/v1/storageclasses/gp3",
        ),
        (
            ["-n", "switch-hosted", "get", "secret", "box-map", "-o", "json"],
            "/api/v1/namespaces/switch-hosted/secrets/box-map",
        ),
        (["get", "secrets", "-A", "-o", "go-template={{.}}"], None),
        (["delete", "pod", "x"], None),
    ],
)
def test_kubectl_paths(args: list[str], path: str | None) -> None:
    argv = ["kubectl", "--kubeconfig", "/x", "--context", "switch-boxes", *args]
    assert selfcheck.kubectl_to_path(argv) == path


def test_the_job_reads_the_cluster_through_the_api_alone(
    world: World, tmp_path: Path
) -> None:
    """Every read through the API translation gives the same answers as kubectl would: the whole run passes."""

    def api(path: str) -> tuple[int, str]:
        ran = world.run(
            ["kubectl", "--kubeconfig", "/x", "--context", "switch-boxes", *back(path)]
        )
        return (200, ran.out) if ran.code == 0 else (404, "")

    def back(path: str) -> list[str]:
        for word, (prefix, plural, _ns) in selfcheck.KINDS.items():
            if f"/{plural}" in path and path.startswith(f"/{prefix}/"):
                rest = path.split(f"/{plural}", 1)[1]
                name, _, query = rest.lstrip("/").partition("?")
                ns = (
                    path.split("namespaces/")[1].split("/")[0]
                    if "namespaces/" in path
                    else None
                )
                argv = (["-n", ns] if ns else []) + ["get", word]
                argv += [name] if name else ["-A"]
                if query:
                    argv += ["-l", query.split("=", 1)[1].replace("%3D", "=")]
                return argv + ["-o", "json"]
        raise AssertionError(path)

    world.spares_waiting = True
    run = selfcheck.in_cluster_runner(api)
    report = {
        r.name: r
        for r in selfcheck.check_incluster(
            in_cluster(tmp_path), run, lambda: NOW
        ).results
    }
    assert report["boxes: spare devices"].status == PASS
    assert report["boxes: claimed devices"].status == PASS
    assert "proxy logins" not in report["boxes: claimed devices"].words
    assert report["boxes: box operator"].status == PASS


def test_the_posted_reasons_are_counts_and_fixed_words_only() -> None:
    report = selfcheck.Report("incluster")
    report.add(
        FAIL, "boxes: spare devices", '0 ready <script>"x"</script> ' + "y" * 300
    )
    report.add(PASS, "boxes: not a fixed check", "anything")
    body = selfcheck.payload(report, NOW)
    assert [r["check"] for r in body["results"]] == ["boxes: spare devices"]
    reason = body["results"][0]["reason"]
    assert len(reason) <= selfcheck.REASON_MAX and not any(c in reason for c in '<>"')
    assert body["results"][0]["state"] == "fail" and body["ran_at"].endswith("Z")


def test_post_needs_its_token_and_ca(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    code = selfcheck.main(
        [
            "incluster",
            "--config",
            str(tmp_path / "x.json"),
            "--post",
            "https://core.example.com",
        ],
        run=lambda argv: selfcheck.Ran(1, "", "no"),
    )
    assert code == 2 and "SWITCH_SELFCHECK_TOKEN_FILE" in capsys.readouterr().err


def test_post_sends_the_payload_with_the_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    token, ca = tmp_path / "token", tmp_path / "ca.crt"
    token.write_text("t")
    ca.write_text("pem")
    monkeypatch.setenv("SWITCH_SELFCHECK_TOKEN_FILE", str(token))
    monkeypatch.setenv("SWITCH_SELFCHECK_CORE_CA", str(ca))
    sent: list[tuple[str, dict]] = []

    def post(url: str, token_file: Path, ca_file: Path, body: dict) -> int:
        sent.append((url, body))
        return 204

    monkeypatch.setattr(selfcheck, "post_report", post)
    world.pods_ready = (
        False  # the spares line FAILs: posted all the same, and the job succeeds
    )
    code = selfcheck.main(
        [
            "incluster",
            "--config",
            str(tmp_path / "x.json"),
            "--post",
            "https://boxes-api.example.com",
            "--json",
        ],
        run=world.run,
    )
    assert code == 0 and sent and sent[0][0] == "https://boxes-api.example.com"
    assert {r["check"] for r in sent[0][1]["results"]} <= set(
        selfcheck.INCLUSTER_CHECKS
    )
    assert len(json.dumps(sent[0][1])) < 64 * 1024


def test_every_result_the_job_posts_passes_the_intakes_contract(
    world: World, tmp_path: Path
) -> None:
    for change in (
        {},
        {"pods_ready": False},
        {"spares_waiting": True},
        {"enrol_answer": "404 other"},
    ):
        w = World()
        for k, v in change.items():
            setattr(w, k, v)
        report = selfcheck.check_incluster(in_cluster(tmp_path), w.run, lambda: NOW)
        body = selfcheck.payload(report, NOW)
        assert body["results"] and intake_accepts(body), change


def test_the_list_file_is_sorted_and_is_what_the_job_reports(tmp_path: Path) -> None:
    assert SPEC["checks"] == sorted(set(SPEC["checks"])) and len(SPEC["checks"]) == 18
    assert set(selfcheck.INCLUSTER_CHECKS) == set(SPEC["checks"])


def test_no_list_file_stops_rather_than_posting_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(selfcheck, "INCLUSTER_CHECKS", ())
    assert selfcheck.main(["incluster", "--config", str(tmp_path / "x.json")]) == 2
    assert "incluster-checks.json" in capsys.readouterr().err


def test_nothing_from_a_lists_values_reaches_a_posted_reason(
    world: World, tmp_path: Path
) -> None:
    """box-owners maps a namespace to its owner's opaque keyed id; the lists line only counts entries. No value, and
    no namespace from any list, is ever in what's posted."""
    world.spares_waiting = True
    body = json.dumps(
        selfcheck.payload(
            selfcheck.check_incluster(in_cluster(tmp_path), world.run, lambda: NOW), NOW
        )
    )
    assert SECRET_VALUE not in body and "agents-box-" not in body


def test_a_post_that_cant_connect_exits_3_naming_the_error_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: World, capsys
) -> None:  # type: ignore[no-untyped-def]
    token = tmp_path / "token"
    token.write_text("t")
    monkeypatch.setenv("SWITCH_SELFCHECK_TOKEN_FILE", str(token))
    monkeypatch.setenv("SWITCH_SELFCHECK_CORE_CA", str(tmp_path / "absent.crt"))
    code = selfcheck.main(
        [
            "incluster",
            "--config",
            str(tmp_path / "x.json"),
            "--post",
            "https://127.0.0.1:1",
        ],
        run=world.run,
    )
    err = capsys.readouterr().err
    assert (
        code == 3
        and "couldn't post: ConnectionRefusedError" in err
        and "Traceback" not in err
    )


def test_trust_is_the_system_store_plus_cores_ca_when_mounted(tmp_path: Path) -> None:
    absent = selfcheck.trust(tmp_path / "absent.crt")
    assert (
        absent.cert_store_stats()["x509_ca"] >= 0
        and absent.verify_mode.name == "CERT_REQUIRED"
    )
