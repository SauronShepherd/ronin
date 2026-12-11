import pytest

from studio_observability import MetricPoint
from studio_observability.prometheus import prometheus_text
from studio_orchestrator import Instant


def test_prometheus_export_is_sorted_and_escapes_labels() -> None:
    points = (
        MetricPoint(
            "jobs.completed",
            2,
            "count",
            "counter",
            Instant("2026-01-01T00:00:00.000000Z"),
            (("team", 'a"b'),),
        ),
        MetricPoint(
            "jobs.completed", 1, "count", "counter", Instant("2026-01-01T00:00:00.000000Z"), ()
        ),
    )
    assert prometheus_text(points) == 'jobs_completed 1\njobs_completed{team="a\\"b"} 2\n'


def test_prometheus_export_normalizes_label_names_and_rejects_collisions() -> None:
    point = MetricPoint(
        "jobs.completed",
        1,
        "count",
        "gauge",
        Instant("2026-01-01T00:00:00.000000Z"),
        (("1team", "alpha"),),
    )
    assert prometheus_text((point,)) == 'jobs_completed{ronin_1team="alpha"} 1\n'

    colliding = MetricPoint(
        "jobs.completed",
        1,
        "count",
        "gauge",
        Instant("2026-01-01T00:00:00.000000Z"),
        (("team-name", "alpha"), ("team_name", "beta")),
    )
    with pytest.raises(ValueError, match="collide"):
        prometheus_text((colliding,))
