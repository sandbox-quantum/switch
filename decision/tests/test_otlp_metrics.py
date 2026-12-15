"""The decision service's OTLP metrics: what each decision counts, the wire
shape, and the exporter against a local collector."""

import asyncio
import io
import json
import time
from contextlib import contextmanager

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from switch_decision import app as app_module
from switch_decision import backends, otlp_metrics
from switch_decision.backends import ModelAnswer, ModelServerError
from switch_decision.otlp_logs import OtlpLogSettings, OtlpResource
from switch_decision.otlp_metrics import (
    CATALOGUE,
    METRICS,
    MetricRecorder,
    build_metrics_payload,
)
from tests.helpers import BODY, logprobs, settings_for

QWEN = "qwen.qwen3-235b-a22b-2507-v1:0"
HAIKU_MODEL = "eu.anthropic.claude-haiku-5-5"
DEPLOYMENT_ID = "0e5d1b3a-6c1f-4c22-9a4c-3a9f5a2b7d10"


@pytest.fixture(autouse=True)
def fresh_metrics():
    METRICS.take()
    yield
    METRICS.take()


def _sums() -> dict[tuple[str, tuple], float]:
    return METRICS.take()


def _named(sums, name: str) -> dict[tuple, float]:
    return {attrs: v for (n, attrs), v in sums.items() if n == name}


# ── the recorder ────────────────────────────────────────────────────────────


def test_the_recorder_sums_by_attributes_and_take_resets():
    r = MetricRecorder(CATALOGUE)
    r.add("decision.fallback", 1, outcome="won")
    r.add("decision.fallback", 1, outcome="won")
    r.add("decision.fallback", 1, outcome="lost")
    assert r.take() == {
        ("decision.fallback", (("outcome", "won"),)): 2,
        ("decision.fallback", (("outcome", "lost"),)): 1,
    }
    assert r.take() == {}


def test_an_undeclared_metric_or_attribute_is_refused():
    r = MetricRecorder(CATALOGUE)
    with pytest.raises(ValueError, match="not in the catalogue"):
        r.add("decision.typo", 1)
    with pytest.raises(ValueError, match="takes attributes"):
        r.add("decision.fallback", 1, outcome="won", room="eng")
    with pytest.raises(ValueError, match="takes attributes"):
        r.add("decision.calls", 1, backend="bedrock")


def test_the_catalogue_is_the_agreed_set():
    assert {name: sorted(spec.attributes) for name, spec in CATALOGUE.items()} == {
        "decision.calls": ["backend", "model", "outcome"],
        "decision.fallback": ["outcome"],
        "decision.deadline_exceeded": [],
        "decision.backend_errors": ["backend", "kind", "model"],
        "decision.retries": ["backend", "model"],
        "decision.tokens": ["direction", "model"],
        "decision.keepwarm": ["outcome"],
    }


def test_the_payload_is_delta_sums_in_switch_cores_shape():
    resource = OtlpResource("switch-decision", "1.2.3", "test", DEPLOYMENT_ID, "p-1")
    sums = {
        ("decision.fallback", (("outcome", "won"),)): 2.0,
        ("decision.deadline_exceeded", ()): 1.0,
    }
    payload = build_metrics_payload(sums, CATALOGUE, resource, 10, 20, "pod-a")
    [resource_metrics] = payload["resourceMetrics"]
    resource_attrs = {
        a["key"]: a["value"]["stringValue"]
        for a in resource_metrics["resource"]["attributes"]
    }
    assert resource_attrs["switch_trust.client_id"] == DEPLOYMENT_ID
    assert resource_attrs["service.name"] == "switch-decision"
    [scope] = resource_metrics["scopeMetrics"]
    assert scope["scope"] == {"name": "switch-decision", "version": "1.2.3"}
    metrics = {m["name"]: m for m in scope["metrics"]}
    fallback = metrics["decision.fallback"]
    assert fallback["unit"] == "{decision}"
    assert fallback["sum"]["aggregationTemporality"] == 1
    assert fallback["sum"]["isMonotonic"] is True
    [point] = fallback["sum"]["dataPoints"]
    assert point == {
        "attributes": [
            {"key": "outcome", "value": {"stringValue": "won"}},
            {"key": "pod_name", "value": {"stringValue": "pod-a"}},
        ],
        "startTimeUnixNano": "10",
        "timeUnixNano": "20",
        "asDouble": 2.0,
    }
    [deadline] = metrics["decision.deadline_exceeded"]["sum"]["dataPoints"]
    assert deadline["attributes"] == [
        {"key": "pod_name", "value": {"stringValue": "pod-a"}}
    ]


# ── what a decision counts ──────────────────────────────────────────────────


@pytest.fixture
def plan(monkeypatch):
    answers: dict[str, tuple[float, ModelAnswer | Exception]] = {}

    async def fake_ask(client, settings, req, api_key=None):
        delay, result = answers[settings.backend]
        await asyncio.sleep(delay)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(app_module, "ask", fake_ask)
    return answers


def _qwen(**kw):
    base = dict(
        backend="bedrock_openai",
        model=QWEN,
        bedrock_openai_model=QWEN,
        bedrock_model=HAIKU_MODEL,
        fallbacks={"bedrock_openai": "bedrock"},
        fallback_after_s=0.05,
        deadline_s=0.4,
    )
    base.update(kw)
    return settings_for(**base)


QWEN_LABELS = (("backend", "bedrock_openai"), ("model", QWEN))
HAIKU_LABELS = (("backend", "bedrock"), ("model", HAIKU_MODEL))


def test_an_answer_counts_the_call_its_tokens_and_the_fallback(make_client, plan):
    plan["bedrock_openai"] = (
        0.0,
        ModelAnswer("deploy-bot", 0.95, "", prompt_tokens=900, output_tokens=1),
    )
    make_client(_qwen()).post("/decide", json=BODY)
    sums = _sums()
    assert _named(sums, "decision.calls") == {
        (*QWEN_LABELS, ("outcome", "answered")): 1
    }
    assert _named(sums, "decision.fallback") == {(("outcome", "not_needed"),): 1}
    assert _named(sums, "decision.tokens") == {
        (("direction", "input"), ("model", QWEN)): 900,
        (("direction", "output"), ("model", QWEN)): 1,
    }
    assert "decision.backend_errors" not in {n for n, _ in sums}


def test_a_won_race_counts_the_cancelled_primary(make_client, plan):
    plan["bedrock_openai"] = (1.0, ModelAnswer("deploy-bot", 0.95, ""))
    plan["bedrock"] = (
        0.0,
        ModelAnswer("billing-bot", 0.8, "", prompt_tokens=1300, output_tokens=40),
    )
    make_client(_qwen()).post("/decide", json=BODY)
    time.sleep(0.05)
    sums = _sums()
    assert _named(sums, "decision.calls") == {
        (("backend", "bedrock"), ("model", HAIKU_MODEL), ("outcome", "answered")): 1,
        (("backend", "bedrock_openai"), ("model", QWEN), ("outcome", "cancelled")): 1,
    }
    assert _named(sums, "decision.fallback") == {(("outcome", "won"),): 1}
    assert _named(sums, "decision.tokens") == {
        (("direction", "input"), ("model", HAIKU_MODEL)): 1300,
        (("direction", "output"), ("model", HAIKU_MODEL)): 40,
    }


def test_a_failed_primary_counts_its_error_kind(make_client, plan):
    plan["bedrock_openai"] = (
        0.0,
        ModelServerError("too many agents", kind="model_server_error"),
    )
    plan["bedrock"] = (0.0, ModelAnswer("billing-bot", 0.8, ""))
    make_client(_qwen()).post("/decide", json=BODY)
    sums = _sums()
    assert _named(sums, "decision.backend_errors") == {
        (
            ("backend", "bedrock_openai"),
            ("kind", "model_server_error"),
            ("model", QWEN),
        ): 1
    }
    assert _named(sums, "decision.fallback") == {(("outcome", "primary_failed"),): 1}


def test_both_failing_counts_failed(make_client, plan):
    plan["bedrock_openai"] = (0.0, ModelServerError("x", kind="throttled"))
    plan["bedrock"] = (0.0, ModelServerError("y", kind="credentials_missing"))
    assert make_client(_qwen()).post("/decide", json=BODY).status_code == 502
    sums = _sums()
    assert _named(sums, "decision.fallback") == {(("outcome", "failed"),): 1}
    assert set(_named(sums, "decision.backend_errors")) == {
        (("backend", "bedrock_openai"), ("kind", "throttled"), ("model", QWEN)),
        (
            ("backend", "bedrock"),
            ("kind", "credentials_missing"),
            ("model", HAIKU_MODEL),
        ),
    }


def test_the_deadline_is_counted_with_the_fallback_outcome(make_client, plan):
    plan["bedrock_openai"] = (5.0, ModelAnswer("deploy-bot", 0.95, ""))
    plan["bedrock"] = (5.0, ModelAnswer("billing-bot", 0.8, ""))
    assert make_client(_qwen()).post("/decide", json=BODY).status_code == 502
    time.sleep(0.05)
    sums = _sums()
    assert _named(sums, "decision.deadline_exceeded") == {(): 1}
    assert _named(sums, "decision.fallback") == {(("outcome", "deadline"),): 1}
    assert {attrs[-1] for attrs in _named(sums, "decision.calls")} == {
        ("outcome", "cancelled")
    }


def test_no_fallback_counts_no_fallback_outcome(make_client, plan):
    plan["bedrock_openai"] = (0.0, ModelAnswer("deploy-bot", 0.95, ""))
    make_client(_qwen(fallbacks={})).post("/decide", json=BODY)
    assert _named(_sums(), "decision.fallback") == {}


def test_bedrock_throttling_is_its_own_kind_and_its_retries_count(
    make_client, monkeypatch
):
    error = ClientError(
        {
            "Error": {"Code": "ThrottlingException", "Message": "slow down"},
            "ResponseMetadata": {"RetryAttempts": 1},
        },
        "InvokeModel",
    )

    class Throttled:
        def invoke_model(self, **kw):
            raise error

    monkeypatch.setattr(backends, "bedrock_openai_client", lambda s: Throttled())
    r = make_client(_qwen(fallbacks={})).post("/decide", json=BODY)
    assert r.status_code == 502 and r.json()["error_kind"] == "throttled"
    sums = _sums()
    assert _named(sums, "decision.backend_errors") == {
        (("backend", "bedrock_openai"), ("kind", "throttled"), ("model", QWEN)): 1
    }
    assert _named(sums, "decision.retries") == {QWEN_LABELS: 1}
    assert _named(sums, "decision.calls") == {
        (*QWEN_LABELS, ("outcome", "throttled")): 1
    }


def test_bedrock_answers_report_their_tokens_and_retries(make_client, monkeypatch):
    top = [{"token": "A", "logprob": -0.01}]
    answer = {
        "choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}],
        "usage": {"prompt_tokens": 812, "completion_tokens": 1},
    }

    class Qwen:
        def invoke_model(self, **kw):
            return {
                "body": io.BytesIO(json.dumps(answer).encode()),
                "ResponseMetadata": {"RetryAttempts": 2},
            }

    monkeypatch.setattr(backends, "bedrock_openai_client", lambda s: Qwen())
    body = make_client(_qwen(fallbacks={})).post("/decide", json=BODY).json()
    assert (body["prompt_tokens"], body["output_tokens"]) == (812, 1)
    sums = _sums()
    assert _named(sums, "decision.retries") == {QWEN_LABELS: 2}
    assert _named(sums, "decision.tokens")[
        (("direction", "input"), ("model", QWEN))
    ] == (812)


def test_keepwarm_calls_are_not_decisions(make_client, monkeypatch):
    async def fake_ask(client, settings, req, api_key=None):
        return ModelAnswer("keep-warm", 1.0, "", prompt_tokens=50, output_tokens=1)

    monkeypatch.setattr(app_module, "ask", fake_ask)
    tc = make_client(settings_for(keepwarm_s=0.03))
    time.sleep(0.12)
    tc.__exit__(None, None, None)
    sums = _sums()
    assert {name for name, _ in sums} == {"decision.keepwarm"}
    assert _named(sums, "decision.keepwarm")[(("outcome", "ok"),)] >= 2


# ── shipping ────────────────────────────────────────────────────────────────


def _otlp(url: str | None, metrics: bool) -> OtlpLogSettings:
    return OtlpLogSettings(
        endpoint=url,
        logs_enabled=False,
        headers={"dd-api-key": "placeholder"},
        timeout_seconds=5.0,
        deployment_id=DEPLOYMENT_ID,
        metrics_enabled=metrics,
    )


@contextmanager
def _service(monkeypatch, otlp: OtlpLogSettings):
    monkeypatch.setattr(app_module, "settings", settings_for())
    monkeypatch.setattr(app_module, "otlp_settings", otlp)
    with TestClient(app_module.app) as tc:
        monkeypatch.setattr(
            app_module,
            "client",
            httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(
                        200,
                        json={
                            **logprobs("A"),
                            "usage": {"prompt_tokens": 70, "completion_tokens": 1},
                        },
                    )
                )
            ),
        )
        yield tc


def _metric_names(posts: list[dict]) -> set[str]:
    return {
        m["name"]
        for post in posts
        for rm in post["resourceMetrics"]
        for sm in rm["scopeMetrics"]
        for m in sm["metrics"]
    }


def test_metrics_reach_the_collector_on_an_interval_and_at_shutdown(
    monkeypatch, collector
):
    monkeypatch.setattr(app_module, "EXPORT_INTERVAL_SECONDS", 0.05)
    with _service(monkeypatch, _otlp(collector.url, True)) as tc:
        assert tc.post("/decide", json=BODY).status_code == 200
        deadline = time.monotonic() + 2
        while not collector.metric_posts and time.monotonic() < deadline:
            time.sleep(0.02)
        assert collector.metric_posts, "nothing exported on the interval"
        assert tc.post("/decide", json=BODY).status_code == 200
    names = _metric_names(collector.metric_posts)
    assert {"decision.calls", "decision.tokens"} <= names
    calls = sum(
        point["asDouble"]
        for post in collector.metric_posts
        for rm in post["resourceMetrics"]
        for sm in rm["scopeMetrics"]
        for m in sm["metrics"]
        if m["name"] == "decision.calls"
        for point in m["sum"]["dataPoints"]
    )
    # Both decisions, each once: the second went out with the shutdown flush.
    assert calls == 2
    assert collector.posts == []


def test_metrics_off_or_no_endpoint_sends_nothing(monkeypatch, collector):
    monkeypatch.setattr(app_module, "EXPORT_INTERVAL_SECONDS", 0.02)
    with _service(monkeypatch, _otlp(collector.url, False)) as tc:
        tc.post("/decide", json=BODY)
        time.sleep(0.1)
    with _service(monkeypatch, _otlp(None, True)) as tc:
        tc.post("/decide", json=BODY)
        time.sleep(0.1)
    assert collector.metric_posts == []


def test_a_failing_collector_loses_the_interval_with_a_warning(
    monkeypatch, collector, caplog
):
    collector.mode = "fail"
    monkeypatch.setattr(app_module, "EXPORT_INTERVAL_SECONDS", 0.03)
    with caplog.at_level("WARNING", logger="switch_decision.otlp_metrics"):
        with _service(monkeypatch, _otlp(collector.url, True)) as tc:
            started = time.monotonic()
            assert tc.post("/decide", json=BODY).status_code == 200
            time.sleep(0.15)
            assert time.monotonic() - started < 2
    assert "Metric export failed, dropping" in caplog.text


def test_shutdown_flush_is_bounded(monkeypatch, collector):
    collector.mode = "hang"
    monkeypatch.setattr(app_module, "EXPORT_INTERVAL_SECONDS", 60.0)
    monkeypatch.setattr(otlp_metrics, "SHUTDOWN_FLUSH_SECONDS", 0.2)
    started = time.monotonic()
    with _service(monkeypatch, _otlp(collector.url, True)) as tc:
        tc.post("/decide", json=BODY)
    assert time.monotonic() - started < 3
