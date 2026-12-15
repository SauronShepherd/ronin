import pytest
from studio_observability import MetricPoint, TelemetryEvent, instrument_execution
from studio_orchestrator import Instant


def test_instrumentation_records_success_and_failure() -> None:
    metrics: list[MetricPoint] = []
    events: list[TelemetryEvent] = []
    now = Instant("2026-09-15T00:00:00.000000Z")
    assert (
        instrument_execution(
            "job",
            lambda: 7,
            record_metric=metrics.append,
            record_event=events.append,
            observed_at=now,
        )
        == 7
    )
    assert metrics[0].name == "execution.job.duration_ms"
    with pytest.raises(RuntimeError):
        instrument_execution(
            "job",
            lambda: (_ for _ in ()).throw(RuntimeError("boom")),
            record_metric=metrics.append,
            record_event=events.append,
            observed_at=now,
        )
    assert events[0].name == "execution.job.failed"


def test_instrumentation_keeps_telemetry_best_effort_and_redacts_failure_text() -> None:
    now = Instant("2026-09-15T00:00:00.000000Z")

    def failing_metric(_metric: MetricPoint) -> None:
        raise RuntimeError("collector unavailable")

    assert (
        instrument_execution(
            "job",
            lambda: "result",
            record_metric=failing_metric,
            record_event=lambda _event: None,
            observed_at=now,
        )
        == "result"
    )

    events: list[TelemetryEvent] = []

    def failing_event(_event: TelemetryEvent) -> None:
        raise RuntimeError("event sink unavailable")

    original = RuntimeError("password=secret\n" + ("x" * 2_000))

    def fail_action() -> None:
        raise original

    with pytest.raises(RuntimeError) as captured:
        instrument_execution(
            "job",
            fail_action,
            record_metric=lambda _metric: None,
            record_event=events.append,
            observed_at=now,
        )
    assert captured.value is original
    assert events[0].message.startswith("password=[REDACTED]")
    assert "secret" not in events[0].message
    assert "\n" not in events[0].message
    assert len(events[0].message) <= 1024
    with pytest.raises(RuntimeError) as captured_from_sink:
        instrument_execution(
            "job",
            fail_action,
            record_metric=lambda _metric: None,
            record_event=failing_event,
            observed_at=now,
        )
    assert captured_from_sink.value is original

    with pytest.raises(ValueError, match="256 bytes"):
        instrument_execution(
            "x" * 257,
            lambda: "unreachable",
            record_metric=lambda _metric: None,
            record_event=lambda _event: None,
            observed_at=now,
        )


def test_telemetry_contract_bounds_and_redacts_attributes() -> None:
    point = MetricPoint(
        "jobs.completed",
        1,
        "count",
        "gauge",
        "2026-09-15T00:00:00.000000Z",
        (("api-key", "secret"), ("detail", "token=secret")),
    )
    assert dict(point.attributes) == {
        "api-key": "[REDACTED]",
        "detail": "token=[REDACTED]",
    }
    with pytest.raises(ValueError, match="64-item"):
        MetricPoint(
            "jobs.completed",
            1,
            "count",
            "gauge",
            "2026-09-15T00:00:00.000000Z",
            tuple((f"label-{index}", "value") for index in range(65)),
        )
