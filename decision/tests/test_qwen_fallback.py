"""Haiku on Bedrock as Qwen's fallback, configured the way the deployment is:
DECISION_BACKEND=bedrock_openai with
DECISION_FALLBACKS=gemini_decision:bedrock,bedrock_openai:bedrock."""

import io
import json
import logging
import os
import threading

import pytest

from switch_decision import app as app_module
from switch_decision import backends
from switch_decision.config import default_settings, fallback_settings, load_settings
from tests.helpers import BODY

QWEN = "qwen.qwen3-235b-a22b-2507-v1:0"
HAIKU_MODEL = "eu.anthropic.claude-haiku-5-5"

DEPLOYED_ENV = {
    "DECISION_BACKEND": "bedrock_openai",
    "DECISION_BEDROCK_OPENAI_REGION": "eu-central-1",
    "DECISION_BEDROCK_MODEL": HAIKU_MODEL,
    "AWS_REGION": "eu-west-3",
    "DECISION_FALLBACKS": "gemini_decision:bedrock,bedrock_openai:bedrock",
    "DECISION_FALLBACK_AFTER_S": "2",
    "DECISION_THRESHOLD_BEDROCK_OPENAI": "0.89",
    "DECISION_THRESHOLD_BEDROCK": "0.65",
}


@pytest.fixture
def deployed(monkeypatch):
    for k in list(os.environ):
        if k.startswith("DECISION_") or k in ("GEMINI_DECISION_API_KEY", "AWS_REGION"):
            monkeypatch.delenv(k)
    for k, v in DEPLOYED_ENV.items():
        monkeypatch.setenv(k, v)
    return monkeypatch


def test_the_default_backends_fallback_is_haiku_at_its_own_threshold(deployed):
    s = load_settings()
    assert s.fallbacks == {"gemini_decision": "bedrock", "bedrock_openai": "bedrock"}
    used = default_settings(s)
    assert (used.backend, used.model, used.confidence_threshold) == (
        "bedrock_openai",
        QWEN,
        0.89,
    )
    fb = fallback_settings(s, used)
    assert fb is not None
    assert (fb.backend, fb.model, fb.aws_region, fb.confidence_threshold) == (
        "bedrock",
        HAIKU_MODEL,
        "eu-west-3",
        0.65,
    )
    assert (s.fallback_after_s, s.deadline_s, s.keepwarm_s) == (2.0, 6.0, 90.0)


def test_health_names_haiku_as_the_defaults_fallback(deployed, make_client):
    async def ok(client, settings):
        return {"status": "credentials found", "region": "eu-central-1"}

    deployed.setattr(app_module, "check", ok)
    body = make_client(load_settings()).get("/health").json()
    assert body["backends"]["default"]["fallback"] == {
        "backend": "bedrock",
        "model": HAIKU_MODEL,
        "after_s": 2.0,
    }
    assert (body["deadline_s"], body["keepwarm_s"]) == (6.0, 90.0)


class Qwen:
    """InvokeModel for Qwen: letter logprobs after `delay` seconds."""

    def __init__(self, delay: float, letter: str = "A"):
        self.delay, self.letter = delay, letter
        self.calls = 0

    def invoke_model(self, **kw):
        self.calls += 1
        threading.Event().wait(self.delay)
        top = [{"token": self.letter, "logprob": -0.01}, {"token": "N", "logprob": -5}]
        body = {
            "choices": [
                {
                    "finish_reason": "length",
                    "logprobs": {"content": [{"top_logprobs": top}]},
                }
            ],
            "usage": {"prompt_tokens": 950, "completion_tokens": 1},
        }
        return {
            "body": io.BytesIO(json.dumps(body).encode()),
            "ResponseMetadata": {"RetryAttempts": 0},
        }


class Haiku:
    """Converse for Haiku: a forced pick of `agent` at `confidence`."""

    def __init__(self, agent: str, confidence: float):
        self.agent, self.confidence = agent, confidence
        self.models: list[str] = []

    def converse(self, **kw):
        self.models.append(kw["modelId"])
        pick = {"reason": "r", "agent": self.agent, "confidence": self.confidence}
        return {
            "output": {
                "message": {
                    "content": [{"toolUse": {"name": "pick_speaker", "input": pick}}]
                }
            },
            "usage": {"inputTokens": 1300, "outputTokens": 45},
            "ResponseMetadata": {"RetryAttempts": 1},
        }


def _install(monkeypatch, qwen: Qwen, haiku: Haiku) -> None:
    monkeypatch.setattr(backends, "bedrock_openai_client", lambda s: qwen)
    monkeypatch.setattr(backends, "bedrock_client", lambda s: haiku)


def _decide_line(caplog) -> str:
    [line] = [
        r.getMessage()
        for r in caplog.records
        if r.name == "switch_decision" and r.getMessage().startswith("decide ")
    ]
    return line


def test_haiku_races_a_slow_qwen_for_a_default_request(deployed, make_client, caplog):
    deployed.setenv("DECISION_FALLBACK_AFTER_S", "0.05")
    qwen, haiku = Qwen(delay=1.0), Haiku("billing-bot", 0.7)
    _install(deployed, qwen, haiku)
    with caplog.at_level(logging.INFO, logger="switch_decision"):
        body = make_client(load_settings()).post("/decide", json=BODY).json()
    assert (body["agent"], body["backend"], body["model"], body["threshold"]) == (
        "billing-bot",
        "bedrock",
        HAIKU_MODEL,
        0.65,
    )
    assert (body["fallback"], body["answered_by"]) == ("won", "bedrock")
    assert (body["prompt_tokens"], body["output_tokens"]) == (1300, 45)
    assert qwen.calls == 1 and haiku.models == [HAIKU_MODEL]
    assert "fallback=won fallback_reason=slow" in _decide_line(caplog)


def test_a_room_qwen_cannot_score_goes_to_haiku_at_once(deployed, make_client, caplog):
    qwen, haiku = Qwen(delay=0.0), Haiku("bot-25", 0.66)
    _install(deployed, qwen, haiku)
    agents = [{"name": f"bot-{i}", "description": "d"} for i in range(26)]
    with caplog.at_level(logging.INFO, logger="switch_decision"):
        # The configured delay is 2 s: Haiku must not wait for it.
        r = make_client(load_settings()).post(
            "/decide", json={**BODY, "agents": agents}
        )
    body = r.json()
    assert r.status_code == 200
    assert (body["agent"], body["backend"], body["fallback"]) == (
        "bot-25",
        "bedrock",
        "primary_failed",
    )
    assert body["latency_ms"] < 1000
    assert qwen.calls == 0
    line = _decide_line(caplog)
    assert "fallback=primary_failed fallback_reason=model_server_error" in line
    assert "at most 25 agents can be lettered, got 26" in line
    total = int(line.split("total_ms=")[1].split()[0])
    assert total < 1000


def test_a_qwen_answer_in_time_is_held_to_qwens_threshold(deployed, make_client):
    qwen, haiku = Qwen(delay=0.0), Haiku("billing-bot", 0.9)
    _install(deployed, qwen, haiku)
    body = make_client(load_settings()).post("/decide", json=BODY).json()
    assert (body["agent"], body["backend"], body["threshold"], body["fallback"]) == (
        "deploy-bot",
        "bedrock_openai",
        0.89,
        "not_needed",
    )
    assert (body["prompt_tokens"], body["output_tokens"]) == (950, 1)
    assert haiku.models == []
