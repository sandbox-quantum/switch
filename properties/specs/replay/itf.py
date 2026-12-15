"""Parser for Quint Informal Trace Format (ITF) JSON traces.

Quint emits ITF traces via:
    quint run --mbt --seed=42 --max-steps=20 --max-samples=1 \\
        --out-itf=trace.itf.json properties/specs/configs.qnt --main=steering_steer

This module decodes ITF tagged encodings (`#bigint`, `#map`, `#set`, `#tup`,
and Quint `Option` records `{tag: "Some", value: ...}` / `{tag: "None"}`)
into plain Python values so language-agnostic trace replay drivers can step
through every abstract action and compare projected model state against a
live implementation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def decode_itf(value: Any) -> Any:
    """Recursively decode a Quint ITF JSON value into plain Python structures."""
    if isinstance(value, list):
        return [decode_itf(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "#bigint" in value and len(value) == 1:
        return int(value["#bigint"])
    if "#set" in value and len(value) == 1:
        return [decode_itf(item) for item in value["#set"]]
    if "#tup" in value and len(value) == 1:
        return tuple(decode_itf(item) for item in value["#tup"])
    if "#map" in value and len(value) == 1:
        return {decode_itf(k): decode_itf(v) for k, v in value["#map"]}
    if value.get("tag") == "None" and set(value.keys()) <= {"tag", "value"}:
        return None
    if value.get("tag") == "Some" and "value" in value and len(value) == 2:
        return decode_itf(value["value"])
    return {k: decode_itf(v) for k, v in value.items()}


@dataclass(frozen=True)
class ITFStep:
    index: int
    action: str
    picks: dict[str, Any]
    state: dict[str, Any]


@dataclass(frozen=True)
class ITFTrace:
    source: str
    vars: list[str]
    state_var: str
    steps: list[ITFStep]


def load_itf_trace(path: Path) -> ITFTrace:
    """Load and decode a Quint `--mbt --out-itf` JSON file."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    meta = raw.get("#meta", {})
    raw_vars: list[str] = list(raw.get("vars", []))
    state_vars = [v for v in raw_vars if not v.startswith("mbt::")]
    if not state_vars:
        raise ValueError(f"{path}: ITF trace has no model state variable in {raw_vars}")
    state_var = state_vars[0]

    steps: list[ITFStep] = []
    for raw_state in raw.get("states", []):
        idx = int(raw_state.get("#meta", {}).get("index", len(steps)))
        action = str(raw_state.get("mbt::actionTaken", "init"))
        picks = decode_itf(raw_state.get("mbt::nondetPicks", {}))
        model_state = decode_itf(raw_state.get(state_var, {}))
        steps.append(
            ITFStep(
                index=idx,
                action=action,
                picks=picks if isinstance(picks, dict) else {},
                state=model_state if isinstance(model_state, dict) else {},
            )
        )
    return ITFTrace(
        source=str(meta.get("source", path.name)),
        vars=raw_vars,
        state_var=state_var,
        steps=steps,
    )
