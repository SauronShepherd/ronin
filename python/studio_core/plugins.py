"""Public plugin contracts and deterministic composition for Ronin.

The module intentionally depends only on the Python standard library and
small typing primitives.  Product plugins may use the resulting context, but
the host never imports a plugin's implementation directly.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable


class PluginError(RuntimeError):
    """Base error raised while discovering or composing plugins."""


class PluginRouteConflict(PluginError):
    """A plugin route request conflicts with an existing durable resource."""


class PluginValidationError(PluginError):
    """A plugin manifest or contribution is invalid."""


class PluginCompatibilityError(PluginError):
    """A plugin cannot run against this host."""


class PluginLoadError(PluginError):
    """An entry point could not be loaded safely."""


_PLUGIN_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?")
_VERSION_RE = re.compile(
    r"^(?P<release>\d+(?:\.\d+)*)(?:(?P<pre>a|b|rc)(?P<pre_num>\d+))?"
    r"(?:\.post(?P<post>\d+))?(?:\+(?P<local>[0-9A-Za-z.-]+))?$",
    re.IGNORECASE,
)
_SPECIFIER_RE = re.compile(r"^(?P<operator>>=|<=|==|>|<)\s*(?P<version>\S+)$")


def _version_key(value: str, *, label: str) -> tuple[tuple[int, ...], tuple[int, int, int]]:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise PluginCompatibilityError(f"invalid {label}: {value!r}")
    match = _VERSION_RE.fullmatch(value)
    if match is None:
        raise PluginCompatibilityError(f"invalid {label}: {value!r}")
    release = tuple(int(part) for part in match.group("release").split("."))
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    pre = match.group("pre")
    if pre is not None:
        phase = {"a": 0, "b": 1, "rc": 2}[pre.lower()]
        return release, (0, phase, int(match.group("pre_num")))
    post = match.group("post")
    return release, (2 if post is not None else 1, 0, int(post or 0))


def _validate_specifier(specifier: object, *, label: str) -> None:
    if not isinstance(specifier, str) or specifier != specifier.strip():
        raise PluginValidationError(f"invalid {label} requirement: {specifier!r}")
    if specifier in {"", "*"}:
        return
    parts = [part.strip() for part in specifier.split(",")]
    if not parts or any(not part for part in parts):
        raise PluginValidationError(f"invalid {label} requirement: {specifier!r}")
    for part in parts:
        match = _SPECIFIER_RE.fullmatch(part)
        if match is None:
            raise PluginValidationError(f"invalid {label} requirement: {specifier!r}")
        try:
            _version_key(match.group("version"), label=f"{label} requirement")
        except PluginCompatibilityError as exc:
            raise PluginValidationError(str(exc)) from exc


def _satisfies_version(specifier: str, version: str, *, label: str) -> bool:
    try:
        actual = _version_key(version, label=f"{label} version")
    except PluginCompatibilityError:
        raise
    if not isinstance(specifier, str):
        raise PluginCompatibilityError(f"unsupported {label} requirement: {specifier}")
    if specifier in {"", "*"}:
        return True
    parts = [part.strip() for part in specifier.split(",")]
    if not parts or any(not part for part in parts):
        raise PluginCompatibilityError(f"unsupported {label} requirement: {specifier}")
    for part in parts:
        match = _SPECIFIER_RE.fullmatch(part)
        if match is None:
            raise PluginCompatibilityError(f"unsupported {label} requirement: {specifier}")
        try:
            expected = _version_key(match.group("version"), label=f"{label} requirement")
        except PluginCompatibilityError as exc:
            raise PluginCompatibilityError(f"unsupported {label} requirement: {specifier}") from exc
        operator = match.group("operator")
        if operator == ">=" and not actual >= expected:
            return False
        if operator == "<=" and not actual <= expected:
            return False
        if operator == "==" and actual != expected:
            return False
        if operator == ">" and not actual > expected:
            return False
        if operator == "<" and not actual < expected:
            return False
    return True


class PluginState(StrEnum):
    DISCOVERED = "discovered"
    VALIDATED = "validated"
    REGISTERED = "registered"
    STARTING = "starting"
    READY = "ready"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class PluginDependency:
    plugin_id: str
    version: str = "*"


@dataclass(frozen=True, slots=True)
class PluginManifest:
    id: str
    name: str
    version: str
    plugin_api: str
    host_requires: str = "*"
    edition: str = "community"
    capabilities: tuple[str, ...] = ()
    dependencies: tuple[PluginDependency, ...] = ()
    permissions: tuple[str, ...] = ()
    isolation: str = "in_process"
    critical: bool = False
    job_types: tuple[str, ...] = ()
    event_types: tuple[str, ...] = ()
    migration_ids: tuple[str, ...] = ()
    surface_ids: tuple[str, ...] = ()
    pipeline_stage_ids: tuple[str, ...] = ()
    ui_entry: str | None = None
    config_schema: str | None = None

    def validate(self) -> None:
        if (
            not isinstance(self.id, str)
            or len(self.id) > 128
            or _PLUGIN_ID_RE.fullmatch(self.id) is None
            or ".." in self.id
        ):
            raise PluginValidationError(f"invalid plugin id: {self.id!r}")
        if (
            not isinstance(self.name, str)
            or not self.name.strip()
            or self.name != self.name.strip()
            or not isinstance(self.version, str)
            or not self.version.strip()
            or self.version != self.version.strip()
            or not isinstance(self.plugin_api, str)
            or not self.plugin_api.strip()
            or self.plugin_api != self.plugin_api.strip()
        ):
            raise PluginValidationError(f"incomplete manifest: {self.id}")
        try:
            _version_key(self.version, label="plugin version")
        except PluginCompatibilityError as exc:
            raise PluginValidationError(str(exc)) from exc
        if re.fullmatch(r"\d+\.\d+", self.plugin_api) is None:
            raise PluginValidationError(f"invalid plugin API: {self.plugin_api}")
        _validate_specifier(self.host_requires, label="host")
        if self.config_schema is not None and (
            not isinstance(self.config_schema, str) or not self.config_schema.strip()
        ):
            raise PluginValidationError(f"invalid config schema for {self.id}")
        if not isinstance(self.edition, str) or self.edition not in {
            "community",
            "pro",
            "third-party",
        }:
            raise PluginValidationError(f"invalid edition for {self.id}: {self.edition}")
        if not isinstance(self.isolation, str) or self.isolation not in {"in_process", "worker"}:
            raise PluginValidationError(f"invalid isolation for {self.id}: {self.isolation}")
        if not isinstance(self.critical, bool):
            raise PluginValidationError(f"critical must be boolean in {self.id}")
        for values, label in (
            (self.capabilities, "capability"),
            (self.permissions, "permission"),
            (self.dependencies, "dependency"),
            (self.job_types, "job type"),
            (self.event_types, "event type"),
            (self.migration_ids, "migration id"),
            (self.surface_ids, "surface id"),
            (self.pipeline_stage_ids, "pipeline stage id"),
        ):
            if not isinstance(values, (tuple, list)):
                raise PluginValidationError(f"invalid {label} collection in {self.id}")
        if any(
            not isinstance(item, str)
            or not item
            or item != item.strip()
            or any(c.isspace() for c in item)
            for item in self.capabilities
        ):
            raise PluginValidationError(f"invalid capability in {self.id}")
        if any(
            not isinstance(item, str)
            or not item
            or item != item.strip()
            or item.count(":") != 1
            or any(c.isspace() for c in item)
            for item in self.permissions
        ):
            raise PluginValidationError(f"permissions must use namespace:name in {self.id}")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise PluginValidationError(f"duplicate capability in {self.id}")
        if len(set(self.permissions)) != len(self.permissions):
            raise PluginValidationError(f"duplicate permission in {self.id}")
        if any(
            not isinstance(item, PluginDependency)
            or _PLUGIN_ID_RE.fullmatch(item.plugin_id) is None
            for item in self.dependencies
        ):
            raise PluginValidationError(f"invalid dependency in {self.id}")
        if len({item.plugin_id for item in self.dependencies}) != len(self.dependencies):
            raise PluginValidationError(f"duplicate dependency in {self.id}")
        for dependency in self.dependencies:
            _validate_specifier(dependency.version, label=f"dependency {dependency.plugin_id}")
        for values, label in (
            (self.job_types, "job type"),
            (self.event_types, "event type"),
            (self.migration_ids, "migration id"),
            (self.surface_ids, "surface id"),
            (self.pipeline_stage_ids, "pipeline stage id"),
        ):
            if any(
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or any(c.isspace() for c in value)
                for value in values
            ):
                raise PluginValidationError(f"invalid {label} in {self.id}")
            if len(set(values)) != len(values):
                raise PluginValidationError(f"duplicate {label} in {self.id}")


@dataclass(frozen=True, slots=True)
class PluginContext:
    """Narrow host view handed to a plugin during registration."""

    plugin_id: str
    contributions: ContributionRegistry
    services: Mapping[str, object]
    settings: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        # A frozen dataclass does not freeze mappings supplied by callers.  Copy
        # the two host views so a plugin cannot rewrite the composition surface
        # or another plugin's settings during registration.
        object.__setattr__(self, "services", MappingProxyType(dict(self.services)))
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))


@runtime_checkable
class RoninPlugin(Protocol):
    manifest: PluginManifest

    def register(self, context: PluginContext) -> None: ...

    def startup(self) -> None: ...

    def shutdown(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PluginRecord:
    manifest: PluginManifest
    plugin: RoninPlugin
    source: str
    state: PluginState = PluginState.DISCOVERED
    error: str | None = None
    distribution: str | None = None
    distribution_version: str | None = None
    artifact_hash: str | None = None


@dataclass(frozen=True, slots=True)
class RouteContribution:
    method: str
    path: str
    plugin_id: str
    handler: Any
    permission: str


@dataclass(frozen=True, slots=True)
class JobContribution:
    job_type: str
    plugin_id: str
    handler: Any


@dataclass(frozen=True, slots=True)
class EventSubscription:
    event_type: str
    plugin_id: str
    handler: Any


@dataclass(frozen=True, slots=True)
class MigrationContribution:
    migration_id: str
    plugin_id: str


@dataclass(frozen=True, slots=True)
class UiContribution:
    plugin_id: str
    manifest: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class PipelineStageContribution:
    """Pinned, declarative contract for an isolated plugin pipeline stage."""

    plugin_id: str
    stage_id: str
    version: int
    plugin_version: str
    distribution_digest: str
    executor_image: str
    operation_id: str
    input_ports: Mapping[str, tuple[str, int, int]]
    output_type: str
    config_fields: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    effect: str = "pure"
    cpu_limit: str = "1.0"
    memory_limit: str = "512m"
    pids_limit: int = 128
    timeout_seconds: int = 300

    def __post_init__(self) -> None:
        normalized_ports: dict[object, object] = {}
        for name, port in self.input_ports.items():
            try:
                normalized_ports[name] = tuple(port)
            except TypeError:
                normalized_ports[name] = port
        object.__setattr__(
            self,
            "input_ports",
            MappingProxyType(normalized_ports),
        )
        config_fields = tuple(self.config_fields)
        permissions = tuple(self.permissions)
        object.__setattr__(
            self,
            "config_fields",
            tuple(sorted(config_fields))
            if all(isinstance(item, str) for item in config_fields)
            else config_fields,
        )
        object.__setattr__(
            self,
            "permissions",
            tuple(sorted(permissions))
            if all(isinstance(item, str) for item in permissions)
            else permissions,
        )

    def validate(self) -> None:
        if (
            not isinstance(self.plugin_id, str)
            or not self.plugin_id
            or len(self.plugin_id) > 128
            or not isinstance(self.stage_id, str)
            or not self.stage_id.startswith(f"{self.plugin_id}/")
        ):
            raise PluginValidationError("pipeline stage id must be namespaced by its plugin")
        local_name = self.stage_id[len(self.plugin_id) + 1 :]
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", local_name):
            raise PluginValidationError("invalid namespaced pipeline stage id")
        if (
            not isinstance(self.version, int)
            or isinstance(self.version, bool)
            or self.version < 1
            or not isinstance(self.plugin_version, str)
            or not self.plugin_version.strip()
            or self.plugin_version != self.plugin_version.strip()
            or len(self.plugin_version) > 128
            or not isinstance(self.distribution_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.distribution_digest)
            or not isinstance(self.executor_image, str)
            or len(self.executor_image) > 255
            or not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}", self.executor_image)
            or not isinstance(self.operation_id, str)
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", self.operation_id)
            or not isinstance(self.output_type, str)
            or not re.fullmatch(
                r"(?:[a-z][a-z0-9_.-]{0,127}|[a-z0-9][a-z0-9.-]{0,127}/[a-z][a-z0-9_.-]{0,127})",
                self.output_type,
            )
        ):
            raise PluginValidationError("pipeline stage must pin its version and executor identity")
        if not isinstance(self.effect, str) or self.effect not in {"pure", "artifact_write"}:
            raise PluginValidationError("unsupported plugin pipeline stage effect")
        if len(self.input_ports) > 16 or len(self.config_fields) > 32:
            raise PluginValidationError("plugin pipeline stage contract exceeds limits")
        for name, port in self.input_ports.items():
            if (
                not isinstance(port, tuple)
                or len(port) != 3
                or not isinstance(name, str)
                or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", name)
                or not isinstance(port[0], str)
                or not re.fullmatch(
                    r"(?:[a-z][a-z0-9_.-]{0,127}|[a-z0-9][a-z0-9.-]{0,127}/[a-z][a-z0-9_.-]{0,127})",
                    port[0],
                )
                or not isinstance(port[1], int)
                or not isinstance(port[2], int)
                or port[1] < 1
                or port[2] < max(1, port[1])
                or port[2] > 24
            ):
                raise PluginValidationError("invalid plugin pipeline stage input port")
        if any(
            not isinstance(field, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field)
            for field in self.config_fields
        ) or len(set(self.config_fields)) != len(self.config_fields):
            raise PluginValidationError("invalid plugin pipeline stage configuration fields")
        permitted = {"artifact:read", "artifact:write"}
        if any(
            not isinstance(permission, str) or permission not in permitted
            for permission in self.permissions
        ):
            raise PluginValidationError("plugin pipeline stage requests an unsupported permission")
        if len(set(self.permissions)) != len(self.permissions):
            raise PluginValidationError("plugin pipeline stage permissions must be unique")
        if self.effect == "artifact_write" and "artifact:write" not in self.permissions:
            raise PluginValidationError("artifact-writing stage requires artifact:write permission")
        if self.effect == "pure" and "artifact:write" in self.permissions:
            raise PluginValidationError("pure stage cannot request artifact:write permission")
        if (
            not isinstance(self.cpu_limit, str)
            or len(self.cpu_limit) > 16
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", self.cpu_limit)
            or float(self.cpu_limit) <= 0
            or float(self.cpu_limit) > 8
            or not isinstance(self.memory_limit, str)
            or len(self.memory_limit) > 16
            or not re.fullmatch(r"[1-9][0-9]*[kKmMgG]", self.memory_limit)
            or not isinstance(self.pids_limit, int)
            or isinstance(self.pids_limit, bool)
            or self.pids_limit < 1
            or not isinstance(self.timeout_seconds, int)
            or isinstance(self.timeout_seconds, bool)
            or not 1 <= self.timeout_seconds <= 3600
        ):
            raise PluginValidationError("invalid plugin pipeline stage resource limits")
        memory_match = re.fullmatch(r"([1-9][0-9]*)([kKmMgG])", self.memory_limit)
        if memory_match is None:
            raise PluginValidationError("invalid plugin pipeline stage memory limit")
        memory_bytes = (
            int(memory_match.group(1))
            * {
                "k": 1024,
                "m": 1024**2,
                "g": 1024**3,
            }[memory_match.group(2).lower()]
        )
        if memory_bytes > 8 * 1024**3 or self.pids_limit > 1024:
            raise PluginValidationError("plugin pipeline stage resource limit exceeds host policy")


class PipelineStageContributionRegistry:
    """Deterministic host registry for plugin supplied stage declarations."""

    def __init__(self) -> None:
        self._frozen = False
        self._items: dict[str, PipelineStageContribution] = {}

    def _assert_mutable(self) -> None:
        if self._frozen:
            raise PluginValidationError("plugin registry is frozen")

    @property
    def frozen(self) -> bool:
        return self._frozen

    def freeze(self) -> None:
        self._frozen = True

    def add(self, contribution: PipelineStageContribution) -> None:
        self._assert_mutable()
        contribution.validate()
        if contribution.stage_id in self._items:
            raise PluginValidationError(f"pipeline stage collision: {contribution.stage_id}")
        self._items[contribution.stage_id] = contribution

    @property
    def items(self) -> tuple[PipelineStageContribution, ...]:
        return tuple(self._items[key] for key in sorted(self._items))

    @property
    def digest(self) -> str:
        payload = [
            {
                "plugin_id": item.plugin_id,
                "stage_id": item.stage_id,
                "version": item.version,
                "plugin_version": item.plugin_version,
                "distribution_digest": item.distribution_digest,
                "executor_image": item.executor_image,
                "operation_id": item.operation_id,
                "input_ports": {
                    name: list(value) for name, value in sorted(item.input_ports.items())
                },
                "output_type": item.output_type,
                "config_fields": list(item.config_fields),
                "permissions": list(item.permissions),
                "effect": item.effect,
                "cpu_limit": item.cpu_limit,
                "memory_limit": item.memory_limit,
                "pids_limit": item.pids_limit,
                "timeout_seconds": item.timeout_seconds,
            }
            for item in self.items
        ]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class SurfaceOption:
    """Portable option metadata projected to CLI, SDK and UI surfaces."""

    name: str
    schema: Mapping[str, Any]
    required: bool = False
    secret: bool = False


@dataclass(frozen=True, slots=True)
class SurfaceContribution:
    """Declarative plugin operation; it contains no executable parser state."""

    id: str
    plugin_id: str
    namespace: str
    command: str
    operation_id: str
    capability: str
    permission: str
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    options: tuple[SurfaceOption, ...] = ()
    transport: str = "http"
    api_version: str = "1.0"
    path: str = ""
    method: str = "POST"

    def validate(self) -> None:
        if not self.id or not self.plugin_id or not self.operation_id:
            raise PluginValidationError("surface contribution identifiers are required")
        for value, label in (
            (self.namespace, "namespace"),
            (self.command, "command"),
            (self.capability, "capability"),
            (self.permission, "permission"),
        ):
            if not value or value != value.strip() or " " in value:
                raise PluginValidationError(f"invalid surface {label}: {value!r}")
        if self.transport not in {"http", "worker", "in_process"}:
            raise PluginValidationError(f"invalid surface transport: {self.transport}")
        if self.transport == "http" and (
            not (self.path.startswith("/v1/") or self.path.startswith("/api/v1/"))
            or " " in self.path
        ):
            raise PluginValidationError(f"HTTP surface requires a versioned API path: {self.id}")
        if self.method.upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise PluginValidationError(f"invalid HTTP surface method: {self.method}")
        names = [option.name for option in self.options]
        if any(not name or name.startswith("-") for name in names):
            raise PluginValidationError(f"invalid surface option in {self.id}")
        if len(names) != len(set(names)):
            raise PluginValidationError(f"duplicate surface option in {self.id}")


class _FrozenRegistry:
    """Small common lifecycle primitive for composition registries."""

    def __init__(self) -> None:
        self._frozen = False

    def _assert_mutable(self) -> None:
        if self._frozen:
            raise PluginValidationError("plugin registry is frozen")

    def freeze(self) -> None:
        self._frozen = True


class SurfaceContributionRegistry(_FrozenRegistry):
    """Deterministic registry shared by CLI, SDK and remote metadata."""

    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, SurfaceContribution] = {}
        self._commands: dict[tuple[str, str], str] = {}
        self._operations: dict[str, str] = {}

    def add(self, contribution: SurfaceContribution) -> None:
        self._assert_mutable()
        contribution.validate()
        if contribution.id in self._items:
            raise PluginValidationError(f"surface contribution collision: {contribution.id}")
        command_key = (contribution.namespace, contribution.command)
        if command_key in self._commands:
            raise PluginValidationError(
                f"surface command collision: {command_key[0]} {command_key[1]}"
            )
        if contribution.operation_id in self._operations:
            raise PluginValidationError(f"surface operation collision: {contribution.operation_id}")
        self._items[contribution.id] = contribution
        self._commands[command_key] = contribution.id
        self._operations[contribution.operation_id] = contribution.id

    @property
    def items(self) -> tuple[SurfaceContribution, ...]:
        return tuple(self._items[key] for key in sorted(self._items))


class CliContributionRegistry(SurfaceContributionRegistry):
    """CLI projection of the shared declarative surface contract."""


class ClientOperationRegistry(SurfaceContributionRegistry):
    """SDK/client projection of the shared declarative surface contract."""


class CapabilityRegistry(_FrozenRegistry):
    """Maps each capability to exactly one plugin owner."""

    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, str] = {}

    def add(self, capability: str, plugin_id: str) -> None:
        self._assert_mutable()
        owner = self._items.get(capability)
        if owner is not None and owner != plugin_id:
            raise PluginValidationError(f"capability {capability!r} is already provided by {owner}")
        self._items[capability] = plugin_id

    @property
    def items(self) -> dict[str, str]:
        return dict(self._items)


class PermissionRegistry(_FrozenRegistry):
    """Maps each permission to exactly one plugin owner."""

    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, str] = {}

    def add(self, permission: str, plugin_id: str) -> None:
        self._assert_mutable()
        owner = self._items.get(permission)
        if owner is not None and owner != plugin_id:
            raise PluginValidationError(f"permission {permission!r} is already owned by {owner}")
        self._items[permission] = plugin_id

    def owns(self, permission: str, plugin_id: str) -> bool:
        return self._items.get(permission) == plugin_id

    @property
    def items(self) -> dict[str, str]:
        return dict(self._items)


class RouterRegistry(_FrozenRegistry):
    """Registers unique method/path pairs and their plugin ownership."""

    def __init__(self, permissions: PermissionRegistry) -> None:
        super().__init__()
        self._permissions = permissions
        self._items: list[RouteContribution] = []

    def add(
        self,
        method: str,
        path: str,
        plugin_id: str,
        handler: Any,
        *,
        permission: str,
    ) -> None:
        self._assert_mutable()
        normalized_method = method.upper() if isinstance(method, str) else ""
        if normalized_method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise PluginValidationError(f"invalid route method: {method!r}")
        if (
            not isinstance(path, str)
            or not (path.startswith("/v1/") or path.startswith("/api/v1/"))
            or path.endswith("/")
            or any(character.isspace() for character in path)
            or "?" in path
            or "#" in path
            or "//" in path
        ):
            raise PluginValidationError(f"invalid versioned plugin route: {path!r}")
        if not self._permissions.owns(permission, plugin_id):
            raise PluginValidationError(
                f"route permission {permission!r} is not declared by {plugin_id}"
            )
        key = (normalized_method, path)
        if any((item.method, item.path) == key for item in self._items):
            raise PluginValidationError(f"route collision: {key[0]} {key[1]}")
        candidate_segments = tuple(path.strip("/").split("/"))
        for item in self._items:
            if item.method != normalized_method:
                continue
            existing_segments = tuple(item.path.strip("/").split("/"))
            if len(existing_segments) != len(candidate_segments):
                continue
            if all(
                left == right
                or (left.startswith("{") and left.endswith("}"))
                or (right.startswith("{") and right.endswith("}"))
                for left, right in zip(existing_segments, candidate_segments, strict=True)
            ):
                raise PluginValidationError(
                    f"route ambiguity: {normalized_method} {item.path} overlaps {path}"
                )
        self._items.append(RouteContribution(key[0], key[1], plugin_id, handler, permission))

    @property
    def items(self) -> tuple[RouteContribution, ...]:
        return tuple(self._items)


class JobRegistry(_FrozenRegistry):
    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, JobContribution] = {}

    def add(self, job_type: str, plugin_id: str, handler: Any) -> None:
        self._assert_mutable()
        if job_type in self._items:
            raise PluginValidationError(f"job type collision: {job_type}")
        self._items[job_type] = JobContribution(job_type, plugin_id, handler)

    @property
    def items(self) -> tuple[JobContribution, ...]:
        return tuple(self._items[key] for key in sorted(self._items))


class EventSubscriptionRegistry(_FrozenRegistry):
    def __init__(self) -> None:
        super().__init__()
        self._items: list[EventSubscription] = []

    def add(self, event_type: str, plugin_id: str, handler: Any) -> None:
        self._assert_mutable()
        key = (event_type, plugin_id, id(handler))
        if any((item.event_type, item.plugin_id, id(item.handler)) == key for item in self._items):
            raise PluginValidationError(f"event subscription collision: {event_type}")
        self._items.append(EventSubscription(event_type, plugin_id, handler))

    @property
    def items(self) -> tuple[EventSubscription, ...]:
        return tuple(sorted(self._items, key=lambda item: (item.event_type, item.plugin_id)))


class MigrationRegistry(_FrozenRegistry):
    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, MigrationContribution] = {}

    def add(self, migration_id: str, plugin_id: str) -> None:
        self._assert_mutable()
        if migration_id in self._items:
            raise PluginValidationError(f"migration collision: {migration_id}")
        self._items[migration_id] = MigrationContribution(migration_id, plugin_id)

    @property
    def items(self) -> tuple[MigrationContribution, ...]:
        return tuple(self._items[key] for key in sorted(self._items))


class UiContributionRegistry(_FrozenRegistry):
    def __init__(self) -> None:
        super().__init__()
        self._items: dict[str, UiContribution] = {}

    def add(self, plugin_id: str, manifest: Mapping[str, Any]) -> None:
        self._assert_mutable()
        if plugin_id in self._items:
            raise PluginValidationError(f"UI contribution collision: {plugin_id}")
        self._items[plugin_id] = UiContribution(plugin_id, dict(manifest))

    @property
    def items(self) -> tuple[UiContribution, ...]:
        return tuple(self._items[key] for key in sorted(self._items))


class ContributionRegistry:
    """Registry for host contributions; frozen after bootstrap."""

    def __init__(self) -> None:
        self.capability_registry = CapabilityRegistry()
        self.permission_registry = PermissionRegistry()
        self.router_registry = RouterRegistry(self.permission_registry)
        self.job_registry = JobRegistry()
        self.event_subscription_registry = EventSubscriptionRegistry()
        self.migration_registry = MigrationRegistry()
        self.ui_registry = UiContributionRegistry()
        self.surface_registry = SurfaceContributionRegistry()
        self.cli_registry = CliContributionRegistry()
        self.client_operation_registry = ClientOperationRegistry()
        self.pipeline_stage_registry = PipelineStageContributionRegistry()

    def _assert_mutable(self) -> None:
        self.capability_registry._assert_mutable()

    def add_capability(self, capability: str, plugin_id: str) -> None:
        self.capability_registry.add(capability, plugin_id)

    def add_permission(self, permission: str, plugin_id: str) -> None:
        self.permission_registry.add(permission, plugin_id)

    def add_route(
        self,
        method: str,
        path: str,
        plugin_id: str,
        handler: Any,
        *,
        permission: str,
    ) -> None:
        self.router_registry.add(method, path, plugin_id, handler, permission=permission)

    def add_job(self, job_type: str, plugin_id: str, handler: Any) -> None:
        self.job_registry.add(job_type, plugin_id, handler)

    def add_pipeline_stage(
        self, contribution: PipelineStageContribution, *, plugin_id: str
    ) -> None:
        if contribution.plugin_id != plugin_id:
            raise PluginValidationError("plugin cannot contribute a stage for another plugin")
        self.pipeline_stage_registry.add(contribution)

    def add_event_subscription(self, event_type: str, plugin_id: str, handler: Any) -> None:
        self.event_subscription_registry.add(event_type, plugin_id, handler)

    def add_migration(self, migration_id: str, plugin_id: str) -> None:
        self.migration_registry.add(migration_id, plugin_id)

    def add_ui(self, plugin_id: str, manifest: Mapping[str, Any]) -> None:
        self.ui_registry.add(plugin_id, manifest)

    def add_surface(self, contribution: SurfaceContribution) -> None:
        capability_owners = self.capability_registry.items
        if (
            capability_owners
            and capability_owners.get(contribution.capability) != contribution.plugin_id
        ):
            raise PluginValidationError(
                f"surface capability {contribution.capability!r} is not declared by "
                f"{contribution.plugin_id}"
            )
        if not self.permission_registry.owns(contribution.permission, contribution.plugin_id):
            raise PluginValidationError(
                f"surface permission {contribution.permission!r} is not declared by "
                f"{contribution.plugin_id}"
            )
        self.surface_registry.add(contribution)
        self.cli_registry.add(contribution)
        self.client_operation_registry.add(contribution)

    def validate_manifest(self, manifest: PluginManifest) -> None:
        plugin_id = manifest.id
        jobs = {item.job_type for item in self.job_registry.items if item.plugin_id == plugin_id}
        events = {
            item.event_type
            for item in self.event_subscription_registry.items
            if item.plugin_id == plugin_id
        }
        migrations = {
            item.migration_id
            for item in self.migration_registry.items
            if item.plugin_id == plugin_id
        }
        surfaces = {item.id for item in self.surface_registry.items if item.plugin_id == plugin_id}
        stages = {
            item.stage_id
            for item in self.pipeline_stage_registry.items
            if item.plugin_id == plugin_id
        }
        stage_permissions = {
            permission
            for item in self.pipeline_stage_registry.items
            if item.plugin_id == plugin_id
            for permission in item.permissions
        }
        if not jobs <= set(manifest.job_types):
            raise PluginValidationError(f"undeclared job contribution in {plugin_id}")
        if not events <= set(manifest.event_types):
            raise PluginValidationError(f"undeclared event contribution in {plugin_id}")
        if not migrations <= set(manifest.migration_ids):
            raise PluginValidationError(f"undeclared migration contribution in {plugin_id}")
        if not surfaces <= set(manifest.surface_ids):
            raise PluginValidationError(f"undeclared surface contribution in {plugin_id}")
        if not stages <= set(manifest.pipeline_stage_ids):
            raise PluginValidationError(f"undeclared pipeline stage contribution in {plugin_id}")
        if not stage_permissions <= set(manifest.permissions):
            raise PluginValidationError(f"undeclared pipeline stage permission in {plugin_id}")
        if (
            any(item.plugin_id == plugin_id for item in self.ui_registry.items)
            and not manifest.ui_entry
        ):
            raise PluginValidationError(f"UI contribution requires ui_entry in {plugin_id}")

    def freeze(self) -> None:
        self.capability_registry.freeze()
        self.permission_registry.freeze()
        self.router_registry.freeze()
        self.job_registry.freeze()
        self.event_subscription_registry.freeze()
        self.migration_registry.freeze()
        self.ui_registry.freeze()
        self.surface_registry.freeze()
        self.cli_registry.freeze()
        self.client_operation_registry.freeze()
        self.pipeline_stage_registry.freeze()

    @property
    def routes(self) -> tuple[RouteContribution, ...]:
        return self.router_registry.items

    @property
    def routers(self) -> RouterRegistry:
        """Compatibility view for plugin tests and author tooling."""
        return self.router_registry

    @property
    def capabilities(self) -> dict[str, str]:
        return self.capability_registry.items

    @property
    def permissions(self) -> dict[str, str]:
        return self.permission_registry.items


@dataclass(frozen=True, slots=True)
class CompositionPlan:
    records: tuple[PluginRecord, ...]
    contributions: ContributionRegistry


def _satisfies_host(specifier: str, host_version: str) -> bool:
    """Evaluate the versioned host requirement without major-only comparisons."""
    return _satisfies_version(specifier, host_version, label="host")


class PluginManager:
    """Discover, validate, compose and lifecycle-manage Ronin plugins."""

    def __init__(self, *, host_version: str = "1.0.0", plugin_api: str = "1.0") -> None:
        self.host_version = host_version
        self.plugin_api = plugin_api
        self._records: dict[str, PluginRecord] = {}
        self._started = False
        self._started_ids: tuple[str, ...] = ()

    def compose(
        self,
        plugins: tuple[PluginRecord, ...],
        *,
        services: Mapping[str, object] | None = None,
        settings: Mapping[str, Mapping[str, object]] | None = None,
    ) -> CompositionPlan:
        if self._records:
            raise PluginValidationError("plugins have already been composed")
        records: dict[str, PluginRecord] = {}
        for record in plugins:
            manifest = record.manifest
            # Validate the complete public manifest before mutating manager
            # state or invoking third-party code.  Discovery validates entry
            # points too, but callers may compose records directly (including
            # the public testkit and server composition roots).
            manifest.validate()
            if manifest.id in records:
                raise PluginValidationError(f"duplicate plugin id: {manifest.id}")
            if manifest.plugin_api != self.plugin_api:
                raise PluginCompatibilityError(
                    f"{manifest.id} requires plugin API {manifest.plugin_api}, "
                    f"host has {self.plugin_api}"
                )
            if not _satisfies_host(manifest.host_requires, self.host_version):
                raise PluginCompatibilityError(
                    f"{manifest.id} is incompatible with host {self.host_version}"
                )
            records[manifest.id] = record
        graph = {
            item.manifest.id: {dependency.plugin_id for dependency in item.manifest.dependencies}
            for item in plugins
        }
        missing = sorted(
            {dependency for deps in graph.values() for dependency in deps} - set(graph)
        )
        if missing:
            raise PluginValidationError(f"missing plugin dependencies: {', '.join(missing)}")
        for plugin_id, record in records.items():
            for dependency in record.manifest.dependencies:
                dependency_record = records[dependency.plugin_id]
                if not _satisfies_version(
                    dependency.version,
                    dependency_record.manifest.version,
                    label=f"dependency {dependency.plugin_id}",
                ):
                    raise PluginCompatibilityError(
                        f"{plugin_id} requires {dependency.plugin_id} {dependency.version}; "
                        f"installed {dependency_record.manifest.version}"
                    )
        order: list[str] = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(plugin_id: str) -> None:
            if plugin_id in visiting:
                raise PluginValidationError("plugin dependency cycle")
            if plugin_id in visited:
                return
            visiting.add(plugin_id)
            for dependency in sorted(graph[plugin_id]):
                visit(dependency)
            visiting.remove(plugin_id)
            visited.add(plugin_id)
            order.append(plugin_id)

        for plugin_id in sorted(graph):
            visit(plugin_id)
        registry = ContributionRegistry()
        composed: list[PluginRecord] = []
        for plugin_id in order:
            record = records[plugin_id]
            for capability in record.manifest.capabilities:
                registry.add_capability(capability, plugin_id)
            for permission in record.manifest.permissions:
                registry.add_permission(permission, plugin_id)
            record.plugin.register(
                PluginContext(
                    plugin_id,
                    registry,
                    services or {},
                    (settings or {}).get(plugin_id, {}),
                )
            )
            registry.validate_manifest(record.manifest)
            for stage in registry.pipeline_stage_registry.items:
                if stage.plugin_id != plugin_id:
                    continue
                if record.distribution_version != stage.plugin_version:
                    raise PluginValidationError(
                        f"pipeline stage {stage.stage_id} must pin the installed plugin version"
                    )
                if record.artifact_hash != stage.distribution_digest:
                    raise PluginValidationError(
                        f"pipeline stage {stage.stage_id} must pin the installed plugin distribution"
                    )
            composed.append(
                PluginRecord(
                    record.manifest,
                    record.plugin,
                    record.source,
                    PluginState.REGISTERED,
                    None,
                    record.distribution,
                    record.distribution_version,
                    record.artifact_hash,
                )
            )
        registry.freeze()
        self._records = records
        return CompositionPlan(tuple(composed), registry)

    def start(self, plan: CompositionPlan) -> tuple[PluginRecord, ...]:
        if self._started:
            raise PluginValidationError("plugin manager is already started")
        started: list[PluginRecord] = []
        active: list[PluginRecord] = []
        for record in plan.records:
            try:
                record.plugin.startup()
            except Exception as exc:
                cleanup_error: Exception | None = None
                try:
                    # Startup may have allocated a partial resource before
                    # failing.  Give the plugin one deterministic cleanup hook
                    # even when it is optional.
                    record.plugin.shutdown()
                except Exception as cleanup_exc:  # noqa: BLE001 - preserve startup failure
                    cleanup_error = cleanup_exc
                if record.manifest.critical:
                    for previous in reversed(active):
                        try:
                            previous.plugin.shutdown()
                        except Exception:  # noqa: S112
                            continue
                    self._started_ids = ()
                    self._started = False
                    failure = PluginLoadError(
                        f"critical plugin failed to start: {record.manifest.id}"
                    )
                    if cleanup_error is not None:
                        failure.add_note(
                            f"startup cleanup failed for {record.manifest.id}: {cleanup_error}"
                        )
                    raise failure from exc
                error = str(exc)
                if cleanup_error is not None:
                    error = f"{error}; startup cleanup failed: {cleanup_error}"
                started.append(
                    PluginRecord(
                        record.manifest,
                        record.plugin,
                        record.source,
                        PluginState.DEGRADED,
                        error,
                        record.distribution,
                        record.distribution_version,
                        record.artifact_hash,
                    )
                )
            else:
                active.append(record)
                started.append(
                    PluginRecord(
                        record.manifest,
                        record.plugin,
                        record.source,
                        PluginState.READY,
                        None,
                        record.distribution,
                        record.distribution_version,
                        record.artifact_hash,
                    )
                )
        self._started_ids = tuple(record.manifest.id for record in active)
        self._started = True
        return tuple(started)

    def stop(self, plan: CompositionPlan) -> None:
        if not self._started:
            return
        records = {record.manifest.id: record for record in plan.records}
        failures: list[tuple[str, Exception]] = []
        for plugin_id in reversed(self._started_ids):
            record = records[plugin_id]
            try:
                record.plugin.shutdown()
            except Exception as exc:  # noqa: BLE001 - cleanup must continue for every plugin
                failures.append((record.manifest.id, exc))
        self._started_ids = ()
        self._started = False
        if failures:
            plugin_id, failure = failures[0]
            raise PluginLoadError(f"plugin shutdown failed: {plugin_id}") from failure


__all__ = (
    "CompositionPlan",
    "CapabilityRegistry",
    "ContributionRegistry",
    "EventSubscription",
    "EventSubscriptionRegistry",
    "JobContribution",
    "JobRegistry",
    "MigrationContribution",
    "MigrationRegistry",
    "PluginCompatibilityError",
    "PluginContext",
    "PluginDependency",
    "PluginError",
    "PluginLoadError",
    "PluginManager",
    "PluginManifest",
    "PluginRecord",
    "PluginState",
    "PluginValidationError",
    "PipelineStageContribution",
    "PipelineStageContributionRegistry",
    "PermissionRegistry",
    "RouteContribution",
    "RouterRegistry",
    "UiContribution",
    "UiContributionRegistry",
    "RoninPlugin",
)
