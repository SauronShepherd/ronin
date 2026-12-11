"""Ronin plugin boundary for Cloud Studio."""

import math
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from studio_core.plugins import PluginContext, PluginManifest, SurfaceContribution

from .backends import (
    DEFAULT_MAX_ERROR_BYTES,
    DEFAULT_MAX_RESPONSE_BYTES,
    EmulatorBackend,
    InMemoryBackend,
    TerraformEmulatorBackend,
    create_backend,
    terraform_provider_config,
)
from .engine import (
    CATALOG,
    CloudEmulator,
    CloudResource,
    CloudTopology,
    MAX_TOPOLOGY_EDGES,
    MAX_TOPOLOGY_RESOURCES,
    SnapshotStore,
    export_terraform,
    import_terraform,
    validate_workspace,
)


def _configured_byte_limit(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


class CloudStudioPlugin:
    manifest = PluginManifest(
        id="com.sauronshepherd.ronin.cloud-studio",
        name="Cloud Studio",
        version="0.1.0",
        plugin_api="1.0",
        host_requires=">=1,<2",
        capabilities=(
            "cloud-studio.catalog",
            "cloud-studio.topology",
            "cloud-studio.emulator",
            "cloud-studio.terraform",
        ),
        permissions=("cloud-studio:read", "cloud-studio:write"),
        ui_entry="cloud-studio",
        surface_ids=(
            "cloud-studio.catalog.v1",
            "cloud-studio.validate.v1",
            "cloud-studio.plan.v1",
            "cloud-studio.terraform.v1",
        ),
    )

    def __init__(
        self,
        backend_kind: str = "in-memory",
        endpoint: str | None = None,
        snapshot_dir: str | None = None,
        terraform_root: str | None = None,
        iac_executable: str = "terraform",
        allow_private_network: bool = False,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_error_bytes: int = DEFAULT_MAX_ERROR_BYTES,
    ) -> None:
        self.started = False
        self.backend = create_backend(
            backend_kind,
            endpoint,
            terraform_root or os.getenv("RONIN_CLOUD_STUDIO_TERRAFORM_ROOT") or None,
            os.getenv("RONIN_CLOUD_STUDIO_IAC", iac_executable),
            allow_private_network=allow_private_network,
            max_response_bytes=max_response_bytes,
            max_error_bytes=max_error_bytes,
        )
        self._workspace_backends: dict[str, EmulatorBackend] = {"default": self.backend}
        configured_snapshot_root = os.getenv("RONIN_CLOUD_STUDIO_SNAPSHOTS")
        snapshot_root: str = (
            snapshot_dir
            if snapshot_dir is not None
            else configured_snapshot_root or ".ronin/cloud-studio"
        )
        self.snapshots = SnapshotStore(snapshot_root)

    def register(self, context: PluginContext) -> None:
        context.contributions.add_ui(
            context.plugin_id,
            {
                "id": "cloud-studio",
                "label": "Cloud Studio",
                "entry": "cloud-studio.html",
                "navigation": {"group": "Build", "path": "/cloud-studio"},
                "capabilities": ["cloud-studio.topology", "cloud-studio.terraform"],
            },
        )
        context.contributions.add_route(
            "GET",
            "/v1/cloud-studio/catalog",
            context.plugin_id,
            self.catalog,
            permission="cloud-studio:read",
        )
        for contribution in (
            SurfaceContribution(
                id="cloud-studio.catalog.v1",
                plugin_id=context.plugin_id,
                namespace="cloud-studio",
                command="catalog",
                operation_id="cloud-studio.catalog.v1",
                capability="cloud-studio.catalog",
                permission="cloud-studio:read",
                path="/v1/cloud-studio/catalog",
                method="GET",
                output_schema={"type": "object"},
            ),
            SurfaceContribution(
                id="cloud-studio.validate.v1",
                plugin_id=context.plugin_id,
                namespace="cloud-studio",
                command="validate",
                operation_id="cloud-studio.validate.v1",
                capability="cloud-studio.topology",
                permission="cloud-studio:read",
                path="/v1/cloud-studio/validate",
                method="POST",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
            SurfaceContribution(
                id="cloud-studio.plan.v1",
                plugin_id=context.plugin_id,
                namespace="cloud-studio",
                command="plan",
                operation_id="cloud-studio.plan.v1",
                capability="cloud-studio.emulator",
                permission="cloud-studio:read",
                path="/v1/cloud-studio/plan",
                method="POST",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
            SurfaceContribution(
                id="cloud-studio.terraform.v1",
                plugin_id=context.plugin_id,
                namespace="cloud-studio",
                command="terraform",
                operation_id="cloud-studio.terraform.v1",
                capability="cloud-studio.terraform",
                permission="cloud-studio:read",
                path="/v1/cloud-studio/terraform",
                method="POST",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
        ):
            context.contributions.add_surface(contribution)
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/validate",
            context.plugin_id,
            self.validate,
            permission="cloud-studio:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/apply",
            context.plugin_id,
            self.apply,
            permission="cloud-studio:write",
        )
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/plan",
            context.plugin_id,
            self.plan,
            permission="cloud-studio:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/destroy",
            context.plugin_id,
            self.destroy,
            permission="cloud-studio:write",
        )
        context.contributions.add_route(
            "GET",
            "/v1/cloud-studio/refresh",
            context.plugin_id,
            self.refresh,
            permission="cloud-studio:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/terraform",
            context.plugin_id,
            self.terraform,
            permission="cloud-studio:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/import",
            context.plugin_id,
            self.import_hcl,
            permission="cloud-studio:write",
        )
        context.contributions.add_route(
            "GET",
            "/v1/cloud-studio/backend",
            context.plugin_id,
            self.backend_info,
            permission="cloud-studio:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/cloud-studio/snapshots",
            context.plugin_id,
            self.save_snapshot,
            permission="cloud-studio:write",
        )
        context.contributions.add_route(
            "GET",
            "/v1/cloud-studio/snapshots",
            context.plugin_id,
            self.load_snapshot,
            permission="cloud-studio:read",
        )

    def startup(self) -> None:
        self.started = True

    def shutdown(self) -> None:
        self.started = False

    def catalog(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
        self._workspace_for_request(query=self._route_query(kwargs))
        return {"version": "1", "components": CATALOG}

    @staticmethod
    def _topology(payload: dict[str, Any]) -> CloudTopology:
        if not isinstance(payload, dict):
            raise ValueError("cloud request body must be a JSON object")
        raw_resources = payload.get("resources", [])
        raw_edges = payload.get("edges", [])
        if not isinstance(raw_resources, (list, tuple)):
            raise ValueError("resources must be an array")
        if not isinstance(raw_edges, (list, tuple)):
            raise ValueError("edges must be an array")
        if len(raw_resources) > MAX_TOPOLOGY_RESOURCES:
            raise ValueError(f"topology exceeds resource limit ({MAX_TOPOLOGY_RESOURCES})")
        if len(raw_edges) > MAX_TOPOLOGY_EDGES:
            raise ValueError(f"topology exceeds edge limit ({MAX_TOPOLOGY_EDGES})")
        resources: list[CloudResource] = []
        for index, item in enumerate(raw_resources):
            if not isinstance(item, dict):
                raise ValueError(f"resource {index} must be an object")
            allowed = {"id", "type", "name", "properties", "x", "y"}
            if set(item) - allowed:
                raise ValueError(f"resource {index} has unsupported fields")
            if not all(key in item for key in ("id", "type", "name")):
                raise ValueError(f"resource {index} is missing id, type, or name")
            if not all(isinstance(item[key], str) for key in ("id", "type", "name")):
                raise ValueError(f"resource {index} id, type, and name must be strings")
            properties = item.get("properties", {})
            if not isinstance(properties, dict):
                raise ValueError(f"resource {index} properties must be an object")
            for coordinate in ("x", "y"):
                if coordinate in item and (
                    isinstance(item[coordinate], bool)
                    or not isinstance(item[coordinate], (int, float))
                    or not math.isfinite(item[coordinate])
                    or not 0 <= item[coordinate] <= 100_000
                ):
                    raise ValueError(f"resource {index} has an unsafe {coordinate} coordinate")
            resources.append(
                CloudResource(
                    id=item["id"],
                    type=item["type"],
                    name=item["name"],
                    properties=dict(properties),
                )
            )
        edges: list[tuple[str, str]] = []
        for index, edge in enumerate(raw_edges):
            if (
                not isinstance(edge, (list, tuple))
                or len(edge) != 2
                or not all(isinstance(value, str) for value in edge)
            ):
                raise ValueError(f"edge {index} must be a pair of resource id strings")
            edges.append((edge[0], edge[1]))
        return CloudTopology(tuple(resources), tuple(edges))

    @staticmethod
    def _request_payload(payload: dict[str, Any] | None, body: object | None) -> dict[str, Any]:
        value = body if body is not None else payload
        if not isinstance(value, dict):
            raise ValueError("cloud request body must be a JSON object")
        return value

    @staticmethod
    def _route_query(kwargs: dict[str, Any]) -> str | None:
        if "query" not in kwargs:
            return None
        query = kwargs.get("query")
        if not isinstance(query, str) or not query:
            raise ValueError("Cloud Studio requests require a workspace_id query parameter")
        return query

    @staticmethod
    def _workspace_for_request(
        payload: dict[str, Any] | None = None,
        *,
        query: str | None = None,
        explicit: str | None = None,
    ) -> str:
        params = parse_qs(query or "", keep_blank_values=True)
        query_values = params.pop("workspace_id", [])
        if params or len(query_values) > 1 or (query_values and not query_values[0].strip()):
            raise ValueError("Cloud Studio requests require only workspace_id")
        query_workspace = query_values[0] if query_values else None
        if query_workspace is not None:
            query_workspace = validate_workspace(query_workspace)
        body_workspaces: list[str] = []
        if payload is not None:
            for key in ("workspace_id", "workspace"):
                if key not in payload:
                    continue
                value = payload[key]
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{key} must be a non-empty string")
                body_workspaces.append(validate_workspace(value))
        if body_workspaces and len(set(body_workspaces)) != 1:
            raise ValueError("workspace_id and workspace must identify the same workspace")
        body_workspace = body_workspaces[0] if body_workspaces else None
        if query_workspace is not None:
            if body_workspace is not None and body_workspace != query_workspace:
                raise ValueError("request workspace must match workspace_id")
            return query_workspace
        if explicit is not None:
            explicit = validate_workspace(explicit)
            if body_workspace is not None and body_workspace != explicit:
                raise ValueError("request workspace must match workspace")
            return explicit
        return body_workspace or "default"

    def _backend_for_workspace(self, workspace: str) -> EmulatorBackend:
        workspace = validate_workspace(workspace)
        if workspace in self._workspace_backends:
            return self._workspace_backends[workspace]
        if not isinstance(self.backend, InMemoryBackend):
            if not isinstance(self.backend, TerraformEmulatorBackend) or workspace == "default":
                return self.backend
            workspace_key = self.snapshots._path(workspace).stem
            workspace_root = Path(self.backend.workspace_dir) / workspace_key
            workspace_root.mkdir(parents=True, exist_ok=True)
            backend = TerraformEmulatorBackend(
                name=self.backend.name,
                endpoint=self.backend.endpoint,
                license_required=self.backend.license_required,
                timeout_seconds=self.backend.timeout_seconds,
                allow_private_network=self.backend.allow_private_network,
                workspace_dir=str(workspace_root),
                terraform_executable=self.backend.terraform_executable,
                command_timeout_seconds=self.backend.command_timeout_seconds,
                plugin_cache_dir=self.backend.plugin_cache_dir,
                workspace_id=workspace,
                max_response_bytes=self.backend.max_response_bytes,
                max_error_bytes=self.backend.max_error_bytes,
            )
            self._workspace_backends[workspace] = backend
            return backend
        if workspace not in self._workspace_backends:
            self._workspace_backends[workspace] = InMemoryBackend(CloudEmulator())
        return self._workspace_backends[workspace]

    def validate(
        self,
        payload: dict[str, Any] | None = None,
        *_args: Any,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        payload = self._request_payload(payload, body)
        self._workspace_for_request(payload, query=self._route_query(_kwargs))
        topology = self._topology(payload)
        errors = topology.validate()
        return {"valid": not errors, "errors": errors}

    def apply(
        self,
        payload: dict[str, Any] | None = None,
        *_args: Any,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        payload = self._request_payload(payload, body)
        workspace = self._workspace_for_request(payload, query=self._route_query(_kwargs))
        return self._backend_for_workspace(workspace).apply(self._topology(payload))

    def plan(
        self,
        payload: dict[str, Any] | None = None,
        *_args: Any,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        payload = self._request_payload(payload, body)
        workspace = self._workspace_for_request(payload, query=self._route_query(_kwargs))
        return self._backend_for_workspace(workspace).plan(self._topology(payload))

    def refresh(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
        workspace = self._workspace_for_request(
            query=self._route_query(kwargs),
            explicit=kwargs.get("workspace"),
        )
        return self._backend_for_workspace(workspace).refresh()

    def destroy(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
        workspace = self._workspace_for_request(
            query=self._route_query(kwargs),
            explicit=kwargs.get("workspace"),
        )
        return self._backend_for_workspace(workspace).destroy()

    def terraform(
        self,
        payload: dict[str, Any] | None = None,
        *_args: Any,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, str]:
        payload = self._request_payload(payload, body)
        workspace = self._workspace_for_request(payload, query=self._route_query(_kwargs))
        backend = self._backend_for_workspace(workspace)
        return {
            "format": "hcl",
            "content": terraform_provider_config(backend)
            + "\n"
            + export_terraform(self._topology(payload)),
        }

    def import_hcl(
        self,
        payload: dict[str, Any] | None = None,
        *_args: Any,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        payload = self._request_payload(payload, body)
        workspace = self._workspace_for_request(payload, query=self._route_query(_kwargs))
        hcl = payload.get("hcl", "")
        if not isinstance(hcl, str):
            raise ValueError("hcl must be a string")
        try:
            topology = import_terraform(hcl)
        except ValueError:
            provider_prefix = (
                terraform_provider_config(self._backend_for_workspace(workspace)) + "\n"
            )
            if not hcl.startswith(provider_prefix):
                raise
            topology = import_terraform(hcl[len(provider_prefix) :])
        return {
            "resources": [
                {"id": item.id, "type": item.type, "name": item.name, "properties": item.properties}
                for item in topology.resources
            ],
            "edges": list(topology.edges),
        }

    def backend_info(self, *_args: Any, **kwargs: Any) -> dict[str, object]:
        workspace = self._workspace_for_request(query=self._route_query(kwargs))
        return self._backend_for_workspace(workspace).health()

    def save_snapshot(
        self,
        payload: dict[str, Any] | None = None,
        *_args: Any,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        payload = self._request_payload(payload, body)
        workspace = self._workspace_for_request(payload, query=self._route_query(_kwargs))
        topology = self._topology(payload)
        errors = topology.validate()
        if errors:
            raise ValueError("invalid snapshot: " + "; ".join(errors))
        snapshot = {
            "resources": [
                {
                    "id": item.id,
                    "type": item.type,
                    "name": item.name,
                    "properties": dict(item.properties),
                }
                for item in topology.resources
            ],
            "edges": [list(edge) for edge in topology.edges],
        }
        return {"workspace": workspace, "snapshot": self.snapshots.save(workspace, snapshot)}

    def load_snapshot(
        self, workspace: str = "default", *_args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        query = self._route_query(kwargs)
        explicit = kwargs.get("workspace") if "workspace" in kwargs else None
        if query is None and explicit is None:
            explicit = workspace
        workspace = self._workspace_for_request(
            query=query,
            explicit=explicit,
        )
        return {"workspace": workspace, "snapshot": self.snapshots.load(workspace)}


def factory() -> CloudStudioPlugin:
    return CloudStudioPlugin(
        backend_kind=os.getenv("RONIN_CLOUD_STUDIO_BACKEND", "in-memory"),
        endpoint=os.getenv("RONIN_CLOUD_STUDIO_ENDPOINT") or None,
        snapshot_dir=os.getenv("RONIN_CLOUD_STUDIO_SNAPSHOTS") or None,
        terraform_root=os.getenv("RONIN_CLOUD_STUDIO_TERRAFORM_ROOT") or None,
        allow_private_network=(
            os.getenv("RONIN_CLOUD_STUDIO_ALLOW_PRIVATE_NETWORK", "false").casefold() == "true"
        ),
        max_response_bytes=_configured_byte_limit(
            "RONIN_CLOUD_STUDIO_MAX_RESPONSE_BYTES", DEFAULT_MAX_RESPONSE_BYTES
        ),
        max_error_bytes=_configured_byte_limit(
            "RONIN_CLOUD_STUDIO_MAX_ERROR_BYTES", DEFAULT_MAX_ERROR_BYTES
        ),
    )
