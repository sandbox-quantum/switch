"""pytest plugin that loads one module as a mutant, without touching the file.

Loaded with `-p mutation_plugin` (with this directory on `PYTHONPATH`) and
told which mutant to load by `SWITCH_MUTANT`, as `module.name:index:/path/to/module.py`.
It puts an import finder first on `sys.meta_path` that compiles that module
from its source with the mutant applied (`mutants.apply_mutant`). Nothing is
written to the tree, so several mutants can run at once in one checkout, and
an interrupted run leaves nothing behind.

Plugins named with `-p` load before any conftest, so the module is not yet
imported when the finder goes in. If it is, the plugin stops the run: the
original would be tested in place of the mutant.

When the mutant is compiled, the plugin creates the file named by
`SWITCH_MUTANT_LOADED`. The runner uses it to tell a mutant the tests never
imported from one they ran and did not notice. pytest-xdist workers inherit
the environment and load the plugin too. Python processes that tests start
for themselves do not: in them the module is the original.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

from mutants import apply_mutant


class _MutantLoader(importlib.abc.Loader):
    def __init__(self, path: str, index: int, loaded_marker: str | None) -> None:
        self.path = path
        self.index = index
        self.loaded_marker = loaded_marker

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        source = Path(self.path).read_text()
        code = compile(apply_mutant(source, self.index), self.path, "exec")
        if self.loaded_marker:
            Path(self.loaded_marker).touch()
        exec(code, module.__dict__)


class _MutantFinder(importlib.abc.MetaPathFinder):
    def __init__(
        self, name: str, path: str, index: int, loaded_marker: str | None
    ) -> None:
        self.name = name
        self.loader = _MutantLoader(path, index, loaded_marker)
        self.path = path

    def find_spec(self, fullname, path, target=None):  # type: ignore[no-untyped-def]
        if fullname != self.name:
            return None
        is_package = Path(self.path).name == "__init__.py"
        spec = importlib.util.spec_from_file_location(
            fullname,
            self.path,
            loader=self.loader,
            submodule_search_locations=[str(Path(self.path).parent)]
            if is_package
            else None,
        )
        return spec


def _install() -> None:
    raw = os.environ.get("SWITCH_MUTANT")
    if not raw:
        raise RuntimeError("mutation_plugin loaded without SWITCH_MUTANT set")
    name, index, path = raw.split(":", 2)
    if name in sys.modules:
        raise RuntimeError(
            f"{name} was imported before the mutation plugin loaded; the mutant would not be tested"
        )
    sys.meta_path.insert(
        0, _MutantFinder(name, path, int(index), os.environ.get("SWITCH_MUTANT_LOADED"))
    )


_install()
