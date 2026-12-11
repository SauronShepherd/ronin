"""Executable translation subset for Microsoft Fabric notebook items."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from studio_core import Node, OperatorRef, Pipeline, WorkflowDefinition, WorkflowId
from studio_core.portability import MigrationObjectReport, MigrationReport


@dataclass(frozen=True, slots=True)
class FabricTranslation:
    workflow: WorkflowDefinition
    report: MigrationReport


_SECRET_PARAMETER_TOKENS = frozenset(
    {"credential", "credentials", "password", "passwd", "secret", "token"}
)
_SECRET_PARAMETER_COMBINATIONS = frozenset(
    {
        "accesskey",
        "apikey",
        "clientsecret",
        "connectionstring",
        "privatekey",
        "sharedaccesssignature",
    }
)
_CREDENTIAL_VALUE_MARKERS = (
    "password=",
    "passwd=",
    "secret=",
    "client_secret=",
    "access_key=",
    "account_key=",
    "accountkey=",
    "sharedaccesssignature=",
    "?sig=",
    "&sig=",
)


def _require_text(value: object, name: str) -> str:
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


def _safe_notebook_path(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "\\" in value
        or "\n" in value
        or "\r" in value
        or "\x00" in value
        or _contains_credential_material(value)
    ):
        return None
    components = value[1:].split("/") if value.startswith("/") else value.split("/")
    if not components or any(component in {"", ".", ".."} for component in components):
        return None
    return value


def _parameter_key_tokens(key: str) -> tuple[str, ...]:
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).casefold()
    return tuple(part for part in re.split(r"[^a-z0-9]+", separated) if part)


def _looks_like_secret_key(key: str) -> bool:
    tokens = _parameter_key_tokens(key)
    compact = "".join(tokens)
    return bool(_SECRET_PARAMETER_TOKENS.intersection(tokens)) or (
        compact in _SECRET_PARAMETER_COMBINATIONS
    )


def _contains_credential_material(value: object) -> bool:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str) or _looks_like_secret_key(key):
                return True
            if _contains_credential_material(child):
                return True
        return False
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_contains_credential_material(child) for child in value)
    if isinstance(value, str):
        folded = value.casefold()
        return (
            folded.startswith("bearer ")
            or folded.startswith("basic ")
            or "-----begin " in folded
            or any(marker in folded for marker in _CREDENTIAL_VALUE_MARKERS)
        )
    return False


def _notebook_parameters(
    item: Mapping[str, object],
) -> tuple[dict[str, object] | None, str | None]:
    parameters = item.get("parameters", {})
    if not isinstance(parameters, Mapping) or not all(
        isinstance(key, str) for key in parameters
    ):
        return None, "Fabric notebook parameters must be an object with string keys"
    if _contains_credential_material(parameters):
        return None, (
            "Fabric notebook parameters contain credential material; "
            "manual binding is required"
        )
    return dict(parameters), None


def translate_notebook_items(
    document: str | bytes, *, source_version: str = "unknown"
) -> FabricTranslation:
    try:
        payload: Any = json.loads(document)
    except (TypeError, ValueError) as exc:
        raise ValueError("Fabric export is not valid JSON") from exc
    if (
        not isinstance(payload, Mapping)
        or not isinstance(payload.get("items"), Sequence)
        or isinstance(payload["items"], (str, bytes))
    ):
        raise ValueError("Fabric export requires an items array")
    project_id = _require_text(
        payload.get("project_id", payload.get("id")),
        "Fabric export project_id or id",
    )
    name = _require_text(payload.get("name", project_id), "Fabric export name")
    nodes: list[Node] = []
    reports: list[MigrationObjectReport] = []
    for item in payload["items"]:
        if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
            raise ValueError("every Fabric item requires an explicit id")
        item_id = _require_text(item["id"], "Fabric item id")
        kind = _require_text(item.get("type", "unknown"), "Fabric item type")
        if kind == "notebook":
            path = _safe_notebook_path(item.get("path"))
            if path is None:
                reports.append(
                    MigrationObjectReport(
                        kind,
                        item_id,
                        "unsupported",
                        (),
                        ("Fabric notebook item requires a safe, non-empty path",),
                    )
                )
                continue
            parameters, parameter_error = _notebook_parameters(item)
            if parameter_error is not None:
                reports.append(
                    MigrationObjectReport(kind, item_id, "unsupported", (), (parameter_error,))
                )
                continue
            nodes.append(
                Node.create(
                    operator=OperatorRef("notebook.run"),
                    instance_key=item_id,
                    params={"target": path, "parameters": parameters},
                )
            )
            reports.append(
                MigrationObjectReport(
                    "notebook",
                    item_id,
                    "translated",
                    (f"workflow-node:{item_id}",),
                    ("Fabric notebook item translated to Ronin notebook.run",),
                )
            )
        else:
            reports.append(
                MigrationObjectReport(
                    kind,
                    item_id,
                    "unsupported",
                    (),
                    ("Only Fabric notebook items with a path are executable in this subset",),
                )
            )
    if not nodes:
        raise ValueError("Fabric export contains no executable notebook items")
    workflow = WorkflowDefinition(
        WorkflowId(f"fabric-project-{project_id}"),
        name,
        Pipeline(tuple(nodes)),
    )
    return FabricTranslation(
        workflow,
        MigrationReport("microsoft-fabric", source_version, "ronin-fabric-0.1", tuple(reports)),
    )


__all__ = ("FabricTranslation", "translate_notebook_items")
