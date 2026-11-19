"""Prometheus metrics for collector execution (ADR-013).

Labels are bounded sets (collector names, statuses): never target values or other user data.
The `/metrics` endpoint that exposes the default registry arrives in Phase 8.
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

from app.domain.enums import CollectorRunStatus, InvestigationStatus

COLLECTOR_RUNS = Counter(
    "osint_collector_runs_total",
    "Collector executions by final status (one per collector and target).",
    ["collector", "status"],
)
COLLECTOR_RUN_DURATION = Histogram(
    "osint_collector_run_duration_seconds",
    "Wall-clock duration of a collector execution, including retries and rate-limit waits.",
    ["collector"],
    buckets=(0.05, 0.25, 1, 2.5, 5, 10, 30, 60, 120),
)
COLLECTOR_FINDINGS = Counter(
    "osint_collector_findings_total",
    "Findings returned by collectors.",
    ["collector"],
)
COLLECTOR_RETRIES = Counter(
    "osint_collector_retries_total",
    "Retries performed after a transient collector failure.",
    ["collector"],
)
INVESTIGATIONS = Counter(
    "osint_investigations_total",
    "Investigation runs by final status.",
    ["status"],
)


def observe_collector_run(
    collector: str, status: CollectorRunStatus, findings: int, duration_seconds: float
) -> None:
    COLLECTOR_RUNS.labels(collector=collector, status=status.value).inc()
    COLLECTOR_RUN_DURATION.labels(collector=collector).observe(duration_seconds)
    if findings:
        COLLECTOR_FINDINGS.labels(collector=collector).inc(findings)


def observe_retry(collector: str) -> None:
    COLLECTOR_RETRIES.labels(collector=collector).inc()


def observe_investigation(status: InvestigationStatus) -> None:
    INVESTIGATIONS.labels(status=status.value).inc()
