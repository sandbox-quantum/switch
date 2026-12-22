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
AWS: `unavailable`, `not_connected`. A reading is kept for `CACHE_FOR`: Cost
Explorer is charged per request, and the figures move daily. An `unavailable`
one is kept only `RETRY_UNAVAILABLE_AFTER`, so a throttle, a timeout or a read
before Core's AWS credentials arrive doesn't hide the cost for hours. Each call
has short timeouts and at most 2 attempts: it runs while every admin's view
waits.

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
from botocore.config import Config as BotoConfig  # type: ignore[import-untyped]
from botocore.exceptions import (  # type: ignore[import-untyped]
    ClientError,
    NoCredentialsError,
    NoRegionError,
)

logger = logging.getLogger(__name__)

#: How long a reading is kept before Cost Explorer is asked again.
CACHE_FOR = timedelta(hours=6)
#: How long an `unavailable` reading is kept before Cost Explorer is asked again.
RETRY_UNAVAILABLE_AFTER = timedelta(minutes=5)
#: Cost Explorer calls: connect and read timeouts, and attempts in all.
CE_TIMEOUT_S = 5
CE_MAX_ATTEMPTS = 2
#: How long a page waits for a Cost Explorer read before it's shown without.
WAIT_FOR = timedelta(seconds=3)
#: The tag the deployment's resources carry (its value is per deployment).
DEPLOYMENT_TAG_KEY = "switch:deployment"
#: Cost Explorer's one endpoint.
CE_REGION = "us-east-1"

CostState = Literal["ok", "account_wide", "unavailable"]
#: Why a reading isn't this deployment's own cost, as a code the UI words:
#: Core has no AWS identity (`not_connected`), its identity may not read Cost
#: Explorer (`no_permission`), or the figure is the whole account's
#: (`account_wide`).
#: `loading`: the first read hasn't answered yet (just after Core starts), so
#: nothing is known about the connection either way.
CostNote = Literal["not_connected", "no_permission", "account_wide", "loading"]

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
    return boto3.client(
        "ce",
        region_name=CE_REGION,
        config=BotoConfig(
            connect_timeout=CE_TIMEOUT_S,
            read_timeout=CE_TIMEOUT_S,
            retries={"total_max_attempts": CE_MAX_ATTEMPTS, "mode": "standard"},
        ),
    )


def _kept_for(reading: CostReading) -> timedelta:
    return RETRY_UNAVAILABLE_AFTER if reading.state == "unavailable" else CACHE_FOR


class CostCache:
    """The latest reading, kept for `CACHE_FOR` (`RETRY_UNAVAILABLE_AFTER`
    when unavailable). One per process.

    One read at a time: callers share it, and wait at most `wait_for` for it.
    Past that they're given the last reading (or `unavailable` before the
    first), and the read carries on to be kept for the next caller, so a slow
    Cost Explorer never holds up the page."""

    def __init__(
        self,
        client: Callable[[], Any] = _ce_client,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        wait_for: timedelta = WAIT_FOR,
    ) -> None:
        self._client = client
        self._now = now
        self._wait_for = wait_for
        self._lock = threading.Lock()
        self._kept: tuple[str | None, CostReading] | None = None
        self._refreshing: tuple[str | None, asyncio.Future[CostReading]] | None = None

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
            and now - kept[1].updated_at < _kept_for(kept[1])
        ):
            return kept[1]
        refreshing = self._refreshing
        if refreshing is None or refreshing[0] != tag_value or refreshing[1].done():
            refreshing = (
                tag_value,
                asyncio.ensure_future(self._refresh(tag_value, now)),
            )
            self._refreshing = refreshing
        try:
            return await asyncio.wait_for(
                asyncio.shield(refreshing[1]), self._wait_for.total_seconds()
            )
        except TimeoutError:
            logger.warning(
                "Cluster cost: Cost Explorer hasn't answered in %ss; showing the "
                "last reading meanwhile.",
                self._wait_for.total_seconds(),
            )
            if kept is not None and kept[0] == tag_value:
                return kept[1]
            return CostReading("unavailable", None, None, None, "loading")

    async def _refresh(self, tag_value: str | None, now: datetime) -> CostReading:
        """Held by `_refreshing` until done. Never raises: anything `_read`
        didn't expect is kept as `unavailable`, so the task can't fail with
        nobody waiting on it."""
        try:
            reading = await asyncio.to_thread(self._read, tag_value, now)
        except Exception as error:
            logger.warning("Cluster cost: unavailable (%s).", type(error).__name__)
            reading = CostReading("unavailable", None, None, now, "not_connected")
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
