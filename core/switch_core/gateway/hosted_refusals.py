"""A refusal on a hosted box route, counted by fixed words
(`switch.hosted.route_refusals`) as it is raised."""

from __future__ import annotations

from fastapi import HTTPException

from switch_core.observability.hosted import record_route_refusal


def refusal(route: str, reason: str, status: int, detail: str) -> HTTPException:
    record_route_refusal(route, reason)
    return HTTPException(status, detail)
