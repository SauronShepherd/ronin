"""Executable translation subset for Palantir Foundry/AIP Python functions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from studio_core import Node, OperatorRef, Pipeline, WorkflowDefinition, WorkflowId
from studio_core.canonical_json import decode as decode_canonical_json
from studio_core.portability import MigrationObjectReport, MigrationReport
from studio_core.redaction import redact_sensitive_text

FOUNDRY_ADAPTER_VERSION = "ronin-foundry-0.1"
MAX_FOUNDRY_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_FOUNDRY_FUNCTIONS = 10_000
MAX_FOUNDRY_SOURCE_BYTES = 4 * 1024 * 1024
_AIP_EXCLUDED_KINDS = frozenset(
    {"action", "agent", "aip_agent", "aip-agent", "llm", "model", "prompt", "tool"}
)


@dataclass(frozen=True, slots=True)
class FoundryTranslation:
    workflow: WorkflowDefinition
    report: MigrationReport


def _require_identifier(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "\n" in value
        or "\r" in value
        or "\x00" in value
    ):
        raise ValueError(f"{name} must be non-empty, trimmed, and single-line")
    return value


def _parse_export(document: str | bytes) -> Mapping[str, object]:
    try:
        size = len(document.encode("utf-8")) if isinstance(document, str) else len(document)
    except (AttributeError, TypeError, UnicodeEncodeError) as exc:
        raise ValueError("Foundry export must be UTF-8 JSON text or bytes") from exc
    if size > MAX_FOUNDRY_DOCUMENT_BYTES:
        raise ValueError(f"Foundry export exceeds {MAX_FOUNDRY_DOCUMENT_BYTES} bytes")
    try:
        payload: Any = decode_canonical_json(document)
    except (TypeError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Foundry export is not valid canonical JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("Foundry export must be an object")
    return payload


def _unsupported_function_reason(function: Mapping[str, object]) -> str | None:
    kind = function.get("type", function.get("kind"))
    if kind is not None:
        if not isinstance(kind, str) or not kind.strip():
            return "Function kind declaration is invalid"
        if kind.casefold() in _AIP_EXCLUDED_KINDS:
            return "AIP actions, agents, models, prompts and tools are excluded"
    language = function.get("language", function.get("source_language"))
    if language is not None:
        if not isinstance(language, str) or not language.strip():
            return "Function language declaration is invalid"
        if language.casefold() not in {"py", "python", "python3"}:
            return "Only explicitly declared Python functions are portable"
    source = function.get("source")
    if not isinstance(source, str) or not source.strip():
        return "Function has no portable Python source"
    try:
        source_bytes = source.encode("utf-8")
    except UnicodeEncodeError:
        return "Function source is not valid UTF-8"
    if len(source_bytes) > MAX_FOUNDRY_SOURCE_BYTES:
        return f"Function source exceeds {MAX_FOUNDRY_SOURCE_BYTES} bytes"
    if redact_sensitive_text(source) != source:
        return "Function source contains credential material; use destination bindings"
    return None


def translate_python_functions(
    document: str | bytes, *, source_version: str = "unknown"
) -> FoundryTranslation:
    payload = _parse_export(document)
    functions = payload.get("functions")
    if not isinstance(functions, Sequence) or isinstance(functions, (str, bytes)):
        raise ValueError("Foundry export requires a functions array")
    if len(functions) > MAX_FOUNDRY_FUNCTIONS:
        raise ValueError(f"Foundry export contains more than {MAX_FOUNDRY_FUNCTIONS} functions")
    project_id = payload.get("project_id", payload.get("id"))
    project_id = _require_identifier(project_id, "Foundry project_id or id")
    name = _require_identifier(payload.get("name", project_id), "Foundry project name")
    nodes: list[Node] = []
    reports: list[MigrationObjectReport] = []
    normalized_functions: list[tuple[str, Mapping[str, object]]] = []
    seen_ids: set[str] = set()
    for function in functions:
        if not isinstance(function, Mapping) or not isinstance(function.get("id"), str):
            raise ValueError("every Foundry function requires an explicit id")
        function_id = _require_identifier(function["id"], "Foundry function id")
        if function_id in seen_ids:
            raise ValueError(f"Foundry function ids must be unique: {function_id}")
        seen_ids.add(function_id)
        normalized_functions.append((function_id, function))

    for function_id, function in sorted(normalized_functions):
        reason = _unsupported_function_reason(function)
        source = function.get("source")
        if reason is None:
            if not isinstance(source, str):
                raise ValueError("Foundry function source must be a string")
            nodes.append(
                Node.create(
                    operator=OperatorRef("code.python"),
                    instance_key=function_id,
                    params={"source": source},
                )
            )
            reports.append(
                MigrationObjectReport(
                    "function",
                    function_id,
                    "translated",
                    (f"workflow-node:{function_id}",),
                    (
                        "Foundry Python source retained as code.python; runtime dependencies, "
                        "permissions and external bindings require review",
                    ),
                )
            )
        else:
            reports.append(
                MigrationObjectReport(
                    "function",
                    function_id,
                    "unsupported",
                    (),
                    (reason,),
                )
            )
    if not nodes:
        raise ValueError("Foundry export contains no executable Python functions")
    workflow = WorkflowDefinition(
        WorkflowId(f"foundry-project-{project_id}"),
        name,
        Pipeline(tuple(nodes)),
    )
    return FoundryTranslation(
        workflow,
        MigrationReport(
            "palantir-foundry-aip", source_version, FOUNDRY_ADAPTER_VERSION, tuple(reports)
        ),
    )


__all__ = (
    "FOUNDRY_ADAPTER_VERSION",
    "MAX_FOUNDRY_DOCUMENT_BYTES",
    "MAX_FOUNDRY_FUNCTIONS",
    "MAX_FOUNDRY_SOURCE_BYTES",
    "FoundryTranslation",
    "translate_python_functions",
)
