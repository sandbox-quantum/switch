"""The switch_core package's modules, parsed once per test process.

Tests that scan the source for a call or an import shape read every module;
parsing the package is the slow part, so they share one parse. The trees are
shared too: a test reads them and never changes them.
"""

from __future__ import annotations

import ast
import functools
import gc
import pathlib

import switch_core

PACKAGE = pathlib.Path(switch_core.__file__).resolve().parent


@functools.cache
def parsed_modules() -> tuple[tuple[pathlib.Path, ast.Module], ...]:
    """Every module under `PACKAGE`, with its parsed tree, in `rglob` order.

    The collector is paused while the trees are built: they are kept, so
    every collection it would run on the way scans a growing heap for
    nothing and doubles the cost of the parse.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        return tuple(
            (path, ast.parse(path.read_text(), filename=str(path)))
            for path in PACKAGE.rglob("*.py")
        )
    finally:
        if was_enabled:
            gc.enable()
