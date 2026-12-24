from __future__ import annotations

import importlib.util
import ssl
from pathlib import Path
from types import ModuleType

import pytest

STUB_CONTROLLER = (
    Path(__file__).resolve().parents[2] / "system-lane" / "stub-box" / "stub_controller.py"
)


def _load_stub(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("SWITCH_SERVER", "https://switch.example.invalid")
    monkeypatch.setattr(ssl, "create_default_context", lambda **_kwargs: object())
    spec = importlib.util.spec_from_file_location("stub_controller", STUB_CONTROLLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_next_seq_is_monotonic_and_persists_across_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _load_stub(monkeypatch)
    seq_file = tmp_path / "controller" / "stub-status-seq"

    assert stub.next_seq(seq_file, now_ms=1_000) == 1_000
    assert stub.next_seq(seq_file, now_ms=1_000) == 1_001
    assert stub.next_seq(seq_file, now_ms=500) == 1_002

    # Reload module to simulate container restart after a rollout.
    restarted = _load_stub(monkeypatch)
    assert restarted.next_seq(seq_file, now_ms=0) == 1_003
    assert restarted.next_seq(seq_file, now_ms=5_000) == 5_000
