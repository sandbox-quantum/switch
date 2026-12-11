"""The metric catalogue is consistent with itself.

The monitors and dashboards that read these metrics are maintained outside
this repository, with the deployment's infrastructure, so nothing here checks
them against the catalogue. What is checked is that every metric defined is
one the registry will accept, under a name those queries can match.
"""

from __future__ import annotations

import re

from switch_core.observability import catalogue
from switch_core.observability.catalogue import CATALOGUE, MetricSpec

_DEFINED = [
    value for value in vars(catalogue).values() if isinstance(value, MetricSpec)
]


def test_every_defined_metric_is_in_the_catalogue_under_its_own_name() -> None:
    """A spec left out of `CATALOGUE` can't be recorded, and two specs sharing
    a name collapse into one entry without a word."""
    names = [spec.name for spec in _DEFINED]
    assert len(set(names)) == len(names), sorted(
        name for name in set(names) if names.count(name) > 1
    )
    for spec in _DEFINED:
        assert CATALOGUE.get(spec.name) is spec, spec.name
    assert len(CATALOGUE) == len(_DEFINED)


def test_metric_names_are_dotted_lowercase_under_switch() -> None:
    for name in CATALOGUE:
        assert re.fullmatch(r"switch\.[a-z0-9_]+(\.[a-z0-9_]+)+", name), name


def test_only_histograms_carry_bounds() -> None:
    for spec in CATALOGUE.values():
        if spec.bounds is not None:
            assert spec.kind == "histogram", spec.name
            assert list(spec.bounds) == sorted(set(spec.bounds)), spec.name
