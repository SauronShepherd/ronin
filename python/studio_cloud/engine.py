"""Provider-neutral cloud topology model and deterministic local emulator.

The engine deliberately has no SDK dependencies. Provider adapters can implement
the same resource types later, while Terraform and the visual editor consume the
stable topology contract.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, RLock
from typing import Any

CATALOG: dict[str, dict[str, Any]] = {
    "aws.s3.bucket": {
        "label": "S3 bucket",
        "category": "storage",
        "terraform": "aws_s3_bucket",
        "properties": {"bucket": "string", "force_destroy": "boolean"},
        "backends": ["in-memory", "floci", "localstack"],
    },
    "aws.lambda.function": {
        "label": "Lambda function",
        "category": "compute",
        "terraform": "aws_lambda_function",
        "properties": {
            "function_name": "string",
            "runtime": "string",
            "handler": "string",
            "filename": "string",
        },
        "backends": ["in-memory", "floci", "localstack"],
    },
    "aws.sqs.queue": {
        "label": "SQS queue",
        "category": "messaging",
        "terraform": "aws_sqs_queue",
        "properties": {"name": "string", "fifo_queue": "boolean"},
        "backends": ["in-memory", "floci", "localstack"],
    },
    "aws.dynamodb.table": {
        "label": "DynamoDB table",
        "category": "database",
        "terraform": "aws_dynamodb_table",
        "properties": {"name": "string", "hash_key": "string", "billing_mode": "string"},
        "backends": ["in-memory", "floci", "localstack"],
    },
}

MAX_TOPOLOGY_RESOURCES = 256
MAX_TOPOLOGY_EDGES = 4096
MAX_RESOURCE_PROPERTIES = 64
MAX_IDENTIFIER_LENGTH = 128
MAX_PROPERTY_STRING_LENGTH = 4096
MAX_HCL_LENGTH = 1_048_576
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_SAFE_PROPERTY_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Cloud Studio deliberately exports a closed scalar subset.  In particular,
# interpolation, quotes, braces, comments, escapes and control characters are
# not part of that subset and must be rejected before Terraform sees the file.
_SAFE_HCL_STRING = re.compile(r"[A-Za-z0-9 ._:/=@,+-]*")


def validate_workspace(workspace: object) -> str:
    """Validate the external workspace identity before it reaches a path or URL."""

    if not isinstance(workspace, str) or not workspace or workspace != workspace.strip():
        raise ValueError("workspace must be a non-empty trimmed string")
    if len(workspace) > MAX_IDENTIFIER_LENGTH * 2:
        raise ValueError("workspace exceeds the maximum length")
    if workspace in {".", ".."} or any(
        ord(char) < 32 or char in '<>:"/\\|?*' for char in workspace
    ):
        raise ValueError("workspace contains unsafe characters")
    return workspace


@dataclass(frozen=True, slots=True)
class CloudResource:
    id: str
    type: str
    name: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CloudTopology:
    resources: tuple[CloudResource, ...] = ()
    edges: tuple[tuple[str, str], ...] = ()

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not isinstance(self.resources, (tuple, list)):
            return ["topology resources must be a sequence"]
        if not isinstance(self.edges, (tuple, list)):
            return ["topology edges must be a sequence"]
        if len(self.resources) > MAX_TOPOLOGY_RESOURCES:
            errors.append(f"topology exceeds resource limit ({MAX_TOPOLOGY_RESOURCES})")
        if len(self.edges) > MAX_TOPOLOGY_EDGES:
            errors.append(f"topology exceeds edge limit ({MAX_TOPOLOGY_EDGES})")
        ids = {
            item.id
            for item in self.resources
            if isinstance(item, CloudResource) and isinstance(item.id, str)
        }
        if len(ids) != len(self.resources):
            errors.append("resource ids must be unique")
        addresses: set[tuple[str, str]] = set()
        for resource in self.resources:
            if not isinstance(resource, CloudResource):
                errors.append("topology resources must be CloudResource values")
                continue
            if not isinstance(resource.type, str) or resource.type not in CATALOG:
                errors.append(f"unsupported resource type: {resource.type}")
            if not isinstance(resource.id, str) or not isinstance(resource.name, str):
                errors.append("resource id and name must be strings")
                continue
            if not resource.id or not resource.name:
                errors.append("resource id and name are required")
            if (
                len(resource.id) > MAX_IDENTIFIER_LENGTH
                or len(resource.name) > MAX_IDENTIFIER_LENGTH
            ):
                errors.append(
                    f"resource identifiers exceed {MAX_IDENTIFIER_LENGTH} characters: {resource.id}"
                )
            if not _SAFE_IDENTIFIER.fullmatch(resource.id):
                errors.append(f"resource id is not a safe Terraform identifier: {resource.id}")
            if not _SAFE_IDENTIFIER.fullmatch(resource.name):
                errors.append(f"resource name is not a safe Terraform identifier: {resource.name}")
            if isinstance(resource.type, str):
                address = (resource.type, resource.name)
                if resource.type in CATALOG and address in addresses:
                    errors.append(
                        f"duplicate Terraform resource address: {resource.type}.{resource.name}"
                    )
                addresses.add(address)
            if not isinstance(resource.properties, dict):
                errors.append(f"resource properties must be an object: {resource.id}")
                continue
            if len(resource.properties) > MAX_RESOURCE_PROPERTIES:
                errors.append(
                    f"resource properties exceed limit ({MAX_RESOURCE_PROPERTIES}): {resource.id}"
                )
            schema = CATALOG.get(resource.type, {}).get("properties", {})
            for key, value in resource.properties.items():
                if not isinstance(key, str) or not _SAFE_PROPERTY_KEY.fullmatch(key):
                    errors.append(f"property key is not safe for Terraform: {key}")
                    continue
                expected = schema.get(key)
                if expected is None:
                    errors.append(f"unsupported property {key} on {resource.id}")
                    continue
                if not isinstance(value, (str, bool, int, float)):
                    errors.append(f"resource properties must be scalar: {resource.id}")
                    continue
                if isinstance(value, float) and not math.isfinite(value):
                    errors.append(f"property {key} on {resource.id} must be finite")
                    continue
                if expected == "string" and not isinstance(value, str):
                    errors.append(f"property {key} on {resource.id} must be a string")
                if expected == "boolean" and not isinstance(value, bool):
                    errors.append(f"property {key} on {resource.id} must be boolean")
                if isinstance(value, str) and not _SAFE_HCL_STRING.fullmatch(value):
                    errors.append(f"property {key} on {resource.id} contains unsafe HCL characters")
                if isinstance(value, str) and len(value) > MAX_PROPERTY_STRING_LENGTH:
                    errors.append(
                        f"property {key} on {resource.id} exceeds "
                        f"{MAX_PROPERTY_STRING_LENGTH} characters"
                    )
        edge_set: set[tuple[str, str]] = set()
        for edge in self.edges:
            if (
                not isinstance(edge, (tuple, list))
                or len(edge) != 2
                or not all(isinstance(value, str) for value in edge)
            ):
                errors.append("edges must be pairs of resource id strings")
                continue
            source, target = edge
            if source not in ids or target not in ids:
                errors.append(f"edge references an unknown resource: {source}->{target}")
            normalized_edge = (source, target)
            if normalized_edge in edge_set:
                errors.append(f"duplicate edge: {source}->{target}")
            edge_set.add(normalized_edge)
        return errors


class CloudEmulator:
    """Small stateful emulator suitable for local tests and Terraform acceptance."""

    def __init__(self) -> None:
        self._state: dict[str, dict[str, Any]] = {}
        self._edges: tuple[tuple[str, str], ...] = ()
        self._lock = RLock()

    def apply(self, topology: CloudTopology) -> dict[str, Any]:
        errors = topology.validate()
        if errors:
            raise ValueError("invalid topology: " + "; ".join(errors))
        with self._lock:
            self._state = {
                r.id: {"id": r.id, "type": r.type, "name": r.name, **r.properties}
                for r in sorted(topology.resources, key=lambda item: item.id)
            }
            self._edges = tuple(sorted(topology.edges))
            return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "resources": [dict(self._state[key]) for key in sorted(self._state)],
                "edges": [list(edge) for edge in sorted(self._edges)],
            }

    def plan(self, topology: CloudTopology) -> dict[str, Any]:
        errors = topology.validate()
        if errors:
            return {"valid": False, "errors": errors, "create": [], "destroy": [], "update": []}
        with self._lock:
            desired_state = {
                resource.id: {
                    "id": resource.id,
                    "type": resource.type,
                    "name": resource.name,
                    **resource.properties,
                }
                for resource in topology.resources
            }
            desired = set(desired_state)
            current = set(self._state)
            return {
                "valid": True,
                "errors": [],
                "create": sorted(desired - current),
                "destroy": sorted(current - desired),
                "update": sorted(
                    resource_id
                    for resource_id in desired & current
                    if self._state[resource_id] != desired_state[resource_id]
                ),
                "edges_changed": tuple(sorted(self._edges)) != tuple(sorted(topology.edges)),
            }

    def refresh(self) -> dict[str, Any]:
        return self.snapshot()

    def destroy(self) -> dict[str, Any]:
        with self._lock:
            removed = sorted(self._state)
            self._state.clear()
            self._edges = ()
            return {"destroyed": removed, **self.snapshot()}

    def import_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(snapshot, dict):
            raise ValueError("snapshot must be a JSON object")
        resources = snapshot.get("resources", [])
        if not isinstance(resources, list):
            raise ValueError("snapshot.resources must be a list")
        edges = snapshot.get("edges", [])
        if not isinstance(edges, list) or any(
            not isinstance(edge, list)
            or len(edge) != 2
            or not all(isinstance(value, str) for value in edge)
            for edge in edges
        ):
            raise ValueError("snapshot.edges must be a list of string pairs")
        restored: list[CloudResource] = []
        for item in resources:
            if not isinstance(item, dict):
                raise ValueError("snapshot resources must be objects")
            required = {"id", "type", "name"}
            if not required.issubset(item):
                raise ValueError("snapshot resource is missing id, type, or name")
            if not all(isinstance(item[key], str) for key in required):
                raise ValueError("snapshot resource id, type, and name must be strings")
            properties = item.get("properties")
            if "properties" not in item:
                properties = {
                    key: value for key, value in item.items() if key not in {"id", "type", "name"}
                }
            if not isinstance(properties, dict):
                raise ValueError("snapshot resource properties must be an object")
            restored.append(
                CloudResource(
                    id=item["id"],
                    type=item["type"],
                    name=item["name"],
                    properties=dict(properties),
                )
            )
        topology = CloudTopology(tuple(restored), tuple((edge[0], edge[1]) for edge in edges))
        errors = topology.validate()
        if errors:
            raise ValueError("invalid snapshot: " + "; ".join(errors))
        with self._lock:
            self._state = {
                resource.id: {
                    "id": resource.id,
                    "type": resource.type,
                    "name": resource.name,
                    **resource.properties,
                }
                for resource in sorted(restored, key=lambda item: item.id)
            }
            self._edges = tuple(sorted(topology.edges))
            return self.snapshot()


def export_terraform(topology: CloudTopology) -> str:
    errors = topology.validate()
    if errors:
        raise ValueError("invalid topology: " + "; ".join(errors))
    blocks: list[str] = []
    for resource in sorted(topology.resources, key=lambda item: (item.type, item.name, item.id)):
        tf_type = CATALOG[resource.type]["terraform"]
        properties = dict(resource.properties)
        if resource.type == "aws.s3.bucket":
            properties.setdefault("bucket", resource.name)
        elif resource.type == "aws.sqs.queue":
            properties.setdefault("name", resource.name)
        lines = [f"resource {_render_hcl_string(tf_type)} {_render_hcl_string(resource.name)} {{"]
        property_width = max((len(key) for key in properties), default=0)
        for key, value in sorted(properties.items()):
            rendered = _render_hcl_string(value) if isinstance(value, str) else json.dumps(value)
            lines.append(f"  {key.ljust(property_width)} = {rendered}")
        lines.append("}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def _render_hcl_string(value: str) -> str:
    if not _SAFE_HCL_STRING.fullmatch(value):
        raise ValueError("string contains characters outside the Cloud Studio HCL subset")
    return json.dumps(value, ensure_ascii=True)


def import_terraform(hcl: str) -> CloudTopology:
    """Import the safe, scalar resource subset emitted by Cloud Studio.

    This parser intentionally rejects interpolation, nested blocks, expressions,
    and unknown resource types. It never evaluates HCL or executes Terraform.
    """
    if not isinstance(hcl, str) or len(hcl.encode("utf-8")) > MAX_HCL_LENGTH:
        raise ValueError(f"HCL input must be a string of at most {MAX_HCL_LENGTH} bytes")
    resources: list[CloudResource] = []
    block_pattern = re.compile(
        r'resource\s+"(?P<type>[A-Za-z0-9_.-]+)"\s+'
        r'"(?P<name>[A-Za-z0-9][A-Za-z0-9_-]*)"\s*\{(?P<body>.*?)\}',
        re.DOTALL,
    )
    cursor = 0
    while True:
        while cursor < len(hcl) and hcl[cursor].isspace():
            cursor += 1
        if cursor == len(hcl):
            break
        match = block_pattern.match(hcl, cursor)
        if match is None:
            raise ValueError("only Cloud Studio resource blocks are supported")
        terraform_type = match.group("type")
        catalog_entry = next(
            (key for key, value in CATALOG.items() if value["terraform"] == terraform_type), None
        )
        if catalog_entry is None:
            raise ValueError(f"unsupported Terraform resource type: {terraform_type}")
        properties: dict[str, Any] = {}
        for line in match.group("body").splitlines():
            line = line.strip()
            if not line:
                continue
            property_match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)", line)
            if property_match is None:
                raise ValueError("only scalar property assignments are supported")
            key, raw_value = property_match.groups()
            if key in properties:
                raise ValueError(f"duplicate property assignment: {key}")
            if (
                raw_value.startswith('"')
                and raw_value.endswith('"')
                and _SAFE_HCL_STRING.fullmatch(raw_value[1:-1])
            ):
                properties[key] = raw_value[1:-1]
            elif raw_value in {"true", "false"}:
                properties[key] = raw_value == "true"
            elif re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", raw_value):
                properties[key] = float(raw_value) if "." in raw_value else int(raw_value)
            else:
                raise ValueError("expressions and nested values are not supported")
        resources.append(
            CloudResource(
                id=f"{catalog_entry.replace('.', '_')}_{len(resources) + 1}",
                type=catalog_entry,
                name=match.group("name"),
                properties=properties,
            )
        )
        cursor = match.end()
    if not resources and hcl.strip():
        raise ValueError("no supported Cloud Studio resources found")
    topology = CloudTopology(tuple(resources))
    errors = topology.validate()
    if errors:
        raise ValueError("invalid imported topology: " + "; ".join(errors))
    return topology


class SnapshotStore:
    """Atomic JSON snapshot storage scoped to a Cloud Studio workspace."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, Lock] = {}
        self._locks_guard = Lock()

    def _lock_for(self, workspace: str) -> Lock:
        with self._locks_guard:
            return self._locks.setdefault(workspace, Lock())

    def _path(self, workspace: str) -> Path:
        workspace = validate_workspace(workspace)
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", workspace).strip("-_") or "workspace"
        digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:16]
        return self.root / f"{slug[:64]}-{digest}.json"

    def _legacy_path(self, workspace: str) -> Path | None:
        workspace = validate_workspace(workspace)
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]*", workspace):
            return self.root / f"{workspace}.json"
        return None

    def save(self, workspace: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(snapshot, dict):
            raise ValueError("snapshot must be a JSON object")
        target = self._path(workspace)
        serialized = json.dumps(snapshot, sort_keys=True, allow_nan=False)
        if len(serialized.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            raise ValueError(f"snapshot exceeds {MAX_SNAPSHOT_BYTES} bytes")
        temporary: Path | None = None
        with self._lock_for(validate_workspace(workspace)):
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.root,
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(serialized)
                    handle.flush()
                    os.fsync(handle.fileno())
                for attempt in range(4):
                    try:
                        temporary.replace(target)
                        break
                    except PermissionError:
                        if attempt == 3:
                            raise
                        time.sleep(0.01 * (2**attempt))
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return snapshot

    def load(self, workspace: str) -> dict[str, Any] | None:
        target = self._path(workspace)
        if not target.exists():
            legacy = self._legacy_path(workspace)
            if legacy is None or not legacy.exists():
                return None
            target = legacy
        raw = target.read_bytes()
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise ValueError(f"snapshot exceeds {MAX_SNAPSHOT_BYTES} bytes")
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("snapshot must be a JSON object")
        return value
