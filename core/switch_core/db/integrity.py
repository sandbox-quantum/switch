"""Telling which constraint an `IntegrityError` broke."""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError, IntegrityError

_CONCURRENT_WRITE_SQLSTATES = frozenset({"23505", "40P01", "40001"})


def is_unique_violation(exc: IntegrityError) -> bool:
    """Whether `exc` is a unique constraint refusing a duplicate (SQLSTATE
    23505), as opposed to a foreign key, a check or a not-null."""
    orig = exc.orig
    if orig is None:
        return False
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == "23505"


def is_concurrent_write_error(exc: DBAPIError) -> bool:
    """Whether `exc` is a retryable concurrent-write error (unique violation
    23505, deadlock 40P01, or serialization failure 40001)."""
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return code in _CONCURRENT_WRITE_SQLSTATES
