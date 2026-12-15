"""Executable translation subset for Databricks notebook Jobs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from studio_core import (
    Edge,
    Node,
    OperatorRef,
    Pipeline,
    Port,
    RetryPolicy,
    Schedule,
    ScheduleId,
    TaskPolicy,
    WorkflowDefinition,
    WorkflowId,
)
from studio_core.portability import MigrationObjectReport, MigrationReport
from studio_core.redaction import redact_sensitive_text


@dataclass(frozen=True, slots=True)
class DatabricksTranslation:
    workflow: WorkflowDefinition
    report: MigrationReport
    schedule: Schedule | None = None


_SENSITIVE_PARAMETER_MARKERS = (
    "api_key",
    "apikey",
    "credential",
    "password",
    "passwd",
    "private_key",
    "secret",
    "token",
)


def _require_text(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(character in value for character in ("\x00", "\n", "\r"))
    ):
        raise ValueError(f"{name} must be non-empty, trimmed, and single-line")
    return value


def _parameter_name_is_sensitive(name: str) -> bool:
    folded = name.casefold().replace("-", "_").replace(".", "_")
    return any(marker in folded for marker in _SENSITIVE_PARAMETER_MARKERS)


def _notebook_parameters(notebook: Mapping[str, object], task_key: str) -> dict[str, str]:
    raw_parameters = notebook.get("base_parameters", {})
    if not isinstance(raw_parameters, Mapping):
        raise ValueError(f"Databricks notebook task {task_key} base_parameters must be an object")
    parameters: dict[str, str] = {}
    for raw_name, raw_value in raw_parameters.items():
        name = _require_text(raw_name, f"Databricks notebook task {task_key} parameter name")
        if not isinstance(raw_value, str):
            raise ValueError(
                f"Databricks notebook task {task_key} parameter {name} must be a string"
            )
        if _parameter_name_is_sensitive(name) or redact_sensitive_text(raw_value) != raw_value:
            raise ValueError(
                f"Databricks notebook task {task_key} contains credential material in "
                f"parameter {name}"
            )
        parameters[name] = raw_value
    return parameters


def _task_policy(task: Mapping[str, object], node: Node, task_key: str) -> TaskPolicy | None:
    raw_retries = task.get("max_retries")
    raw_interval = task.get("min_retry_interval_millis")
    if raw_retries is None and raw_interval is None:
        return None
    if raw_retries is None:
        raw_retries = 0
    if raw_interval is None:
        raw_interval = 0
    if not isinstance(raw_retries, int) or isinstance(raw_retries, bool) or raw_retries < 0:
        raise ValueError(f"Databricks task {task_key} max_retries must be a non-negative integer")
    if not isinstance(raw_interval, int) or isinstance(raw_interval, bool) or raw_interval < 0:
        raise ValueError(
            f"Databricks task {task_key} min_retry_interval_millis must be a non-negative integer"
        )
    delay_seconds = (raw_interval + 999) // 1000
    return TaskPolicy(
        node.id,
        RetryPolicy(max_attempts=raw_retries + 1, delay_seconds=delay_seconds),
    )


def _schedule(
    payload: Mapping[str, object], workflow: WorkflowDefinition, job_id: str
) -> Schedule | None:
    schedule_value = payload.get("schedule")
    if schedule_value is None:
        return None
    if not isinstance(schedule_value, Mapping):
        raise ValueError("Databricks schedule must be an object")
    cron = _require_text(schedule_value.get("cron"), "Databricks schedule cron")
    if len(cron.split()) != 5:
        raise ValueError("Databricks schedule cron must contain exactly five fields")
    timezone = _require_text(schedule_value.get("timezone", "UTC"), "Databricks schedule timezone")
    pause_status = schedule_value.get("pause_status")
    enabled_value = schedule_value.get("enabled", True)
    if not isinstance(enabled_value, bool):
        raise ValueError("Databricks schedule enabled must be boolean")
    if pause_status is not None:
        if not isinstance(pause_status, str) or pause_status not in {"PAUSED", "UNPAUSED"}:
            raise ValueError("Databricks schedule pause_status must be PAUSED or UNPAUSED")
        paused_enabled = pause_status == "UNPAUSED"
        if "enabled" in schedule_value and enabled_value != paused_enabled:
            raise ValueError("Databricks schedule enabled conflicts with pause_status")
        enabled_value = paused_enabled
    return Schedule(
        ScheduleId(f"databricks-schedule-{job_id}"),
        workflow.id,
        cron,
        timezone,
        enabled_value,
    )


def translate_notebook_job(
    document: str | bytes, *, source_version: str = "unknown"
) -> DatabricksTranslation:
    try:
        payload: Any = json.loads(document)
    except (TypeError, ValueError) as exc:
        raise ValueError("Databricks Job is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("Databricks Job must be an object")
    job_id = payload.get("job_id", payload.get("id"))
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("Databricks Job requires an explicit string job_id or id")
    job_id = _require_text(job_id, "Databricks job id")
    name = _require_text(payload.get("name", job_id), "Databricks job name")
    tasks = payload.get("tasks")
    if not isinstance(tasks, Sequence) or isinstance(tasks, (str, bytes)) or not tasks:
        raise ValueError("Databricks Job requires a non-empty tasks array")
    nodes: list[Node] = []
    node_by_task: dict[str, Node] = {}
    dependency_keys: dict[str, tuple[str, ...]] = {}
    seen_task_keys: set[str] = set()
    task_policies: list[TaskPolicy] = []
    reports: list[MigrationObjectReport] = []
    for task in tasks:
        if not isinstance(task, Mapping) or not isinstance(task.get("task_key"), str):
            raise ValueError("every Databricks task requires task_key")
        task_key = _require_text(task["task_key"], "Databricks task_key")
        if task_key in seen_task_keys:
            raise ValueError(f"Databricks task_key values must be unique: {task_key}")
        seen_task_keys.add(task_key)
        dependencies = task.get("depends_on", ())
        if not isinstance(dependencies, Sequence) or isinstance(dependencies, (str, bytes)):
            raise ValueError("Databricks task depends_on must be an array")
        dependency_names: list[str] = []
        dependency_name_set: set[str] = set()
        for dependency in dependencies:
            if not isinstance(dependency, Mapping) or not isinstance(
                dependency.get("task_key"), str
            ):
                raise ValueError("Databricks dependency requires task_key")
            dependency_key = _require_text(dependency["task_key"], "Databricks dependency task_key")
            if dependency_key == task_key:
                raise ValueError(f"Databricks task {task_key} cannot depend on itself")
            if dependency_key in dependency_name_set:
                raise ValueError(
                    f"Databricks task {task_key} contains duplicate dependency {dependency_key}"
                )
            dependency_names.append(dependency_key)
            dependency_name_set.add(dependency_key)
        notebook = task.get("notebook_task")
        if isinstance(notebook, Mapping) and isinstance(notebook.get("notebook_path"), str):
            notebook_path = _require_text(
                notebook["notebook_path"], f"Databricks task {task_key} notebook_path"
            )
            node = Node.create(
                operator=OperatorRef("notebook.run"),
                instance_key=task_key,
                params={
                    "target": notebook_path,
                    "parameters": _notebook_parameters(notebook, task_key),
                },
                inputs=(Port("in"),) if dependency_names else (),
                outputs=(Port("out"),),
            )
            nodes.append(node)
            node_by_task[task_key] = node
            dependency_keys[task_key] = tuple(dependency_names)
            policy = _task_policy(task, node, task_key)
            if policy is not None:
                task_policies.append(policy)
            task_status: Literal[
                "exact", "translated", "partial", "passthrough", "unsupported", "manual_decision"
            ] = "translated"
            task_notes = ["Databricks notebook task translated to Ronin notebook.run"]
            retry_on_timeout = task.get("retry_on_timeout")
            if retry_on_timeout is not None and not isinstance(retry_on_timeout, bool):
                raise ValueError(f"Databricks task {task_key} retry_on_timeout must be boolean")
            if retry_on_timeout:
                task_status = "partial"
                task_notes.append(
                    "Databricks retry_on_timeout is not modeled by the Ronin retry policy"
                )
            if policy is not None:
                task_notes.append("Databricks retry policy mapped to Ronin task policy")
            reports.append(
                MigrationObjectReport(
                    "notebook_task",
                    task_key,
                    task_status,
                    (f"workflow-node:{task_key}",),
                    tuple(task_notes),
                )
            )
        else:
            reports.append(
                MigrationObjectReport(
                    "task",
                    task_key,
                    "unsupported",
                    (),
                    ("Only notebook_task is executable in this translation subset",),
                )
            )
    if not nodes:
        raise ValueError("Databricks Job contains no executable notebook tasks")
    edges: list[Edge] = []
    for task_key, dependencies_for_task in dependency_keys.items():
        target = node_by_task[task_key]
        for dependency_key in dependencies_for_task:
            source = node_by_task.get(dependency_key)
            if source is None:
                raise ValueError("Databricks dependency references a non-executable task")
            edges.append(Edge(source.id, "out", target.id, "in"))
    workflow = WorkflowDefinition(
        WorkflowId(f"databricks-job-{job_id}"),
        name,
        Pipeline(tuple(nodes), tuple(edges)),
        tuple(task_policies),
    )
    reports.append(
        MigrationObjectReport(
            "job",
            job_id,
            "translated",
            (str(workflow.id),),
            (
                "Job translated with notebook-task subset; schedules and "
                "unsupported tasks require review",
            ),
        )
    )
    schedule = _schedule(payload, workflow, job_id)
    return DatabricksTranslation(
        workflow,
        MigrationReport("databricks", source_version, "ronin-databricks-0.1", tuple(reports)),
        schedule,
    )


__all__ = ("DatabricksTranslation", "translate_notebook_job")
