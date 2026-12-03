"""The decision service's own metrics, sent to the OTLP/HTTP collector its logs
go to (`otlp_logs.py`: the same endpoint, headers, timeout and deployment id).

Counters only, kept as delta sums: each export sends what was counted since
the last one, in switch-core's wire shape (`observability/otlp.py`), so a
restart loses one interval rather than resetting a series. Hand-built JSON
over httpx, like the logs.

Every metric and the attributes it may carry are declared in CATALOGUE, so a
typo or an unbounded attribute fails the first time it is recorded rather
than minting series downstream.
"""

import asyncio
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from switch_decision.otlp_logs import (
    OtlpClient,
    OtlpLogSettings,
    OtlpResource,
    OtlpSendError,
    otlp_attributes,
)

logger = logging.getLogger(__name__)

EXPORT_INTERVAL_SECONDS = 15.0
SHUTDOWN_FLUSH_SECONDS = 2.0
# Delta, as switch-core sends its own.
AGGREGATION_TEMPORALITY_DELTA = 1


@dataclass(frozen=True)
class MetricSpec:
    name: str
    unit: str
    description: str
    attributes: frozenset[str]


def _spec(name: str, unit: str, description: str, *attributes: str) -> MetricSpec:
    return MetricSpec(name, unit, description, frozenset(attributes))


CATALOGUE: dict[str, MetricSpec] = {
    spec.name: spec
    for spec in (
        _spec(
            "decision.calls",
            "{call}",
            "Model calls made for decisions, by backend, model and how each "
            "ended: answered, invalid_choice, cancelled (the race or the "
            "deadline stopped it), error, or the failure's error kind.",
            "backend",
            "model",
            "outcome",
        ),
        _spec(
            "decision.fallback",
            "{decision}",
            "Decisions whose backend has a fallback, by outcome: not_needed, "
            "won, lost, primary_failed, failed (both failed) or deadline.",
            "outcome",
        ),
        _spec(
            "decision.deadline_exceeded",
            "{decision}",
            "Decisions stopped by the service's deadline (DECISION_DEADLINE_S).",
        ),
        _spec(
            "decision.backend_errors",
            "{error}",
            "Failed model calls by error kind (throttled apart from "
            "backend_refused), backend and model.",
            "kind",
            "backend",
            "model",
        ),
        _spec(
            "decision.retries",
            "{retry}",
            "Retries the backend's client made, as it reported them (Bedrock).",
            "backend",
            "model",
        ),
        _spec(
            "decision.tokens",
            "{token}",
            "Tokens used by decision calls that answered, by direction (input "
            "or output) and model. Keep-warm calls are not counted.",
            "direction",
            "model",
        ),
        _spec(
            "decision.keepwarm",
            "{call}",
            "Keep-warm calls to the default backend, by outcome: ok, deadline, "
            "error, or the failure's error kind.",
            "outcome",
        ),
    )
}

_Key = tuple[str, tuple[tuple[str, str], ...]]


class MetricRecorder:
    """Sums by metric and attributes since the last `take`."""

    def __init__(self, catalogue: Mapping[str, MetricSpec]) -> None:
        self._catalogue = catalogue
        self._lock = threading.Lock()
        self._sums: dict[_Key, float] = {}

    def add(self, name: str, value: float, **attributes: str) -> None:
        spec = self._catalogue.get(name)
        if spec is None:
            raise ValueError(f"metric {name!r} is not in the catalogue")
        if set(attributes) != spec.attributes:
            raise ValueError(
                f"metric {name!r} takes attributes {sorted(spec.attributes)}, "
                f"got {sorted(attributes)}"
            )
        key = (name, tuple(sorted(attributes.items())))
        with self._lock:
            self._sums[key] = self._sums.get(key, 0.0) + value

    def take(self) -> dict[_Key, float]:
        with self._lock:
            sums, self._sums = self._sums, {}
        return sums


METRICS = MetricRecorder(CATALOGUE)


def build_metrics_payload(
    sums: Mapping[_Key, float],
    catalogue: Mapping[str, MetricSpec],
    resource: OtlpResource,
    start_nanos: int,
    end_nanos: int,
    pod_name: str | None,
) -> dict[str, Any]:
    """One interval's sums as a single OTLP request body. Every point carries
    the pod as `pod_name`, as switch-core's do."""
    extra = {"pod_name": pod_name} if pod_name else {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for (name, attributes), value in sorted(sums.items()):
        by_name.setdefault(name, []).append(
            {
                "attributes": otlp_attributes({**dict(attributes), **extra}),
                "startTimeUnixNano": str(start_nanos),
                "timeUnixNano": str(end_nanos),
                "asDouble": value,
            }
        )
    scope: dict[str, Any] = {"name": resource.service_name}
    if resource.service_version:
        scope["version"] = resource.service_version
    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": otlp_attributes(resource.attributes())},
                "scopeMetrics": [
                    {
                        "scope": scope,
                        "metrics": [
                            {
                                "name": name,
                                "unit": catalogue[name].unit,
                                "description": catalogue[name].description,
                                "sum": {
                                    "dataPoints": points,
                                    "aggregationTemporality": AGGREGATION_TEMPORALITY_DELTA,
                                    "isMonotonic": True,
                                },
                            }
                            for name, points in by_name.items()
                        ],
                    }
                ],
            }
        ]
    }


class MetricExporter:
    """Sends what the recorder counted, every interval. A failed send loses
    that interval, with a warning: no retry, as for logs."""

    def __init__(
        self,
        recorder: MetricRecorder,
        client: OtlpClient,
        resource: OtlpResource,
        pod_name: str | None,
        interval_seconds: float,
    ) -> None:
        self._recorder = recorder
        self._client = client
        self._resource = resource
        self._pod_name = pod_name
        self._interval_seconds = interval_seconds
        self._start_nanos = time.time_ns()

    async def flush_once(self) -> None:
        end_nanos = time.time_ns()
        start_nanos, self._start_nanos = self._start_nanos, end_nanos
        sums = self._recorder.take()
        if not sums:
            return
        payload = build_metrics_payload(
            sums, CATALOGUE, self._resource, start_nanos, end_nanos, self._pod_name
        )
        try:
            await self._client.post("metrics", payload)
        except OtlpSendError as error:
            logger.warning(
                "Metric export failed, dropping %d point(s): %s", len(sums), error
            )

    async def run_forever(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._interval_seconds)
                await self.flush_once()
            except asyncio.CancelledError:
                try:
                    async with asyncio.timeout(SHUTDOWN_FLUSH_SECONDS):
                        await self.flush_once()
                except TimeoutError:
                    logger.warning(
                        "The last metric export did not finish within %gs; "
                        "that interval is lost.",
                        SHUTDOWN_FLUSH_SECONDS,
                    )
                raise
            except Exception:
                logger.exception("Metric export loop raised; continuing.")


class MetricShipping:
    def __init__(self, task: asyncio.Task[None], http_client: httpx.AsyncClient):
        self._task = task
        self._http_client = http_client

    async def aclose(self) -> None:
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        await self._http_client.aclose()


def start_metric_shipping(
    settings: OtlpLogSettings,
    service_name: str,
    service_version: str | None,
    environment: str | None,
    instance_id: str,
    pod_name: str | None,
    interval_seconds: float,
) -> MetricShipping | None:
    """Start the exporter when OTLP_ENDPOINT is set and OTLP_METRICS_ENABLED is
    not false. Call from a running event loop."""
    if not settings.metrics_shipping:
        return None
    resource = OtlpResource(
        service_name=service_name,
        service_version=service_version,
        environment=environment,
        deployment_id=str(settings.deployment_id),
        instance_id=instance_id,
    )
    http_client = httpx.AsyncClient()
    client = OtlpClient(
        base_endpoint=str(settings.endpoint),
        timeout_seconds=settings.timeout_seconds,
        headers=settings.headers,
        client=http_client,
    )
    exporter = MetricExporter(METRICS, client, resource, pod_name, interval_seconds)
    task = asyncio.create_task(exporter.run_forever(), name="otlp-metric-exporter")
    logger.info(
        "Sending metrics to %s every %gs.", client.url_for("metrics"), interval_seconds
    )
    return MetricShipping(task, http_client)
