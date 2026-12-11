"""Executable translation subset for Dataiku DSS code recipes."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from studio_core import (
    Edge,
    Node,
    OperatorRef,
    Origin,
    Pipeline,
    Port,
    WorkflowDefinition,
    WorkflowId,
)
from studio_core.portability import MigrationObjectReport, MigrationReport
from studio_core.redaction import redact_sensitive_text


DATAIKU_ADAPTER_VERSION = "ronin-dataiku-0.2"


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


def _parse_references(recipe: Mapping[str, object], name: str) -> tuple[str, ...]:
    if name not in recipe:
        return ()
    raw_values = recipe[name]
    if not isinstance(raw_values, Sequence) or isinstance(raw_values, (str, bytes)):
        raise ValueError(f"Dataiku recipe {name} must be an array")
    references: list[str] = []
    for ordinal, raw_value in enumerate(raw_values):
        if isinstance(raw_value, str):
            reference = raw_value
        elif isinstance(raw_value, Mapping):
            reference = raw_value.get("id", raw_value.get("name"))
        else:
            reference = None
        if not isinstance(reference, str):
            raise ValueError(f"Dataiku recipe {name}[{ordinal}] requires a string reference")
        references.append(_require_text(reference, f"Dataiku recipe {name}[{ordinal}]"))
    if len(references) != len(set(references)):
        raise ValueError(f"Dataiku recipe {name} references must be unique")
    return tuple(sorted(references))


def _contains_credential_material(value: object) -> bool:
    serialized = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return redact_sensitive_text(serialized) != serialized


@dataclass(frozen=True, slots=True)
class _Recipe:
    recipe_id: str
    kind: str
    source: str | None
    dependencies: tuple[str, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    parameters: Mapping[str, object]


def _operator_for(recipe: _Recipe) -> str | None:
    if recipe.kind == "python" and isinstance(recipe.source, str) and recipe.source.strip():
        return "code.python"
    if recipe.kind == "sql" and isinstance(recipe.source, str) and recipe.source.strip():
        return "sql.query"
    return None


@dataclass(frozen=True, slots=True)
class DataikuTranslation:
    workflow: WorkflowDefinition
    report: MigrationReport


def translate_code_recipes(
    document: str | bytes, *, source_version: str = "unknown"
) -> DataikuTranslation:
    try:
        payload: Any = json.loads(document)
    except (TypeError, ValueError) as exc:
        raise ValueError("Dataiku export is not valid JSON") from exc
    if (
        not isinstance(payload, Mapping)
        or not isinstance(payload.get("recipes"), Sequence)
        or isinstance(payload["recipes"], (str, bytes))
    ):
        raise ValueError("Dataiku export requires a recipes array")
    project_id = _require_text(
        payload.get("project_id", payload.get("id")),
        "Dataiku export project_id or id",
    )
    project_name = _require_text(payload.get("name", project_id), "Dataiku export name")
    source_version = _require_text(source_version, "Dataiku source_version")
    recipes: list[_Recipe] = []
    recipe_ids: set[str] = set()
    for raw_recipe in payload["recipes"]:
        if not isinstance(raw_recipe, Mapping):
            raise ValueError("every Dataiku recipe requires an object")
        recipe_id = _require_text(raw_recipe.get("id"), "Dataiku recipe id")
        if recipe_id in recipe_ids:
            raise ValueError(f"Dataiku recipe ids must be unique: {recipe_id}")
        recipe_ids.add(recipe_id)
        kind = _require_text(raw_recipe.get("type", "recipe"), "Dataiku recipe type")
        dependencies = set(_parse_references(raw_recipe, "depends_on"))
        dependencies.update(_parse_references(raw_recipe, "dependencies"))
        if "parameters" in raw_recipe and "params" in raw_recipe:
            raise ValueError(f"Dataiku recipe {recipe_id} must use one parameter field")
        parameters = raw_recipe.get("parameters", raw_recipe.get("params", {}))
        if not isinstance(parameters, Mapping):
            raise ValueError(f"Dataiku recipe {recipe_id} parameters must be an object")
        source = raw_recipe.get("source")
        if source is not None and not isinstance(source, str):
            raise ValueError(f"Dataiku recipe {recipe_id} source must be a string")
        recipes.append(
            _Recipe(
                recipe_id,
                kind,
                source,
                tuple(sorted(dependencies)),
                _parse_references(raw_recipe, "inputs"),
                _parse_references(raw_recipe, "outputs"),
                dict(parameters),
            )
        )

    recipe_by_id = {recipe.recipe_id: recipe for recipe in recipes}
    executable_ids = {
        recipe.recipe_id for recipe in recipes if _operator_for(recipe) is not None
    }
    output_producers: dict[str, str] = {}
    for recipe in recipes:
        for output in recipe.outputs:
            previous = output_producers.get(output)
            if previous is not None and previous != recipe.recipe_id:
                raise ValueError(
                    f"Dataiku output dataset {output} has multiple recipe producers"
                )
            output_producers[output] = recipe.recipe_id

    dependency_map: dict[str, tuple[str, ...]] = {}
    for recipe in recipes:
        dependencies = set(recipe.dependencies)
        dependencies.update(
            producer
            for input_name in recipe.inputs
            if (producer := output_producers.get(input_name)) is not None
        )
        for dependency in dependencies:
            if dependency not in recipe_by_id:
                raise ValueError(
                    f"Dataiku recipe {recipe.recipe_id} references unknown dependency {dependency}"
                )
            if dependency not in executable_ids:
                raise ValueError(
                    f"Dataiku recipe {recipe.recipe_id} depends on non-executable "
                    f"recipe {dependency}"
                )
        dependency_map[recipe.recipe_id] = tuple(sorted(dependencies))

    topology_declared = any(
        recipe.dependencies or recipe.inputs or recipe.outputs for recipe in recipes
    )
    nodes: list[Node] = []
    node_by_recipe: dict[str, Node] = {}
    reports: list[MigrationObjectReport] = []
    for recipe in recipes:
        operator = _operator_for(recipe)
        if operator is None:
            if recipe.kind in {"python", "sql"}:
                note = f"Dataiku {recipe.kind} recipe requires a non-empty source string"
            else:
                note = "Only explicit Python and SQL recipe sources are executable in this subset"
            reports.append(
                MigrationObjectReport(
                    recipe.kind,
                    recipe.recipe_id,
                    "unsupported",
                    (),
                    (note,),
                )
            )
            continue
        if _contains_credential_material(
            {
                "source": recipe.source,
                "parameters": recipe.parameters,
                "inputs": recipe.inputs,
                "outputs": recipe.outputs,
            }
        ):
            raise ValueError(
                f"Dataiku recipe {recipe.recipe_id} contains credential material; "
                "replace it with secret references"
            )
        params: dict[str, object] = {"source": recipe.source}
        if recipe.parameters:
            params["parameters"] = recipe.parameters
        if recipe.inputs:
            params["inputs"] = list(recipe.inputs)
        if recipe.outputs:
            params["outputs"] = list(recipe.outputs)
        dependency_ids = dependency_map[recipe.recipe_id]
        inputs = tuple(Port(f"in-{ordinal}") for ordinal in range(len(dependency_ids)))
        outputs = (Port("out"),) if topology_declared else ()
        node = Node.create(
            operator=OperatorRef(operator),
            instance_key=recipe.recipe_id,
            params=params,
            inputs=inputs,
            outputs=outputs,
            origin=Origin("imported", f"dataiku:recipe:{recipe.recipe_id}"),
        )
        nodes.append(node)
        node_by_recipe[recipe.recipe_id] = node
        reports.append(
            MigrationObjectReport(
                recipe.kind,
                recipe.recipe_id,
                "translated",
                (f"workflow-node:{recipe.recipe_id}",),
                (f"Dataiku {recipe.kind} recipe translated to {operator}",),
            )
        )
    if not nodes:
        raise ValueError("Dataiku export contains no executable code recipes")
    edges = [
        Edge(
            node_by_recipe[dependency].id,
            "out",
            node_by_recipe[recipe_id].id,
            f"in-{ordinal}",
        )
        for recipe_id, dependencies in dependency_map.items()
        if recipe_id in node_by_recipe
        for ordinal, dependency in enumerate(dependencies)
    ]
    workflow = WorkflowDefinition(
        WorkflowId(f"dataiku-project-{project_id}"),
        project_name,
        Pipeline(tuple(nodes), tuple(edges)),
    )
    return DataikuTranslation(
        workflow,
        MigrationReport("dataiku-dss", source_version, DATAIKU_ADAPTER_VERSION, tuple(reports)),
    )


__all__ = ("DATAIKU_ADAPTER_VERSION", "DataikuTranslation", "translate_code_recipes")
