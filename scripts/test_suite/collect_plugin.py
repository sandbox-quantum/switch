"""pytest plugin that writes what each collected test is, for the inventory.

Loaded with `-p collect_plugin` during `--collect-only`, it writes one JSON
object per test to the file named by `SWITCH_COLLECT_OUT`: its node id, its
file, whether it reaches the database (its fixture closure includes
`postgres_url`, which every database fixture in core depends on), the
properties it is tagged with, whether it is a Hypothesis test, and the markers
that keep it out of the default run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

DATABASE_FIXTURE = "postgres_url"
EXCLUDING_MARKERS = ("integration", "benchmark")


def pytest_collection_finish(session: pytest.Session) -> None:
    target = os.environ.get("SWITCH_COLLECT_OUT")
    if not target:
        raise RuntimeError("collect_plugin loaded without SWITCH_COLLECT_OUT set")
    root = Path(str(session.config.rootpath))
    with open(target, "w") as out:
        for item in session.items:
            path = Path(str(item.path))
            obj = getattr(item, "obj", None)
            row = {
                "nodeid": item.nodeid,
                "file": str(path.relative_to(root))
                if path.is_relative_to(root)
                else str(path),
                "database": DATABASE_FIXTURE in getattr(item, "fixturenames", ()),
                "properties": [
                    str(arg)
                    for mark in item.iter_markers("property")
                    for arg in mark.args
                ],
                "hypothesis": bool(getattr(obj, "is_hypothesis_test", False)),
                "excluded_by": [
                    name for name in EXCLUDING_MARKERS if item.get_closest_marker(name)
                ],
            }
            out.write(json.dumps(row) + "\n")
