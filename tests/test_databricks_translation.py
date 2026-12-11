from __future__ import annotations

import pytest
from studio_migration import translate_notebook_job


def test_databricks_notebook_job_translates_to_executable_workflow() -> None:
    result = translate_notebook_job(
        '{"job_id":"42","name":"Daily","tasks":[{"task_key":"extract","notebook_task":{"notebook_path":"/Shared/extract","base_parameters":{"limit":"5"}}},{"task_key":"sql","sql_task":{"query_id":"q-1"}}]}',
        source_version="15.4",
    )
    assert result.workflow.name == "Daily"
    assert len(result.workflow.pipeline.nodes) == 1
    assert result.workflow.pipeline.nodes[0].operator.name == "notebook.run"
    assert {item.status for item in result.report.objects} == {"translated", "unsupported"}


def test_databricks_dependencies_become_canonical_dag_edges() -> None:
    result = translate_notebook_job(
        '{"job_id":"7","tasks":[{"task_key":"a","notebook_task":{"notebook_path":"/a"}},{"task_key":"b","depends_on":[{"task_key":"a"}],"notebook_task":{"notebook_path":"/b"}}]}',
    )
    assert len(result.workflow.pipeline.edges) == 1
    assert (
        next(item for item in result.report.objects if item.source_id == "b").status == "translated"
    )


def test_databricks_schedule_is_preserved_as_canonical_schedule() -> None:
    result = translate_notebook_job(
        '{"job_id":"8","schedule":{"cron":"0 5 * * *"},'
        '"tasks":[{"task_key":"a","notebook_task":{"notebook_path":"/a"}}]}',
    )
    assert result.schedule is not None
    assert result.schedule.workflow_id == result.workflow.id


def test_databricks_schedule_preserves_timezone_and_pause_state() -> None:
    result = translate_notebook_job(
        '{"job_id":"9","schedule":{"cron":"0 5 * * *",'
        '"timezone":"Europe/Madrid","pause_status":"PAUSED"},'
        '"tasks":[{"task_key":"a","notebook_task":{"notebook_path":"/a"}}]}',
    )
    assert result.schedule is not None
    assert result.schedule.timezone == "Europe/Madrid"
    assert result.schedule.enabled is False


def test_databricks_retry_policy_is_preserved_in_workflow() -> None:
    result = translate_notebook_job(
        '{"job_id":"10","tasks":[{"task_key":"a","max_retries":2,'
        '"min_retry_interval_millis":1500,"notebook_task":{"notebook_path":"/a"}}]}',
    )
    assert len(result.workflow.task_policies) == 1
    policy = result.workflow.task_policies[0]
    assert policy.retry.max_attempts == 3
    assert policy.retry.delay_seconds == 2


def test_databricks_retry_on_timeout_is_explicitly_partial() -> None:
    result = translate_notebook_job(
        '{"job_id":"10-timeout","tasks":[{"task_key":"a",'
        '"max_retries":1,"retry_on_timeout":true,'
        '"notebook_task":{"notebook_path":"/a"}}]}',
    )
    task_report = next(item for item in result.report.objects if item.source_id == "a")
    assert task_report.status == "partial"


def test_databricks_duplicate_task_keys_fail_closed() -> None:
    with pytest.raises(ValueError, match="task_key values must be unique"):
        translate_notebook_job(
            '{"job_id":"11","tasks":['
            '{"task_key":"a","notebook_task":{"notebook_path":"/a"}},'
            '{"task_key":"a","notebook_task":{"notebook_path":"/other"}}]}',
        )


@pytest.mark.parametrize(
    "parameters",
    [
        '{"password":"hunter2"}',
        '{"limit":5}',
    ],
)
def test_databricks_credential_or_malformed_parameters_are_not_emitted(parameters: str) -> None:
    with pytest.raises(ValueError, match="Databricks notebook task"):
        translate_notebook_job(
            '{"job_id":"12","tasks":[{"task_key":"a",'
            '"notebook_task":{"notebook_path":"/a","base_parameters":'
            + parameters
            + '}}]}',
        )
