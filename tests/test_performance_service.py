from ronin_plugin_performance.guardrails import PerformanceLimits, sanitize_run
from ronin_plugin_performance.service import analyze_http, analyze_performance


def test_service_returns_analysis_correlation_regression_and_practices():
    current = {
        "run_id": "new",
        "assets": [{"id": "a", "bytes": 1000, "file_count": 200}],
        "stages": [{"id": 1, "duration_ms": 120, "shuffle_write_bytes": 100}],
    }
    result = analyze_performance(
        {"run": current, "baseline": {"run_id": "old", "stages": [{"id": 1, "duration_ms": 100}]}}
    )
    assert result["schema"] == "ronin.performance-run/v1"
    assert result["correlation"]["schema"] == "ronin.performance-correlation/v1"
    assert result["regression"]["has_regressions"] is True
    assert {item["id"] for item in result["best_practices"]} >= {
        "partition-sizing",
        "file-compaction",
    }


def test_http_adapter_requires_object_body():
    result = analyze_http(body={"run_id": "http", "stages": []})
    assert result["run_id"] == "http"


def test_service_allowlists_metadata_and_reports_bounded_partial_evidence():
    sanitized, metadata = sanitize_run(
        {
            "schema": "ronin.performance-run/v1",
            "run_id": "job-token=secret-value",
            "credentials": "password=do-not-copy",
            "stages": [
                {
                    "id": "stage-1",
                    "duration_ms": 10,
                    "tasks": [{"duration_ms": 10}, {"duration_ms": 20}],
                    "debug": "api-key=do-not-copy",
                }
            ],
            "assets": [{"path": "C:\\private\\orders", "file_count": 2}],
            "runtimes": [{"id": "runtime-1", "endpoint": "https://user:pass@example.test"}],
        },
        limits=PerformanceLimits(
            max_stages=1,
            max_tasks_per_stage=1,
            max_assets=1,
            max_runtimes=1,
            max_relationships=1,
            max_text_chars=64,
        ),
    )

    assert len(sanitized["stages"][0]["tasks"]) == 1
    assert metadata["partial"] is True
    assert metadata["redaction"]["dropped_fields"] >= 3
    assert "secret-value" not in str(sanitized)
    assert "do-not-copy" not in str(sanitized)

    report = analyze_performance({"run": sanitized})
    assert report["analysis_metadata"]["redaction"]["mode"] == "allowlist"
