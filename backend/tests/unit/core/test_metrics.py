"""Prometheus metrics helpers."""

from __future__ import annotations

from prometheus_client import REGISTRY

from app.core import metrics
from app.domain import CollectorRunStatus, InvestigationStatus


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_collector_run_updates_counters_and_histogram() -> None:
    labels = {"collector": "metrics_test", "status": "success"}
    before_runs = sample("osint_collector_runs_total", **labels)
    before_findings = sample("osint_collector_findings_total", collector="metrics_test")
    before_count = sample("osint_collector_run_duration_seconds_count", collector="metrics_test")

    metrics.observe_collector_run("metrics_test", CollectorRunStatus.SUCCESS, 4, 0.2)

    assert sample("osint_collector_runs_total", **labels) == before_runs + 1
    assert sample("osint_collector_findings_total", collector="metrics_test") == before_findings + 4
    count = sample("osint_collector_run_duration_seconds_count", collector="metrics_test")
    assert count == before_count + 1


def test_retries_and_investigations_are_counted() -> None:
    before_retries = sample("osint_collector_retries_total", collector="metrics_test")
    before_inv = sample("osint_investigations_total", status="completed")

    metrics.observe_retry("metrics_test")
    metrics.observe_investigation(InvestigationStatus.COMPLETED)

    assert sample("osint_collector_retries_total", collector="metrics_test") == before_retries + 1
    assert sample("osint_investigations_total", status="completed") == before_inv + 1
