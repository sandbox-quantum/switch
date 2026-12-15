"""Connector catalog taxonomy: single source of truth for categories.

Core owns the controlled browse taxonomy (`CATEGORY_GROUPS`) and maps both
canonical group labels and legacy fine-grained catalog labels onto stable
category IDs. Frontends render filter pills and custom-connector category
choices directly from the API's `categories` list, so adding or renaming a
category is a backend-only change that keeps UI, API, and stored custom
connectors consistent.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, get_args

CategoryId = Literal[
    "docs_files",
    "engineering",
    "observability",
    "projects",
    "data",
    "business",
    "meetings",
    "design",
]


@dataclass(frozen=True)
class CategorySpec:
    """One top-level browse category in the connector catalog."""

    id: CategoryId
    label: str


# Ordered canonical browse categories exposed by `GET /service-connections`.
# Keep top-level domains compact (~8-12); use `keywords` on catalog entries for
# fine-grained search terms (CRM, wiki, incidents, billing, etc.).
CATEGORY_GROUPS: tuple[CategorySpec, ...] = (
    CategorySpec("docs_files", "Docs & Files"),
    CategorySpec("engineering", "Engineering"),
    CategorySpec("observability", "Observability"),
    CategorySpec("projects", "Projects"),
    CategorySpec("data", "Data"),
    CategorySpec("business", "Business"),
    CategorySpec("meetings", "Meetings"),
    CategorySpec("design", "Design"),
)

CATEGORY_BY_ID: dict[CategoryId, CategorySpec] = {
    spec.id: spec for spec in CATEGORY_GROUPS
}

# Accepted `category` values in `connection.yaml` and custom-connector writes:
# both the canonical browse labels and the legacy fine-grained labels kept for
# backward compatibility with existing catalog entries and stored rows.
Category = Literal[
    # Canonical browse labels
    "Docs & Files",
    "Engineering",
    "Observability",
    "Projects",
    "Data",
    "Business",
    "Meetings",
    "Design",
    # Legacy fine-grained labels (mapped onto canonical IDs below)
    "Source control",
    "Project management",
    "Knowledge base",
    "Productivity",
    "File storage",
    "Deployment",
    "CRM",
    "Customer support",
    "Payments",
    "Marketing",
    "Analytics",
    "E-commerce",
]

# Maps every accepted `Category` label (plus legacy strings) to its stable ID.
CATEGORY_TO_ID: dict[str, CategoryId] = {
    # Canonical labels
    "Docs & Files": "docs_files",
    "Engineering": "engineering",
    "Observability": "observability",
    "Projects": "projects",
    "Data": "data",
    "Business": "business",
    "Meetings": "meetings",
    "Design": "design",
    # Legacy fine-grained labels
    "Productivity": "docs_files",
    "Knowledge base": "docs_files",
    "File storage": "docs_files",
    "Source control": "engineering",
    "Deployment": "engineering",
    "Project management": "projects",
    "Analytics": "data",
    "CRM": "business",
    "Customer support": "business",
    "Marketing": "business",
    "Payments": "business",
    "E-commerce": "business",
}

_LOOKUP_BY_NORMALIZED: dict[str, CategoryId] = {
    **{spec.id.lower(): spec.id for spec in CATEGORY_GROUPS},
    **{label.lower(): cid for label, cid in CATEGORY_TO_ID.items()},
}

# Fail at import time if `Category` and `CATEGORY_TO_ID` ever drift apart.
assert set(get_args(Category)) == set(CATEGORY_TO_ID), (
    "Category Literal and CATEGORY_TO_ID must stay in exact sync"
)


def resolve_category_id(category: str | None) -> CategoryId | None:
    """Resolve a canonical ID, canonical label, or legacy label to its stable ID."""
    if not category:
        return None
    return _LOOKUP_BY_NORMALIZED.get(category.strip().lower())


def resolve_categories(
    primary: str | None,
    secondary: Sequence[CategoryId] = (),
) -> list[dict[str, str]]:
    """Return ordered, deduplicated `{id, label}` categories (primary first)."""
    seen: list[CategoryId] = []
    primary_id = resolve_category_id(primary)
    if primary_id is not None:
        seen.append(primary_id)
    for extra in secondary:
        if extra in CATEGORY_BY_ID and extra not in seen:
            seen.append(extra)
    return [{"id": cid, "label": CATEGORY_BY_ID[cid].label} for cid in seen]


def serialize_categories() -> list[dict[str, str]]:
    """Return the full ordered catalog taxonomy for `GET /service-connections`."""
    return [{"id": spec.id, "label": spec.label} for spec in CATEGORY_GROUPS]
