"""Telling which constraint an `IntegrityError` broke."""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError


def is_unique_violation(exc: IntegrityError) -> bool:
    """Whether `exc` is a unique constraint refusing a duplicate (SQLSTATE
    23505), as opposed to a foreign key, a check or a not-null."""
    orig = exc.orig
    if orig is None:
        return False
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == "23505"
