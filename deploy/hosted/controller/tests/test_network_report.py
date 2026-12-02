"""The network reporter: squid's lines summed per box and host, one report a minute, and what happens when Core is
away."""

from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from email.message import Message
from urllib.error import HTTPError, URLError

import pytest

from switch_hosted_controller import network_report
from switch_hosted_controller.network_report import (
    HALT_QUIET_S,
    HALT_RETRY_S,
    MAX_HOSTS,
    MAX_PENDING_HALTS,
    Aggregator,
    Both,
    Halter,
    HostIds,
    Reporter,
    ThreatHit,
    follow,
    parse,
    report_body,
    threat_hit,
)

BOX = "box-k1-0123456789abcdef"
OLD = "k1-fedcba9876543210"


def line(
    login: str,
    host: str,
    status: str = "TCP_TUNNEL/200",
    up: int = 100,
    down: int = 1000,
    tag: str = "-",
) -> str:
    return f"1795680000.123 {login} {status} {host} 443 {up} {down} {tag}"


def test_a_line_names_its_box_by_either_login_and_counts_a_refusal() -> None:
    assert parse(line(f"box-{BOX}", "github.com"))[:2] == (BOX, "github.com:443")
    assert parse(line(f"box-{BOX}-ctl", "aiplatform.googleapis.com"))[0] == BOX
    assert parse(line(f"box-{OLD}", "registry.npmjs.org"))[0] == OLD
    box, _, one = parse(line("-", "example.com", status="TCP_DENIED/403"))
    assert box is None and one.denied == 1
    assert parse("not a squid line") is None
    assert parse(line(f"box-{BOX}", "bad host!")) is None


def test_a_window_sums_per_box_and_names_only_the_busiest_hosts() -> None:
    agg = Aggregator()
    ids = HostIds()
    for i in range(MAX_HOSTS + 5):
        agg.add_line(line(f"box-{BOX}", f"h{i:02d}.example", down=i))
    agg.add_line(line(f"box-{BOX}", "h00.example", up=0, down=0))
    agg.add_line(line(f"box-{BOX}-ctl", "big.example", down=10_000_000))
    agg.add_line(line("-", "example.com", status="TCP_DENIED/403"))
    body = report_body(agg.take(), 60, 0, ids)
    [box] = body["boxes"]
    assert box["box"] == BOX
    assert box["requests"] == MAX_HOSTS + 7
    assert box["distinct_hosts"] == MAX_HOSTS + 6
    assert len(box["hosts"]) == MAX_HOSTS
    assert box["hosts"][0]["host"] == ids.of("big.example:443")
    assert all(re.fullmatch(r"h-[0-9a-f]{8}", h["host"]) for h in box["hosts"])
    assert "example" not in json.dumps(body)  # no hostname, in any form
    assert body["unattributed_requests"] == 1
    assert report_body(agg.take(), 60, 0, ids)["boxes"] == []  # taken windows start empty


def test_one_report_per_window_and_nothing_sent_for_an_empty_one() -> None:
    sent: list[dict] = []
    agg = Aggregator()
    reporter = Reporter(agg, sent.append, clock=iter([0.0, 60.0, 120.0]).__next__)
    agg.add_line(line(f"box-{BOX}", "github.com"))
    assert reporter.tick() and len(sent) == 1
    assert reporter.tick() and len(sent) == 1  # nothing new: no request to Core


def test_a_window_core_missed_is_carried_once_then_dropped_and_counted() -> None:
    calls: list[dict] = []
    up = {"value": False}

    def send(body: dict) -> None:
        calls.append(body)
        if not up["value"]:
            raise OSError("down")

    agg = Aggregator()
    clock = iter([0.0, 60.0, 120.0, 180.0, 240.0]).__next__
    reporter = Reporter(agg, send, clock=clock)
    agg.add_line(line(f"box-{BOX}", "github.com"))
    assert not reporter.tick()  # carried
    agg.add_line(line(f"box-{BOX}", "github.com"))
    assert not reporter.tick()  # carried window dropped, this one too
    assert calls[1]["boxes"][0]["requests"] == 2  # the carried window was merged in
    up["value"] = True
    agg.add_line(line(f"box-{BOX}", "example.com"))
    assert reporter.tick()
    assert calls[-1]["dropped_windows"] == 1
    assert calls[-1]["boxes"][0]["requests"] == 1


def test_squids_lines_are_followed_from_the_file_which_is_kept_short(tmp_path) -> None:
    ids = HostIds()
    log = tmp_path / "box.log"
    log.write_text(
        line(f"box-{BOX}", "old.example") + "\n"
    )  # before the reporter started: not counted
    agg = Aggregator()
    stop = threading.Event()
    thread = threading.Thread(
        target=follow,
        args=(agg, log, stop),
        kwargs={"poll_s": 0.02, "truncate_at": 200},
        daemon=True,
    )
    thread.start()
    time.sleep(0.1)
    with log.open("a") as squid:
        for host in ("github.com", "example.com", "example.org"):
            squid.write(line(f"box-{BOX}", host) + "\n")
            squid.flush()
        half = line(f"box-{BOX}", "half.example")
        squid.write(half[:20])  # a line squid hasn't finished
        squid.flush()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and log.stat().st_size > 0:
        time.sleep(0.02)
    with log.open("a") as squid:
        squid.write(half[20:] + "\n")
    time.sleep(0.2)
    stop.set()
    thread.join(timeout=3)
    [box] = report_body(agg.take(), 60, 0, ids)["boxes"]
    hosts = {h["host"] for h in box["hosts"]}
    assert ids.of("old.example:443") not in hosts
    assert {
        ids.of(h)
        for h in ("github.com:443", "example.com:443", "example.org:443", "half.example:443")
    } <= hosts
    assert log.stat().st_size == 0  # read to its end past the limit, so emptied


def test_a_host_keeps_its_random_id_and_ids_never_repeat() -> None:
    tokens = iter(["0000aaaa", "0000aaaa", "0000bbbb"])
    ids = HostIds(token=lambda: next(tokens))
    first = ids.of("github.com:443")
    assert first == "h-0000aaaa" and ids.of("github.com:443") == first
    assert ids.of("example.com:443") == "h-0000bbbb"  # the colliding draw was redrawn


def test_a_proxy_login_challenge_is_not_a_refusal() -> None:
    _, _, challenge = parse(line(f"box-{BOX}", "github.com", status="TCP_DENIED/407"))
    _, _, refused = parse(line(f"box-{BOX}", "github.com", status="TCP_DENIED/403"))
    _, _, older = parse(line(f"box-{BOX}", "github.com", status="TCP_DENIED"))
    assert (challenge.denied, refused.denied, older.denied) == (0, 1, 1)


def test_requests_are_counted_by_category_with_its_policy() -> None:
    agg = Aggregator()
    ids = HostIds()
    refused = {"status": "TCP_DENIED/403", "up": 0, "down": 0}
    agg.add_line(line(f"box-{BOX}", "blocked.example", tag="block:ours", **refused))  # type: ignore[arg-type]
    agg.add_line(line(f"box-{BOX}", "bad.example", tag="block:malware", **refused))  # type: ignore[arg-type]
    agg.add_line(line(f"box-{BOX}", "bad.example", tag="block:malware", **refused))  # type: ignore[arg-type]
    agg.add_line(line(f"box-{BOX}", "x.pool.example", tag="watch:miners"))
    agg.add_line(line(f"box-{BOX}", "a.cdn.example", tag="allow:cdn"))
    agg.add_line(line(f"box-{BOX}", "github.com"))
    agg.add_line(line(f"box-{BOX}", "odd.example", tag="block:Not_A_Category"))
    agg.add_line(line(f"box-{BOX}", "odd.example", tag="drop:ours"))
    [box] = report_body(agg.take(), 60, 0, ids)["boxes"]
    assert (box["requests"], box["denied"]) == (8, 3)
    assert box["categories"] == {
        "ours": {"requests": 1, "policy": "block"},
        "malware": {"requests": 2, "policy": "block"},
        "miners": {"requests": 1, "policy": "watch"},
        "cdn": {"requests": 1, "policy": "allow"},
    }
    by_host = {h["host"]: h for h in box["hosts"]}
    assert by_host[ids.of("bad.example:443")]["categories"] == {
        "malware": {"requests": 2, "policy": "block"}
    }
    assert by_host[ids.of("github.com:443")]["categories"] == {}


def test_a_line_with_another_field_count_is_unreadable() -> None:
    assert parse("1795680000.123 box-x TCP_TUNNEL/200 github.com 443 1 2 - -") is None
    assert parse("1795680000.123 box-x TCP_TUNNEL/200 github.com 443 1 2") is None


# ---- threat-list hits ----

REFUSED = {"status": "TCP_DENIED/403", "up": 0, "down": 0}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Core:
    """Core's threat route: records each post and answers with the next scripted outcome (None: accepted)."""

    def __init__(self, *answers: Exception | None) -> None:
        self.posts: list[dict] = []
        self._answers = list(answers)

    def __call__(self, body) -> None:
        self.posts.append(dict(body))
        answer = self._answers.pop(0) if self._answers else None
        if answer is not None:
            raise answer


def http(code: int) -> HTTPError:
    return HTTPError("https://core.example.invalid", code, "x", Message(), io.BytesIO(b""))


def test_a_halt_tagged_refusal_is_a_threat_hit_and_nothing_else_is() -> None:
    assert threat_hit(
        line(f"box-{BOX}", "Bad.Example", tag="halt:urlhaus", **REFUSED)
    ) == ThreatHit(  # type: ignore[arg-type]
        BOX, "bad.example", "urlhaus"
    )
    assert (
        threat_hit(line(f"box-{BOX}-ctl", "c2.example", tag="halt:malware", **REFUSED)).box == BOX
    )  # type: ignore[arg-type,union-attr]
    assert threat_hit(line("-", "c2.example", tag="halt:malware", **REFUSED)).box is None  # type: ignore[arg-type,union-attr]
    # The login challenge before the real request, other policies, and untagged lines are not hits.
    assert (
        threat_hit(line(f"box-{BOX}", "c2.example", status="TCP_DENIED/407", tag="halt:malware"))
        is None
    )
    assert threat_hit(line(f"box-{BOX}", "x.example", tag="block:ours", **REFUSED)) is None  # type: ignore[arg-type]
    assert threat_hit(line(f"box-{BOX}", "x.example", tag="watch:miners")) is None
    assert threat_hit(line(f"box-{BOX}", "github.com")) is None
    assert threat_hit("not a squid line") is None


def test_a_halt_category_is_counted_like_any_other() -> None:
    agg = Aggregator()
    agg.add_line(line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    [box] = report_body(agg.take(), 60, 0, HostIds())["boxes"]
    assert box["denied"] == 1
    assert box["categories"] == {"malware": {"requests": 1, "policy": "halt"}}


def test_a_hit_is_posted_once_and_not_again_while_quiet(caplog) -> None:
    clock, core = Clock(), Core()
    halter = Halter(core, clock)
    caplog.set_level(logging.INFO)
    hit = line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED)  # type: ignore[arg-type]
    halter.add_line(hit)
    halter.add_line(hit)  # waiting already: not queued twice
    assert halter.pump() is True and halter.pump() is False
    assert core.posts == [{"box": BOX, "host": "c2.example", "list": "malware"}]
    halter.add_line(hit)  # taken a moment ago: quiet
    assert halter.pending() == 0
    clock.now += HALT_QUIET_S + 1
    halter.add_line(hit)
    assert halter.pump() is True and len(core.posts) == 2
    # Only a hit names a host in this process's log, and no alert while Core takes them.
    assert "c2.example" in caplog.text and "ALERT" not in caplog.text


def test_core_unreachable_is_retried_with_an_alert_each_time(caplog) -> None:
    clock = Clock()
    core = Core(URLError("down"), http(503), None)
    halter = Halter(core, clock)
    halter.add_line(line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pump() is True
    assert halter.pump() is False  # not due yet
    clock.now += HALT_RETRY_S[0]
    assert halter.pump() is True
    clock.now += HALT_RETRY_S[1]
    assert halter.pump() is True
    assert len(core.posts) == 3 and halter.pending() == 0
    alerts = [r.getMessage() for r in caplog.records if "Egress threat ALERT" in r.getMessage()]
    assert len(alerts) == 2
    assert "URLError" in alerts[0] and "HTTP 503" in alerts[1]


@pytest.mark.parametrize("code", [401, 404, 422, 429])
def test_a_refusal_core_will_repeat_is_not_retried_and_alerts(caplog, code: int) -> None:
    core = Core(http(code))
    halter = Halter(core, Clock())
    halter.add_line(line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pump() is True
    assert halter.pending() == 0 and len(core.posts) == 1
    assert f"Egress threat ALERT: Core refused to halt box {BOX}" in caplog.text
    assert f"HTTP {code}" in caplog.text


def test_a_missing_credential_is_an_alert_and_retried(tmp_path, caplog) -> None:
    api = network_report.CoreApi(
        "https://core.example.invalid", tmp_path / "missing", None, network_report.THREAT_PATH
    )
    halter = Halter(api.send, Clock())
    halter.add_line(line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pump() is True
    assert halter.pending() == 1
    assert "Egress threat ALERT: couldn't reach Core" in caplog.text
    assert "FileNotFoundError" in caplog.text


def test_a_hit_with_no_box_login_alerts_and_isnt_posted(caplog) -> None:
    core = Core()
    halter = Halter(core, Clock())
    halter.add_line(line("-", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pending() == 0 and core.posts == []
    assert "Egress threat ALERT: a request with no box login asked for c2.example" in caplog.text


def test_past_the_queue_a_hit_is_dropped_loudly(caplog) -> None:
    halter = Halter(Core(), Clock())
    for i in range(MAX_PENDING_HALTS + 1):
        halter.add_line(line(f"box-{BOX}", f"c{i}.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pending() == MAX_PENDING_HALTS
    assert "this one is dropped" in caplog.text


def test_both_sums_every_line_and_halts_on_hits() -> None:
    agg, core = Aggregator(), Core()
    halter = Halter(core, Clock())
    both = Both(agg, halter)
    both.add_line(line(f"box-{BOX}", "github.com"))
    both.add_line(line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    halter.pump()
    assert agg.take().lines == 2
    assert [p["host"] for p in core.posts] == ["c2.example"]


def test_a_final_refusal_is_alerted_once_per_quiet_period(caplog) -> None:
    clock, core = Clock(), Core(http(429), http(429))
    halter = Halter(core, clock)
    hit = line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED)  # type: ignore[arg-type]
    halter.add_line(hit)
    assert halter.pump() is True
    # Every later squid line for the same box, host and list is quiet: not posted, not alerted on.
    for _ in range(50):
        halter.add_line(hit)
    assert halter.pending() == 0 and len(core.posts) == 1
    assert caplog.text.count("Egress threat ALERT") == 1
    # Another host is its own hit.
    halter.add_line(line(f"box-{BOX}", "other.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pending() == 1
    halter.pump()
    clock.now += HALT_QUIET_S + 1
    halter.add_line(hit)
    assert halter.pump() is True
    assert [p["host"] for p in core.posts] == ["c2.example", "other.example", "c2.example"]


def test_ip_literal_hosts_are_sent_as_core_takes_them() -> None:
    for host in ("192.0.2.7", "2001:db8::1", "[2001:db8::1]", "bad.example.", "c2.example"):
        assert network_report.threat_host(host), host
    for host in ("[192.0.2.7]", "fe80::1%eth0", "a..b", "-", "x" * 254, "2001:db8::zz"):
        assert not network_report.threat_host(host), host
    core = Core()
    halter = Halter(core, Clock())
    halter.add_line(line(f"box-{BOX}", "[2001:DB8::1]", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    halter.pump()
    assert core.posts == [{"box": BOX, "host": "[2001:db8::1]", "list": "malware"}]


def test_a_host_core_cant_read_alerts_once_and_isnt_posted(caplog) -> None:
    core = Core()
    halter = Halter(core, Clock())
    hit = line(f"box-{BOX}", "a..b", tag="halt:malware", **REFUSED)  # type: ignore[arg-type]
    halter.add_line(hit)
    halter.add_line(hit)
    assert halter.pending() == 0 and core.posts == []
    assert caplog.text.count("a host Core can't read, not halted") == 1


def test_without_its_threat_credential_each_hit_is_an_alert(caplog) -> None:
    caplog.set_level(logging.INFO)
    halter = network_report.threat_halter(None, "https://core.example.invalid", None)
    assert "no threat credential" in caplog.text
    hit = line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED)  # type: ignore[arg-type]
    halter.add_line(hit)
    halter.add_line(hit)
    assert halter.pending() == 0 and halter.pump() is False
    assert (
        caplog.text.count(
            f"Egress threat ALERT: box {BOX} asked for c2.example, on threat list malware (no credential, not halted)"
        )
        == 1
    )


def test_with_its_threat_credential_a_hit_is_queued_for_core(tmp_path, caplog) -> None:
    halter = network_report.threat_halter(
        str(tmp_path / "threat"), "https://core.example.invalid", None
    )
    halter.add_line(line(f"box-{BOX}", "c2.example", tag="halt:malware", **REFUSED))  # type: ignore[arg-type]
    assert halter.pending() == 1
    assert "ALERT" not in caplog.text and "no threat credential" not in caplog.text


def test_the_reporter_starts_without_its_threat_credential(tmp_path, monkeypatch) -> None:
    """Missing, it isn't a bad setting: the reporter runs, its reports go on."""
    started: list[network_report.Halter] = []
    real = network_report.threat_halter

    def halter(*args):
        started.append(real(*args))
        raise SystemExit(0)

    monkeypatch.setattr(network_report, "threat_halter", halter)
    env = {
        "SWITCH_NETWORK_REPORT_CORE_URL": "https://core.example.invalid",
        "SWITCH_NETWORK_REPORT_TOKEN_FILE": str(tmp_path / "token"),
    }
    with pytest.raises(SystemExit):
        network_report.main(env)
    assert len(started) == 1
    assert (
        network_report.main({"SWITCH_NETWORK_REPORT_CORE_URL": "https://core.example.invalid"}) == 2
    )
