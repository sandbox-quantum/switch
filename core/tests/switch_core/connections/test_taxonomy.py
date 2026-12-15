"""Tests for the single-source connector catalog taxonomy and keywords."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from switch_core.connections.loader import CATALOG, ConnectionDefinition
from switch_core.connections.taxonomy import (
    CATEGORY_BY_ID,
    CATEGORY_GROUPS,
    CATEGORY_TO_ID,
    resolve_categories,
    resolve_category_id,
    serialize_categories,
)


def _minimal_entry(**overrides) -> dict:
    return {
        "slug": "example",
        "name": "Example",
        "category": "Docs & Files",
        "description": "An example connector.",
        "enabled": False,
        "auth": {"type": "oauth"},
        **overrides,
    }


def test_every_catalog_entry_resolves_to_a_canonical_category():
    for slug, entry in CATALOG.items():
        resolved = resolve_categories(
            entry.definition.category, entry.definition.secondary_categories
        )
        assert resolved, f"{slug} did not resolve to any taxonomy category"
        assert all(cat["id"] in CATEGORY_BY_ID for cat in resolved), slug


def test_serialize_categories_preserves_canonical_order_and_splits_meetings_and_design():
    serialized = serialize_categories()
    assert [c["id"] for c in serialized] == [g.id for g in CATEGORY_GROUPS]
    labels = [c["label"] for c in serialized]
    assert "Meetings" in labels
    assert "Design" in labels
    assert "Meetings & Design" not in labels


def test_resolve_category_id_handles_canonical_ids_canonical_labels_and_legacy_labels():
    assert resolve_category_id("docs_files") == "docs_files"
    assert resolve_category_id("Docs & Files") == "docs_files"
    assert resolve_category_id("Knowledge base") == "docs_files"
    assert resolve_category_id("CRM") == "business"
    assert resolve_category_id("Meetings") == "meetings"
    assert resolve_category_id("Design") == "design"
    assert resolve_category_id(None) is None
    assert resolve_category_id("") is None
    assert resolve_category_id("unknown") is None


def test_resolve_categories_orders_primary_first_and_deduplicates():
    assert resolve_categories("Project management", ["docs_files"]) == [
        {"id": "projects", "label": "Projects"},
        {"id": "docs_files", "label": "Docs & Files"},
    ]
    assert resolve_categories("Meetings", ["meetings", "design", "design"]) == [
        {"id": "meetings", "label": "Meetings"},
        {"id": "design", "label": "Design"},
    ]
    assert resolve_categories(None) == []


def test_google_calendar_and_multi_domain_entries_resolve_as_expected():
    gcal = CATALOG["google-calendar"].definition
    assert gcal.category == "Meetings"
    assert resolve_categories(gcal.category, gcal.secondary_categories) == [
        {"id": "meetings", "label": "Meetings"}
    ]
    assert "calendar" in gcal.keywords

    atlassian = CATALOG["atlassian"].definition
    assert resolve_categories(atlassian.category, atlassian.secondary_categories) == [
        {"id": "projects", "label": "Projects"},
        {"id": "docs_files", "label": "Docs & Files"},
    ]

    notion = CATALOG["notion"].definition
    assert resolve_categories(notion.category, notion.secondary_categories) == [
        {"id": "docs_files", "label": "Docs & Files"},
        {"id": "projects", "label": "Projects"},
    ]


def test_loader_rejects_duplicate_or_redundant_secondary_categories():
    with pytest.raises(
        ValidationError, match="secondary_categories must not repeat primary"
    ):
        ConnectionDefinition.model_validate(
            _minimal_entry(
                category="Knowledge base", secondary_categories=["docs_files"]
            )
        )

    with pytest.raises(
        ValidationError, match="secondary_categories must not contain duplicates"
    ):
        ConnectionDefinition.model_validate(
            _minimal_entry(
                category="Meetings", secondary_categories=["design", "design"]
            )
        )


def test_loader_rejects_duplicate_or_untrimmed_keywords():
    with pytest.raises(ValidationError, match="must not repeat"):
        ConnectionDefinition.model_validate(_minimal_entry(keywords=["Wiki", "wiki"]))

    with pytest.raises(ValidationError, match="leading or trailing spaces"):
        ConnectionDefinition.model_validate(_minimal_entry(keywords=[" wiki "]))


def test_all_accepted_categories_map_to_known_group_ids():
    for label, group_id in CATEGORY_TO_ID.items():
        assert group_id in CATEGORY_BY_ID, label
