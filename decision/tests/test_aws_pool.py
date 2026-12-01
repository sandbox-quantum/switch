"""DECISION_AWS_MAX_POOL: Bedrock clients' connection pools and the worker
threads Bedrock calls run on."""

import asyncio
import io
import json
import threading

import pytest

from switch_decision import backends
from switch_decision.config import load_settings
from switch_decision.models import DecideRequest
from tests.helpers import BODY, settings_for

QWEN = "qwen.qwen3-235b-a22b-2507-v1:0"


def test_the_pool_defaults_to_fifty(monkeypatch):
    monkeypatch.delenv("DECISION_AWS_MAX_POOL", raising=False)
    assert load_settings().aws_max_pool == 50
    monkeypatch.setenv("DECISION_AWS_MAX_POOL", "80")
    assert load_settings().aws_max_pool == 80


@pytest.mark.parametrize("value", ["0", "-1", "many", "1.5"])
def test_a_bad_pool_size_is_refused(monkeypatch, value):
    monkeypatch.setenv("DECISION_AWS_MAX_POOL", value)
    with pytest.raises(ValueError, match="DECISION_AWS_MAX_POOL"):
        load_settings()


def test_bedrock_clients_get_the_pool_size(monkeypatch):
    configs = []

    class Session:
        def __init__(self, profile_name=None, region_name=None):
            pass

        def client(self, service, config):
            configs.append(config)
            return object()

    monkeypatch.setattr(backends.boto3, "Session", Session)
    monkeypatch.setattr(backends, "_aws_clients", {})
    backends.bedrock_openai_client(settings_for(aws_max_pool=64))
    [config] = configs
    assert config.max_pool_connections == 64
    assert config.retries == {"max_attempts": 2}


def test_bedrock_calls_run_on_their_own_pool_of_that_size(monkeypatch):
    s = settings_for(
        backend="bedrock_openai", model=QWEN, bedrock_openai_model=QWEN, aws_max_pool=3
    )
    executor = backends.bedrock_executor(s)
    assert executor._max_workers == 3
    assert backends.bedrock_executor(s) is executor
    names: list[str] = []
    release = threading.Event()
    running = threading.Semaphore(0)

    class Qwen:
        def invoke_model(self, **kw):
            names.append(threading.current_thread().name)
            running.release()
            release.wait(5)
            top = [{"token": "A", "logprob": -0.01}]
            body = {"choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}]}
            return {"body": io.BytesIO(json.dumps(body).encode())}

    monkeypatch.setattr(backends, "bedrock_openai_client", lambda _: Qwen())
    req = DecideRequest(**BODY)

    async def main():
        calls = [
            asyncio.create_task(backends.ask_bedrock_openai(s, req)) for _ in range(4)
        ]
        # Three run at once; the fourth waits for a thread of this pool.
        for _ in range(3):
            await asyncio.to_thread(running.acquire, True, 2)
        await asyncio.sleep(0.05)
        assert len(names) == 3
        release.set()
        return await asyncio.gather(*calls)

    answers = asyncio.run(main())
    assert [a.choice for a in answers] == ["deploy-bot"] * 4
    assert all(name.startswith("bedrock") for name in names)


def test_a_burst_of_first_calls_makes_one_client(monkeypatch):
    made: list[int] = []

    class Session:
        def __init__(self, profile_name=None, region_name=None):
            # Resolving credentials takes a while: a race would show here.
            threading.Event().wait(0.05)
            made.append(1)

        def client(self, service, config):
            return object()

    monkeypatch.setattr(backends.boto3, "Session", Session)
    monkeypatch.setattr(backends, "_aws_clients", {})
    s = settings_for(aws_max_pool=20)
    clients: list[object] = []
    threads = [
        threading.Thread(target=lambda: clients.append(backends.bedrock_client(s)))
        for _ in range(20)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(made) == 1 and len({id(c) for c in clients}) == 1
