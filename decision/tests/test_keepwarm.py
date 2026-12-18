"""Keep-warm: DECISION_KEEPWARM_S, the loop, and the task the service runs."""

import asyncio
import logging
import time

import pytest

from switch_decision import app as app_module
from switch_decision import keepwarm
from switch_decision.backends import InvalidChoiceError, ModelAnswer, ModelServerError
from switch_decision.config import load_settings
from switch_decision.keepwarm import KEEPWARM_REQUEST, LastCall, keep_warm
from switch_decision.otlp_metrics import CATALOGUE, MetricRecorder
from tests.helpers import BODY, settings_for

ENV = ("DECISION_BACKEND", "DECISION_KEEPWARM_S", "GEMINI_DECISION_API_KEY")


@pytest.fixture
def env(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


# ── settings ────────────────────────────────────────────────────────────────


def test_on_by_default_for_qwen_on_bedrock(env):
    env.setenv("DECISION_BACKEND", "bedrock_openai")
    assert load_settings().keepwarm_s == 90.0


@pytest.mark.parametrize("backend", ["llamacpp", "bedrock", "systemone"])
def test_off_by_default_for_any_other_backend(env, backend):
    env.setenv("DECISION_BACKEND", backend)
    assert load_settings().keepwarm_s is None


def test_zero_turns_it_off(env):
    env.setenv("DECISION_BACKEND", "bedrock_openai")
    env.setenv("DECISION_KEEPWARM_S", "0")
    assert load_settings().keepwarm_s is None


def test_another_backend_can_turn_it_on(env):
    env.setenv("DECISION_BACKEND", "bedrock")
    env.setenv("DECISION_KEEPWARM_S", "45")
    assert load_settings().keepwarm_s == 45.0


@pytest.mark.parametrize("value", ["5", "9.9", "-1", "often"])
def test_an_interval_under_ten_seconds_is_refused(env, value):
    env.setenv("DECISION_KEEPWARM_S", value)
    with pytest.raises(ValueError, match="DECISION_KEEPWARM_S"):
        load_settings()


# ── the loop ────────────────────────────────────────────────────────────────


class Backend:
    """A keep-warm call that answers, fails or hangs, and records when it was made."""

    def __init__(self, result: object = None, delay: float = 0.0):
        self.result, self.delay = result, delay
        self.at: list[float] = []

    async def __call__(self) -> object:
        self.at.append(time.monotonic())
        await asyncio.sleep(self.delay)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _run(backend: Backend, seconds: float, interval: float = 0.05, during=None):
    """Run the loop for `seconds`; `during(last)` runs alongside it."""
    recorder = MetricRecorder(CATALOGUE)
    last = LastCall()

    async def main():
        task = asyncio.create_task(keep_warm(backend, interval, 0.2, last, recorder))
        if during is not None:
            await during(last)
        else:
            await asyncio.sleep(seconds)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic()

    began = time.monotonic()
    ended = asyncio.run(main())
    return began, ended, recorder.take()


def test_calls_only_after_the_interval_idle():
    backend = Backend(ModelAnswer("keep-warm", 1.0, ""))
    began, _, sums = _run(backend, 0.18, interval=0.05)
    assert 2 <= len(backend.at) <= 4
    assert backend.at[0] - began >= 0.05
    gaps = [b - a for a, b in zip(backend.at, backend.at[1:])]
    assert all(gap >= 0.045 for gap in gaps)
    assert sums == {("decision.keepwarm", (("outcome", "ok"),)): len(backend.at)}


def test_a_real_call_resets_the_timer():
    backend = Backend(ModelAnswer("keep-warm", 1.0, ""))

    async def busy(last: LastCall):
        # A decision every 20 ms keeps the backend from going idle for 50 ms.
        for _ in range(10):
            last.touch()
            await asyncio.sleep(0.02)

    _run(backend, 0, interval=0.05, during=busy)
    assert backend.at == []


def test_naming_no_candidate_is_still_a_warm_backend():
    backend = Backend(InvalidChoiceError("x", 0.5))
    _, _, sums = _run(backend, 0.08, interval=0.05)
    assert set(sums) == {("decision.keepwarm", (("outcome", "ok"),))}


def test_a_failure_is_one_warning_a_minute(caplog):
    backend = Backend(
        ModelServerError(
            "Bedrock failed: AccessDenied for room text",
            kind="backend_refused",
            log_text="Bedrock failed: ClientError AccessDeniedException",
        )
    )
    with caplog.at_level(logging.DEBUG, logger="switch_decision"):
        _, _, sums = _run(backend, 0.2, interval=0.03)
    assert len(backend.at) >= 3
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert message.startswith("keep-warm call failed outcome=backend_refused ")
    assert "error=Bedrock failed: ClientError AccessDeniedException" in message
    assert "room text" not in caplog.text
    assert sums == {
        ("decision.keepwarm", (("outcome", "backend_refused"),)): len(backend.at)
    }


def test_the_warning_counts_the_failures_it_did_not_log(caplog, monkeypatch):
    monkeypatch.setattr(keepwarm, "WARNING_INTERVAL_S", 0.1)
    backend = Backend(ModelServerError("down", kind="model_server_unreachable"))
    with caplog.at_level(logging.WARNING, logger="switch_decision"):
        _run(backend, 0.25, interval=0.03)
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) >= 2
    assert "failures_not_logged=0" in warnings[0]
    assert "failures_not_logged=0" not in warnings[1]


def test_a_hanging_call_is_cut_at_the_deadline(caplog):
    backend = Backend(ModelAnswer("keep-warm", 1.0, ""), delay=5.0)
    with caplog.at_level(logging.WARNING, logger="switch_decision"):
        began, ended, sums = _run(backend, 0.35, interval=0.05)
    assert ended - began < 1.0
    assert ("decision.keepwarm", (("outcome", "deadline"),)) in sums
    assert "outcome=deadline" in caplog.text


def test_an_unexpected_error_does_not_stop_the_loop(caplog):
    backend = Backend(RuntimeError("bug"))
    with caplog.at_level(logging.WARNING, logger="switch_decision"):
        _, _, sums = _run(backend, 0.15, interval=0.03)
    assert len(backend.at) >= 2
    assert sums[("decision.keepwarm", (("outcome", "error"),))] == len(backend.at)


# ── the service's task ──────────────────────────────────────────────────────


@pytest.fixture
def asked(monkeypatch):
    calls: list[tuple[str, object]] = []

    async def fake_ask(client, settings, req, api_key=None):
        calls.append((settings.backend, req))
        return ModelAnswer("deploy-bot", 0.95, "", runner_up=0.01)

    monkeypatch.setattr(app_module, "ask", fake_ask)
    return calls


def test_the_service_keeps_its_default_backend_warm(make_client, asked, caplog):
    with caplog.at_level(logging.DEBUG, logger="switch_decision"):
        tc = make_client(settings_for(keepwarm_s=0.05))
        time.sleep(0.2)
        assert tc.get("/health").status_code == 200
        tc.__exit__(None, None, None)
    warm = [req for backend, req in asked if req is KEEPWARM_REQUEST]
    assert len(warm) >= 2 and all(b == "llamacpp" for b, _ in asked)
    # No decide line for a keep-warm call, ever.
    assert not [r for r in caplog.records if r.getMessage().startswith("decide")]
    assert "Keep-warm on: a minimal call to llamacpp" in caplog.text
    # Shut down: no more calls.
    count = len(asked)
    time.sleep(0.12)
    assert len(asked) == count


def test_a_decision_resets_the_services_timer(make_client, asked):
    tc = make_client(settings_for(keepwarm_s=0.15))
    for _ in range(6):
        assert tc.post("/decide", json=BODY).status_code == 200
        time.sleep(0.05)
    tc.__exit__(None, None, None)
    assert [req for _, req in asked if req is KEEPWARM_REQUEST] == []
    assert len(asked) == 6


def test_a_call_to_another_backend_does_not_reset_the_timer(make_client, asked):
    s = settings_for(keepwarm_s=0.1, bedrock_enabled=True)
    tc = make_client(s)
    for _ in range(5):
        tc.post("/decide", json=BODY, headers={"X-Decision-Backend": "bedrock"})
        time.sleep(0.05)
    tc.__exit__(None, None, None)
    assert [b for b, req in asked if req is KEEPWARM_REQUEST] != []


def test_off_makes_no_calls(make_client, asked):
    tc = make_client(settings_for(keepwarm_s=None))
    time.sleep(0.15)
    tc.__exit__(None, None, None)
    assert asked == []


def test_a_failing_keepwarm_leaves_health_answering(make_client, monkeypatch, caplog):
    async def failing(client, settings, req, api_key=None):
        raise ModelServerError("no credentials", kind="credentials_missing")

    monkeypatch.setattr(app_module, "ask", failing)
    with caplog.at_level(logging.WARNING, logger="switch_decision"):
        tc = make_client(settings_for(keepwarm_s=0.03))
        time.sleep(0.12)
        assert tc.get("/health").status_code == 200
        tc.__exit__(None, None, None)
    assert "keep-warm call failed outcome=credentials_missing" in caplog.text
