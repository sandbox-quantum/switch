import pytest

from switch_decision.config import load_settings


def test_defaults(monkeypatch):
    for k in (
        "DECISION_BACKEND",
        "DECISION_MODEL",
        "DECISION_CONFIDENCE_THRESHOLD",
        "LLAMACPP_URL",
        "DECISION_SERVICE_TOKEN",
        "DECISION_BEDROCK_ENABLED",
        "MODEL_SERVER_TOKEN",
        "DECISION_MIN_LEAD",
        "GEMINI_DECISION_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert (s.backend, s.model, s.confidence_threshold) == (
        "llamacpp",
        "qwen3.5-4b-q4_k_m",
        0.6,
    )
    assert s.llamacpp_url == "http://127.0.0.1:8300"
    assert (s.service_token, s.bedrock_enabled) == (None, False)
    assert s.model_server_token is None
    assert s.min_lead is None
    assert s.gemini_decision_api_key is None
    assert s.gemini_decision_model == "gemini-decision-1"


def test_ollama_backend_default_model(monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND", "ollama")
    monkeypatch.delenv("DECISION_MODEL", raising=False)
    assert load_settings().model == "qwen3.5:9b"


@pytest.mark.parametrize("value", ["-0.1", "1.5"])
def test_threshold_out_of_range_refused(monkeypatch, value):
    monkeypatch.setenv("DECISION_CONFIDENCE_THRESHOLD", value)
    with pytest.raises(ValueError, match="between 0 and 1"):
        load_settings()


def test_unknown_backend_refused(monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND", "vertex")
    with pytest.raises(ValueError, match="DECISION_BACKEND"):
        load_settings()


def test_bedrock_backend_defaults(monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND", "bedrock")
    for k in ("DECISION_MODEL", "DECISION_BEDROCK_MODEL", "AWS_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert (s.model, s.aws_region, s.aws_profile) == (
        "us.anthropic.claude-haiku-5-5",
        "us-east-1",
        None,
    )


def test_bedrock_model_setting_is_the_bedrock_default(monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND", "bedrock")
    monkeypatch.setenv("DECISION_BEDROCK_MODEL", "us.anthropic.some-other-v1:0")
    monkeypatch.delenv("DECISION_MODEL", raising=False)
    assert load_settings().model == "us.anthropic.some-other-v1:0"


@pytest.mark.parametrize(
    ("value", "enabled"), [("1", True), ("true", True), ("0", False), ("", False)]
)
def test_bedrock_enabled_flag(monkeypatch, value, enabled):
    monkeypatch.setenv("DECISION_BEDROCK_ENABLED", value)
    assert load_settings().bedrock_enabled is enabled


def test_history_limit_defaults_to_eight(monkeypatch):
    monkeypatch.delenv("DECISION_HISTORY_LIMIT", raising=False)
    assert load_settings().history_limit == 8


def test_model_server_token(monkeypatch):
    monkeypatch.setenv("MODEL_SERVER_TOKEN", "s3cret")
    assert load_settings().model_server_token == "s3cret"
    monkeypatch.setenv("MODEL_SERVER_TOKEN", "")
    assert load_settings().model_server_token is None


@pytest.mark.parametrize(
    ("value", "expected"), [("0.05", 0.05), ("0", 0.0), ("", None), (" ", None)]
)
def test_min_lead(monkeypatch, value, expected):
    monkeypatch.setenv("DECISION_MIN_LEAD", value)
    assert load_settings().min_lead == expected


@pytest.mark.parametrize("value", ["-0.01", "1.5"])
def test_min_lead_out_of_range_refused(monkeypatch, value):
    monkeypatch.setenv("DECISION_MIN_LEAD", value)
    with pytest.raises(ValueError, match="DECISION_MIN_LEAD must be between 0 and 1"):
        load_settings()


def test_gemini_backend_without_a_key_fails_at_startup(monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND", "gemini_decision")
    monkeypatch.setenv("GEMINI_DECISION_API_KEY", " ")
    with pytest.raises(ValueError, match="GEMINI_DECISION_API_KEY"):
        load_settings()


def test_gemini_backend_settings(monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND", "gemini_decision")
    monkeypatch.setenv("GEMINI_DECISION_API_KEY", "g-key")
    for k in ("DECISION_MODEL", "DECISION_GEMINI_MODEL", "GEMINI_DECISION_URL"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert (s.backend, s.model, s.gemini_decision_api_key) == (
        "gemini_decision",
        "gemini-decision-1",
        "g-key",
    )
    assert s.gemini_decision_url == (
        "https://generativelanguage.googleapis.com/v1beta/decisions"
    )
    # The key never shows in the settings' repr, so never in a log of them.
    assert "g-key" not in repr(s)
    monkeypatch.setenv("DECISION_GEMINI_MODEL", "gemini-decision-2")
    assert load_settings().model == "gemini-decision-2"


def test_thread_history_limit_defaults_to_thirty(monkeypatch):
    monkeypatch.delenv("DECISION_THREAD_HISTORY_LIMIT", raising=False)
    monkeypatch.delenv("DECISION_HISTORY_LIMIT", raising=False)
    s = load_settings()
    assert (s.history_limit, s.thread_history_limit) == (8, 30)
    assert (s.history_limits.recent, s.history_limits.thread) == (8, 30)
    monkeypatch.setenv("DECISION_THREAD_HISTORY_LIMIT", "16")
    assert load_settings().thread_history_limit == 16


@pytest.mark.parametrize("value", ["0", "-3", "lots", "2.5"])
def test_a_bad_thread_history_limit_is_refused(monkeypatch, value):
    monkeypatch.setenv("DECISION_THREAD_HISTORY_LIMIT", value)
    with pytest.raises(ValueError, match="DECISION_THREAD_HISTORY_LIMIT"):
        load_settings()
