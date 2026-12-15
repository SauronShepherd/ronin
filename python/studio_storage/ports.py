"""Provider-neutral persistence ports for Public v1 control-plane services.

These protocols deliberately model existing Ronin semantics instead of exposing
SQL/ORM primitives. SQLite remains the reference adapter; PostgreSQL adapters
can implement the same contracts without changing service/domain behavior.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, AbstractContextManager
from typing import Protocol, runtime_checkable

from studio_core import (
    AssetId,
    AssetRef,
    AssetRevision,
    CatalogAsset,
    CatalogAssetPage,
    ConnectionDefinition,
    ConnectionId,
    LineageEdge,
    ProjectId,
    ProjectManifest,
    Workspace,
    WorkspaceId,
)
from studio_core.environments import (
    EnvironmentDefinition,
    EnvironmentId,
    ProjectEnvironmentBindings,
)
from studio_orchestrator import Instant

from .artifacts import ArtifactPage, ArtifactRef


class ArtifactReferenceBarrier(Protocol):
    """Coordinate reference writers with content-addressed artifact collection."""

    def writer(self) -> AbstractContextManager[None]: ...

    def collector(self) -> AbstractContextManager[None]: ...


@runtime_checkable
class AsyncArtifactReferenceBarrier(Protocol):
    """Asynchronous writer lease capability for async durable producers."""

    def awriter(self) -> AbstractAsyncContextManager[None]: ...


@runtime_checkable
class ArtifactStore(Protocol):
    """Content-addressed artifact storage independent of physical backend."""

    def put_bytes(
        self,
        *,
        role: str,
        data: bytes,
        media_type: str | None = None,
    ) -> ArtifactRef: ...

    def get_bytes(self, ref: ArtifactRef) -> bytes: ...

    def verify(self, ref: ArtifactRef) -> bool: ...

    def delete(self, ref: ArtifactRef) -> bool: ...

    def list_digests(self) -> tuple[str, ...]: ...

    def storage_ref_for_digest(self, digest: str) -> str: ...


@runtime_checkable
class PagedArtifactStore(Protocol):
    """Optional artifact-store capability for bounded inventory discovery."""

    def list_digests_page(
        self, *, cursor: str | None = None, page_size: int = 1000
    ) -> ArtifactPage: ...


@runtime_checkable
class WorkspaceStore(Protocol):
    """Durable workspace/project-registration boundary."""

    def create_workspace(self, workspace: Workspace, *, now: Instant | str) -> Workspace: ...

    def get_workspace(self, workspace_id: WorkspaceId) -> Workspace | None: ...

    def list_workspaces(self) -> tuple[Workspace, ...]: ...

    def update_workspace(self, workspace: Workspace, *, now: Instant | str) -> Workspace: ...

    def register_project(
        self,
        workspace_id: WorkspaceId,
        manifest: ProjectManifest,
        *,
        now: Instant | str,
    ) -> ProjectManifest: ...

    def replace_project(
        self,
        workspace_id: WorkspaceId,
        manifest: ProjectManifest,
        *,
        now: Instant | str,
    ) -> ProjectManifest: ...

    def get_project(
        self,
        workspace_id: WorkspaceId,
        project_id: ProjectId,
    ) -> ProjectManifest | None: ...

    def is_project_active(self, workspace_id: WorkspaceId, project_id: ProjectId) -> bool: ...

    def list_projects(self, workspace_id: WorkspaceId) -> tuple[ProjectManifest, ...]: ...

    def archive_project(
        self,
        workspace_id: WorkspaceId,
        project_id: ProjectId,
        *,
        now: Instant | str,
        idempotency_key: str | None = None,
    ) -> bool: ...

    def unregister_project(self, workspace_id: WorkspaceId, project_id: ProjectId) -> bool: ...


@runtime_checkable
class EnvironmentStore(Protocol):
    """Durable environment and project-binding boundary."""

    def put_environment(
        self,
        workspace_id: WorkspaceId,
        environment: EnvironmentDefinition,
        *,
        now: Instant | str,
    ) -> EnvironmentDefinition: ...

    def get_environment(
        self,
        workspace_id: WorkspaceId,
        environment_id: EnvironmentId,
    ) -> EnvironmentDefinition | None: ...

    def list_environments(self, workspace_id: WorkspaceId) -> tuple[EnvironmentDefinition, ...]: ...

    def put_project_bindings(
        self,
        workspace_id: WorkspaceId,
        bindings: ProjectEnvironmentBindings,
        *,
        now: Instant | str,
    ) -> ProjectEnvironmentBindings: ...

    def get_project_bindings(
        self,
        workspace_id: WorkspaceId,
        project_id: ProjectId,
        environment_id: EnvironmentId,
    ) -> ProjectEnvironmentBindings | None: ...


@runtime_checkable
class ConnectionStore(Protocol):
    """Durable connection-definition boundary; credentials remain SecretRefs."""

    def create_connection(
        self,
        workspace_id: WorkspaceId,
        definition: ConnectionDefinition,
        *,
        now: Instant | str,
    ) -> ConnectionDefinition: ...

    def replace_connection(
        self,
        workspace_id: WorkspaceId,
        definition: ConnectionDefinition,
        *,
        now: Instant | str,
    ) -> ConnectionDefinition: ...

    def get_connection(
        self,
        workspace_id: WorkspaceId,
        connection_id: ConnectionId,
    ) -> ConnectionDefinition | None: ...

    def list_connections(self, workspace_id: WorkspaceId) -> tuple[ConnectionDefinition, ...]: ...

    def delete_connection(self, workspace_id: WorkspaceId, connection_id: ConnectionId) -> bool: ...


@runtime_checkable
class CatalogStore(Protocol):
    """Durable governed-asset/revision/lineage boundary."""

    def create_asset(
        self,
        workspace_id: WorkspaceId,
        asset: CatalogAsset,
        *,
        now: Instant | str,
    ) -> CatalogAsset: ...

    def replace_asset(
        self,
        workspace_id: WorkspaceId,
        asset: CatalogAsset,
        *,
        now: Instant | str,
    ) -> CatalogAsset: ...

    def get_asset(self, workspace_id: WorkspaceId, asset_id: AssetId) -> CatalogAsset | None: ...

    def list_assets(
        self, workspace_id: WorkspaceId, *, limit: int | None = None
    ) -> tuple[CatalogAsset, ...]: ...

    def search_assets(
        self, workspace_id: WorkspaceId, query: str, *, limit: int = 100
    ) -> tuple[CatalogAsset, ...]: ...

    def list_assets_page(
        self,
        workspace_id: WorkspaceId,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CatalogAssetPage: ...

    def search_assets_page(
        self,
        workspace_id: WorkspaceId,
        query: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CatalogAssetPage: ...

    def put_revision(
        self,
        workspace_id: WorkspaceId,
        revision: AssetRevision,
        *,
        now: Instant | str,
    ) -> AssetRevision: ...

    def get_revision(self, workspace_id: WorkspaceId, ref: AssetRef) -> AssetRevision | None: ...

    def get_latest_revision(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> AssetRevision | None: ...

    def list_revisions(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, limit: int | None = None
    ) -> tuple[AssetRevision, ...]: ...

    def put_lineage(
        self,
        workspace_id: WorkspaceId,
        edge: LineageEdge,
        *,
        now: Instant | str,
    ) -> LineageEdge: ...

    def upstream(
        self, workspace_id: WorkspaceId, ref: AssetRef, *, limit: int = 100
    ) -> tuple[LineageEdge, ...]: ...

    def downstream(
        self, workspace_id: WorkspaceId, ref: AssetRef, *, limit: int = 100
    ) -> tuple[LineageEdge, ...]: ...

    def downstream_for_execution(
        self,
        workspace_id: WorkspaceId,
        ref: AssetRef,
        execution_ref: str,
        *,
        limit: int = 100,
    ) -> tuple[LineageEdge, ...]: ...


__all__ = (
    "ArtifactStore",
    "CatalogStore",
    "ConnectionStore",
    "EnvironmentStore",
    "WorkspaceStore",
)
