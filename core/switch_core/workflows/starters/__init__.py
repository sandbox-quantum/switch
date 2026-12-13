"""Official flagship workflow starters shipped with Switch.

Each YAML document in this package defines a Spotlight starter card with its
sample sandbox event and canonical `WorkflowSpec`. Starters are validated on
load and compiled to Template v2 without silent fallbacks.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from switch_core.workflows.models import WorkflowSpec

_STARTERS_DIR = Path(__file__).resolve().parent
_STARTER_ORDER: tuple[str, ...] = (
    "pagerduty-incident-response",
    "pr-review-express",
)


class WorkflowStarterSampleEvent(BaseModel):
    room_key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    body: str = Field(min_length=1)
    reaction: str | None = None


class WorkflowStarterView(BaseModel):
    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    subtitle: str = Field(min_length=1)
    logos: list[str] = Field(default_factory=list)
    source: Literal["builtin", "template"] = "builtin"
    template_id: str | None = None
    sample_event: WorkflowStarterSampleEvent
    spec: WorkflowSpec


@lru_cache(maxsize=1)
def list_workflow_starters() -> tuple[WorkflowStarterView, ...]:
    """Load and validate all official workflow starters in display order."""
    loaded: dict[str, WorkflowStarterView] = {}
    for path in sorted(_STARTERS_DIR.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        starter = WorkflowStarterView.model_validate(raw)
        if starter.id != path.stem:
            raise ValueError(
                f"Workflow starter {path.name!r} has id {starter.id!r} != stem {path.stem!r}"
            )
        loaded[starter.id] = starter

    ordered: list[WorkflowStarterView] = []
    for slug in _STARTER_ORDER:
        if slug not in loaded:
            raise RuntimeError(f"Required official workflow starter missing: {slug}")
        ordered.append(loaded.pop(slug))
    for slug in sorted(loaded):
        ordered.append(loaded[slug])
    return tuple(ordered)


def get_workflow_starter(starter_id: str) -> WorkflowStarterView | None:
    for starter in list_workflow_starters():
        if starter.id == starter_id:
            return starter
    return None
