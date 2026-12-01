"""The deadline over a whole decision (DECISION_DEADLINE_S), the response's
new fields, and /health's deadline and keep-warm."""

import asyncio
import logging
import time

import pytest

from switch_decision import app as app_module
from switch_decision.backends import ModelAnswer, ModelServerError
from switch_decision.config import load_settings
from tests.helpers import BODY, settings_for

QWEN = "qwen.qwen3-235b-a22b-2507-v1:0"
HAIKU_MODEL = "eu.anthropic.claude-haiku-5-5"
QWEN_ANSWER = ModelAnswer(
    "deploy-bot", 0.95, "", runner_up=0.02, prompt_tokens=900, output_tokens=1
)
HAIKU_ANSWER = ModelAnswer(
    "billing-bot", 0.8, "invoices", prompt_tokens=1200, output_tokens=40
)

ENV = (
    "DECISION_BACKEND",
    "DECISION_DEADLINE_S",
    "DECISION_KEEPWARM_S",
    "DECISION_FALLBACKS",
    "DECISION_FALLBACK_BACKEND",
    "DECISION_FALLBACK_AFTER_S",
    "DECISION_TIMEOUT_S",
    "GEMINI_DECISION_API_KEY",
)


@pytest.fixture
def env(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


# ── settings ────────────────────────────────────────────────────────────────


def test_the_deadline_defaults_to_six_seconds(env):
    assert load_settings().deadline_s == 6.0


def test_a_deadline_can_be_set(env):
    env.setenv("DECISION_DEADLINE_S", "4.5")
    assert load_settings().deadline_s == 4.5


@pytest.mark.parametrize("value", ["0", "-1", "soon"])
def test_a_deadline_not_above_zero_is_refused(env, value):
    env.setenv("DECISION_DEADLINE_S", value)
    with pytest.raises(ValueError, match="DECISION_DEADLINE_S"):
        load_settings()


@pytest.mark.parametrize("after", ["6", "7"])
def test_a_fallback_delay_not_below_the_deadline_is_refused(env, after):
    env.setenv("DECISION_BACKEND", "bedrock_openai")
    env.setenv("DECISION_FALLBACKS", "bedrock_openai:bedrock")
    env.setenv("DECISION_FALLBACK_AFTER_S", after)
    with pytest.raises(ValueError) as caught:
        load_settings()
    message = str(caught.value)
    assert f"DECISION_FALLBACK_AFTER_S ({after})" in message
    assert "DECISION_DEADLINE_S (6)" in message


def test_a_fallback_delay_below_the_deadline_is_accepted(env):
    env.setenv("DECISION_BACKEND", "bedrock_openai")
    env.setenv("DECISION_FALLBACKS", "bedrock_openai:bedrock")
    env.setenv("DECISION_FALLBACK_AFTER_S", "2")
    s = load_settings()
    assert (s.fallback_after_s, s.deadline_s) == (2.0, 6.0)


def test_the_fallback_delay_is_not_checked_against_the_deadline_without_a_fallback(
    env,
):
    env.setenv("DECISION_DEADLINE_S", "1")
    env.setenv("DECISION_FALLBACK_AFTER_S", "2")
    assert load_settings().deadline_s == 1.0


# ── through /decide ─────────────────────────────────────────────────────────


@pytest.fixture
def plan(monkeypatch):
    """Stands in for `ask`: each backend answers (or fails) after its delay."""
    calls: list[str] = []
    answers: dict[str, tuple[float, ModelAnswer | Exception]] = {}

    async def fake_ask(client, settings, req, api_key=None):
        calls.append(settings.backend)
        delay, result = answers[settings.backend]
        await asyncio.sleep(delay)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(app_module, "ask", fake_ask)
    return answers, calls


def _qwen(**kw):
    base = dict(
        backend="bedrock_openai",
        model=QWEN,
        bedrock_openai_model=QWEN,
        bedrock_model=HAIKU_MODEL,
        thresholds={"bedrock_openai": 0.89, "bedrock": 0.65},
        fallbacks={"bedrock_openai": "bedrock"},
        fallback_after_s=0.05,
        deadline_s=0.3,
    )
    base.update(kw)
    return settings_for(**base)


def _failed_lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "switch_decision" and r.getMessage().startswith("decide failed")
    ]


def test_a_single_backend_over_the_deadline_fails_as_a_timeout(
    make_client, plan, caplog
):
    answers, _ = plan
    answers["bedrock_openai"] = (5.0, QWEN_ANSWER)
    tc = make_client(_qwen(fallbacks={}))
    started = time.monotonic()
    with caplog.at_level(logging.INFO, logger="switch_decision"):
        r = tc.post("/decide", json=BODY)
    assert time.monotonic() - started < 1.5
    assert r.status_code == 502
    assert r.json() == {
        "detail": f"no answer from bedrock_openai ({QWEN}) within the 0.3s deadline",
        "error_kind": "model_server_timeout",
        "deadline_exceeded": True,
    }
    [line] = _failed_lines(caplog)
    assert "error_kind=model_server_timeout error=deadline deadline_exceeded=true" in (
        line
    )
    assert "deadline_s=0.3 elapsed_ms=" in line
    elapsed = int(line.split("elapsed_ms=")[1].split()[0])
    assert 300 <= elapsed < 1500
    assert "fallback" not in line


def test_both_over_the_deadline_fails_as_a_timeout(make_client, plan, caplog):
    answers, calls = plan
    answers["bedrock_openai"] = (5.0, QWEN_ANSWER)
    answers["bedrock"] = (5.0, HAIKU_ANSWER)
    started = time.monotonic()
    with caplog.at_level(logging.INFO, logger="switch_decision"):
        r = make_client(_qwen()).post("/decide", json=BODY)
    assert time.monotonic() - started < 1.5
    assert r.status_code == 502
    body = r.json()
    assert (body["error_kind"], body["deadline_exceeded"]) == (
        "model_server_timeout",
        True,
    )
    assert f"or bedrock ({HAIKU_MODEL})" in body["detail"]
    assert calls == ["bedrock_openai", "bedrock"]
    [line] = _failed_lines(caplog)
    assert line.endswith(
        f"fallback=deadline fallback_backend=bedrock fallback_model={HAIKU_MODEL}"
    )


def test_the_fallback_answering_before_the_deadline_is_returned(
    make_client, plan, caplog
):
    answers, _ = plan
    answers["bedrock_openai"] = (5.0, QWEN_ANSWER)
    answers["bedrock"] = (0.05, HAIKU_ANSWER)
    with caplog.at_level(logging.INFO, logger="switch_decision"):
        r = make_client(_qwen()).post("/decide", json=BODY)
    assert r.status_code == 200
    body = r.json()
    assert (body["agent"], body["backend"], body["answered_by"], body["fallback"]) == (
        "billing-bot",
        "bedrock",
        "bedrock",
        "won",
    )
    assert (body["prompt_tokens"], body["output_tokens"]) == (1200, 40)
    assert body["threshold"] == 0.65
    assert _failed_lines(caplog) == []


def test_a_primary_answering_in_time_is_unchanged(make_client, plan):
    answers, calls = plan
    answers["bedrock_openai"] = (0.0, QWEN_ANSWER)
    body = make_client(_qwen()).post("/decide", json=BODY).json()
    assert (body["agent"], body["backend"], body["answered_by"], body["fallback"]) == (
        "deploy-bot",
        "bedrock_openai",
        "bedrock_openai",
        "not_needed",
    )
    assert (body["prompt_tokens"], body["output_tokens"]) == (900, 1)
    assert calls == ["bedrock_openai"]


def test_without_a_fallback_the_response_says_none(make_client, plan):
    answers, _ = plan
    answers["bedrock_openai"] = (0.0, ModelAnswer("deploy-bot", 0.95, ""))
    body = make_client(_qwen(fallbacks={})).post("/decide", json=BODY).json()
    assert (body["fallback"], body["answered_by"]) == (None, "bedrock_openai")
    assert (body["prompt_tokens"], body["output_tokens"]) == (None, None)


def test_a_failure_before_the_deadline_has_no_deadline_flag(make_client, plan):
    answers, _ = plan
    answers["bedrock_openai"] = (
        0.0,
        ModelServerError("Bedrock throttled", kind="throttled"),
    )
    r = make_client(_qwen(fallbacks={})).post("/decide", json=BODY)
    assert r.status_code == 502
    assert r.json() == {"detail": "Bedrock throttled", "error_kind": "throttled"}


# ── /health ─────────────────────────────────────────────────────────────────


def test_health_shows_the_deadline_and_keepwarm(make_client):
    body = make_client(settings_for()).get("/health").json()
    assert (body["deadline_s"], body["keepwarm_s"]) == (6.0, None)
    assert (body["history_limit"], body["thread_history_limit"]) == (30, 30)
    # Keep-warm's interval is long enough that no call is made in the test.
    tc = make_client(settings_for(deadline_s=4.0, keepwarm_s=90.0))
    body = tc.get("/health").json()
    assert (body["deadline_s"], body["keepwarm_s"]) == (4.0, 90.0)
