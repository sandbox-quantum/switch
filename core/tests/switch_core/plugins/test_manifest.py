"""What a plugin may say about itself, and what an item may carry."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from switch_core.decision.routing import RoutingMode
from switch_core.plugins.bundle import (
    HOW_IT_WORKS_STEP_MAX_CHARS,
    check_basics,
    manifest_of,
)
from switch_core.plugins.manifest import (
    SUMMARY_MAX_BYTES,
    PluginError,
    item_types_of,
    require_base_url,
    require_ref,
    require_summary,
)
from switch_core.rooms_yaml import ROUTING_MODES, RoutingSpec

REGISTER_SCRIPT = (
    Path(__file__).resolve().parents[4] / "scripts" / "plugins" / "register.py"
)


def _register_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("register_plugin", REGISTER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _type(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "design",
        "instructions": "Open it with the pass.",
        "accesses": ["read", "write"],
        **overrides,
    }


def test_a_type_listing_read_and_write_and_more_is_taken() -> None:
    [item_type] = item_types_of(
        [_type(accesses=["read", "write", "comment"])], kept=False
    )
    assert item_type.accesses == ("read", "write", "comment")


@pytest.mark.parametrize(
    ("types", "says"),
    [
        ([], "at least one"),
        ([_type(accesses=["read"])], "write"),
        ([_type(name="Design")], "slug"),
        ([_type(), _type()], "twice"),
        ([_type(accesses=["read", "write", "read"])], "twice"),
        ([_type(instructions=None)], "instructions"),
    ],
)
def test_a_type_that_does_not_hold_is_refused(
    types: list[dict[str, Any]], says: str
) -> None:
    with pytest.raises(PluginError, match=says) as refused:
        item_types_of(types, kept=False)
    assert refused.value.code == "INVALID_PLUGIN"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.test",
        "http://",
        "https://user:pw@example.test",
        "https://example.test/?q=1",
        "https://example.test/#x",
        "example.test",
    ],
)
def test_a_base_url_must_be_plain_http(url: str) -> None:
    with pytest.raises(PluginError):
        require_base_url(url)


def test_a_base_url_with_a_path_and_port_is_taken() -> None:
    assert require_base_url("http://127.0.0.1:8100/store") == (
        "http://127.0.0.1:8100/store"
    )


@pytest.mark.parametrize("ref", ["", " a", "a b", "-a", "a/b", "x" * 201])
def test_a_ref_that_is_not_an_id_is_refused(ref: str) -> None:
    with pytest.raises(PluginError):
        require_ref(ref)


def test_a_summary_over_the_cap_is_refused() -> None:
    assert require_summary({"a": "x" * (SUMMARY_MAX_BYTES - 20)})
    with pytest.raises(PluginError) as refused:
        require_summary({"a": "x" * SUMMARY_MAX_BYTES})
    assert refused.value.code == "SUMMARY_TOO_LARGE"


def test_register_reads_an_instructions_file_under_the_manifest_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _register_script()
    folder = tmp_path / "plugin"
    (folder / "agents").mkdir(parents=True)
    (folder / "agents" / "designer.md").write_text("Design the page.", encoding="utf-8")
    manifest_path = folder / "plugin.json"
    manifest_path.write_text(
        json.dumps(
            {
                "slug": "playground",
                "name": "Playground",
                "agents": [
                    {
                        "key": "designer",
                        "description": "Designer",
                        "instructionsFile": "agents/designer.md",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_call(
        opener: Any, method: str, url: str, body: dict[str, Any] | None = None
    ) -> Any:
        calls.append((method, url, body))
        if url.endswith("/plugins"):
            return {
                "plugin": {"pluginId": "pid-1", "slug": "playground", "store": None},
                "secret": None,
            }
        return None

    monkeypatch.setattr(module, "_call", fake_call)
    monkeypatch.setattr(
        "sys.argv",
        [
            "register.py",
            "--switch",
            "http://127.0.0.1:8000",
            "--email",
            "admin@switch.local",
            "--password",
            "secret",
            "--manifest",
            str(manifest_path),
        ],
    )

    assert module.main() == 0
    assert calls[1] == (
        "POST",
        "http://127.0.0.1:8000/gateway/plugins",
        {
            "slug": "playground",
            "name": "Playground",
            "agents": [
                {
                    "key": "designer",
                    "description": "Designer",
                    "instructions": "Design the page.",
                }
            ],
        },
    )


@pytest.mark.parametrize(
    "instructions_file",
    [
        "/etc/passwd",
        "../secret.txt",
        "agents/../../secret.txt",
        "..\\secret.txt",
        "outside-link.md",
        "agents",
        "agents/missing.md",
        ".",
        "",
        None,
    ],
)
def test_register_refuses_an_instructions_file_outside_the_manifest_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    instructions_file: Any,
) -> None:
    module = _register_script()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    folder = tmp_path / "plugin"
    (folder / "agents").mkdir(parents=True)
    (folder / "outside-link.md").symlink_to(outside)
    manifest_path = folder / "plugin.json"
    manifest_path.write_text(
        json.dumps(
            {
                "slug": "playground",
                "name": "Playground",
                "agents": [
                    {
                        "key": "designer",
                        "description": "Designer",
                        "instructionsFile": instructions_file,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    calls: list[Any] = []
    monkeypatch.setattr(module, "_call", lambda *args: calls.append(args))
    monkeypatch.setattr(
        "sys.argv",
        [
            "register.py",
            "--switch",
            "http://127.0.0.1:8000",
            "--email",
            "admin@switch.local",
            "--password",
            "secret",
            "--manifest",
            str(manifest_path),
        ],
    )

    assert module.main() == 2
    assert calls == []
    assert "instructionsFile" in capsys.readouterr().err


def test_how_it_works_step_accepts_up_to_cap_and_refuses_longer() -> None:
    step_at_cap = "x" * HOW_IT_WORKS_STEP_MAX_CHARS
    basics = check_basics(
        manifest_of(
            {
                "slug": "studio",
                "name": "Studio",
                "screens": {"hosted": True},
                "about": {"howItWorks": [step_at_cap]},
            }
        )
    )
    assert HOW_IT_WORKS_STEP_MAX_CHARS >= 500
    assert basics.about["howItWorks"] == [step_at_cap]

    with pytest.raises(PluginError, match=str(HOW_IT_WORKS_STEP_MAX_CHARS)) as refused:
        check_basics(
            manifest_of(
                {
                    "slug": "studio",
                    "name": "Studio",
                    "screens": {"hosted": True},
                    "about": {"howItWorks": ["x" * (HOW_IT_WORKS_STEP_MAX_CHARS + 1)]},
                }
            )
        )
    assert refused.value.code == "INVALID_PLUGIN"


def test_routing_spec_accepts_auto_route_alias() -> None:
    spec = RoutingSpec.model_validate({"mode": "auto_route"})
    assert spec.mode == "auto_route"
    assert ROUTING_MODES[spec.mode] is RoutingMode.AUTO_ROUTE
    with pytest.raises(ValueError, match="one_agent"):
        RoutingSpec.model_validate({"mode": "auto_route", "agent": "helper"})
