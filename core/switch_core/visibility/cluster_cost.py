"""The cluster dashboard's cost card: this month's AWS cost and forecast.

Read from Cost Explorer with Core's own AWS identity (its Pod Identity role,
which may call `ce:GetCostAndUsage` and `ce:GetCostForecast` and nothing
else). Filtered on the `switch:deployment` cost allocation tag when the server
names its value (`CLUSTER_COST_DEPLOYMENT_TAG`, which the switch-server chart
sets), so it is this deployment's cost alone; when that can't be read, or
reads nothing at all (the tag isn't activated for cost allocation yet: Cost
Explorer then answers $0 rather than an error, and a running deployment never
costs nothing), the account's whole cost, said as such; when neither can (no
role, no permission, no network), `unavailable`, with no figure at all.

A server that names no tag value is not a private cluster's, and never calls
AWS: `unavailable`, `not_connected`. Kept for `CACHE_FOR`: Cost Explorer is
charged per request, and the figures move daily.

Only totals in US dollars reach the dashboard, never a resource or service.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

import boto3  # type: ignore[import-untyped]
from botocore.exceptions import (  # type: ignore[import-untyped]
    ClientError,
    NoCredentialsError,
    NoRegionError,
)

logger = logging.getLogger(__name__)

#: How long a reading is kept before Cost Explorer is asked again.
CACHE_FOR = timedelta(hours=6)
#: The tag the deployment's resources carry (its value is per deployment).
DEPLOYMENT_TAG_KEY = "switch:deployment"
#: Cost Explorer's one endpoint.
CE_REGION = "us-east-1"

CostState = Literal["ok", "account_wide", "unavailable"]
#: Why a reading isn't this deployment's own cost, as a code the UI words:
#: Core has no AWS identity (`not_connected`), its identity may not read Cost
#: Explorer (`no_permission`), or the figure is the whole account's
#: (`account_wide`).
CostNote = Literal["not_connected", "no_permission", "account_wide"]

_DENIED = frozenset({"AccessDeniedException", "AccessDenied", "UnauthorizedOperation"})


@dataclass(frozen=True)
class CostReading:
    state: CostState
    month_to_date_usd: float | None
    forecast_usd: float | None
    updated_at: datetime | None
    note: CostNote | None


def _why(error: Exception) -> CostNote:
    """`no_permission` for a refusal by AWS, `not_connected` for anything
    else (no credentials, no network, no endpoint)."""
    if isinstance(error, ClientError):
        code = (error.response.get("Error") or {}).get("Code")
        if code in _DENIED:
            return "no_permission"
    return "not_connected"


def _month(today: date) -> tuple[str, str, str]:
    """This month's first day, tomorrow, and next month's first day, as Cost
    Explorer takes them (end dates exclusive)."""
    first = today.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return (
        first.isoformat(),
        (today + timedelta(days=1)).isoformat(),
        following.isoformat(),
    )


def _total(result: dict[str, Any], key: str) -> float:
    return sum(
        float(period["Total"]["UnblendedCost"]["Amount"])
        for period in result.get(key) or []
        if "UnblendedCost" in (period.get("Total") or {})
    )


def read_cost(
    ce: Any, today: date, tag_value: str | None
) -> tuple[float, float | None]:
    """This month's cost so far and its forecast for the whole month, from a
    Cost Explorer client `ce`, filtered on `tag_value` when given. Raises
    whatever the client raises. The forecast is None on the month's last day,
    when Cost Explorer has nothing left to forecast."""
    start, tomorrow, next_month = _month(today)
    filters: dict[str, Any] = (
        {"Filter": {"Tags": {"Key": DEPLOYMENT_TAG_KEY, "Values": [tag_value]}}}
        if tag_value
        else {}
    )
    usage = ce.get_cost_and_usage(
        TimePeriod={"Start": start, "End": tomorrow},
        Granularity="MONTHLY",
        Metrics=["UnblendedCost"],
        **filters,
    )
    spent = round(_total(usage, "ResultsByTime"), 2)
    if tomorrow >= next_month:
        return spent, None
    forecast = ce.get_cost_forecast(
        TimePeriod={"Start": tomorrow, "End": next_month},
        Granularity="MONTHLY",
        Metric="UNBLENDED_COST",
        **filters,
    )
    rest = float((forecast.get("Total") or {}).get("Amount") or 0.0)
    return spent, round(spent + rest, 2)


def _ce_client() -> Any:
    return boto3.client("ce", region_name=CE_REGION)


class CostCache:
    """The latest reading, kept for `CACHE_FOR`. One per process."""

    def __init__(
        self,
        client: Callable[[], Any] = _ce_client,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._now = now
        self._lock = threading.Lock()
        self._kept: tuple[str | None, CostReading] | None = None

    def forget(self) -> None:
        with self._lock:
            self._kept = None

    async def reading(self, tag_value: str | None) -> CostReading:
        now = self._now()
        with self._lock:
            kept = self._kept
        if (
            kept is not None
            and kept[0] == tag_value
            and kept[1].updated_at is not None
            and now - kept[1].updated_at < CACHE_FOR
        ):
            return kept[1]
        reading = await asyncio.to_thread(self._read, tag_value, now)
        with self._lock:
            self._kept = (tag_value, reading)
        return reading

    def _read(self, tag_value: str | None, now: datetime) -> CostReading:
        if not tag_value:
            return CostReading("unavailable", None, None, now, "not_connected")
        try:
            ce = self._client()
        except (NoCredentialsError, NoRegionError, ValueError) as error:
            logger.warning(
                "Cluster cost: no Cost Explorer client (%s).", type(error).__name__
            )
            return CostReading("unavailable", None, None, now, "not_connected")
        try:
            spent, forecast = read_cost(ce, now.date(), tag_value)
            if spent > 0:
                return CostReading("ok", spent, forecast, now, None)
            logger.warning(
                "Cluster cost: nothing is tagged %s=%s yet (is the tag activated "
                "for cost allocation?); showing the account's.",
                DEPLOYMENT_TAG_KEY,
                tag_value,
            )
        except Exception as error:
            logger.warning(
                "Cluster cost: the deployment's tagged cost can't be read (%s); "
                "trying the account's.",
                type(error).__name__,
            )
        try:
            spent, forecast = read_cost(ce, now.date(), None)
            return CostReading("account_wide", spent, forecast, now, "account_wide")
        except Exception as error:
            logger.warning("Cluster cost: unavailable (%s).", type(error).__name__)
            return CostReading("unavailable", None, None, now, _why(error))


_process_cache = CostCache()


def process_cost_cache() -> CostCache:
    return _process_cache
