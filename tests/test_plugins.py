from __future__ import annotations

import pytest
from studio_core import EnvironmentDefinition, EnvironmentId, WorkspaceId
from studio_core.plugins import (
    ContributionRegistry,
    PluginCompatibilityError,
    PluginDependency,
    PluginLoadError,
    PluginManager,
    PluginManifest,
    PluginRecord,
    PluginState,
    PluginValidationError,
    SurfaceContribution,
    SurfaceContributionRegistry,
    SurfaceOption,
    _satisfies_host,
)
from studio_orchestrator import Instant
from studio_plugin_workspaces import WorkspacesPlugin
from studio_runtime import discover_plugins


def test_plugin_manager_defaults_are_explicit_and_fresh() -> None:
    first = PluginManager()
    second = PluginManager()

    assert first.host_version == "1.0.0"
    assert first.plugin_api == "1.0"
    assert first._records == {}
    assert first._started is False
    assert first._records is not second._records


def test_community_plugin_composes_and_starts() -> None:
    manager = PluginManager(host_version="1.2.0", plugin_api="1.0")
    plan = manager.compose((__import_record(WorkspacesPlugin()),))

    assert plan.contributions.capabilities == {
        "workspaces.read": "com.sauronshepherd.ronin.workspaces",
        "workspaces.write": "com.sauronshepherd.ronin.workspaces",
    }
    assert [(route.method, route.path) for route in plan.contributions.routes] == [
        ("GET", "/v1/workspaces"),
        ("GET", "/v1/workspaces/{workspace_id}"),
        ("POST", "/v1/workspaces"),
        ("PUT", "/v1/workspaces/{workspace_id}"),
        ("POST", "/v1/workspaces/{workspace_id}/archive"),
        ("GET", "/v1/workspaces/{workspace_id}/environments"),
        ("POST", "/v1/workspaces/{workspace_id}/environments"),
        ("GET", "/v1/workspaces/{workspace_id}/environments/{environment_id}"),
        ("PUT", "/v1/workspaces/{workspace_id}/environments/{environment_id}"),
        ("POST", "/v1/workspaces/{workspace_id}/environments/{environment_id}/disable"),
        ("POST", "/v1/workspaces/{workspace_id}/environments/{environment_id}/enable"),
        ("POST", "/v1/workspaces/{workspace_id}/projects"),
        ("GET", "/v1/workspaces/{workspace_id}/projects/{project_id}"),
        ("PUT", "/v1/workspaces/{workspace_id}/projects/{project_id}"),
        ("DELETE", "/v1/workspaces/{workspace_id}/projects/{project_id}"),
        ("GET", "/v1/workspaces/{workspace_id}/projects"),
    ]
    assert [item.id for item in plan.contributions.cli_registry.items] == [
        "environments.create.v1",
        "environments.disable.v1",
        "environments.enable.v1",
        "environments.get.v1",
        "environments.list.v1",
        "environments.replace.v1",
        "projects.create.v1",
        "projects.delete.v1",
        "projects.get.v1",
        "projects.list.v1",
        "projects.replace.v1",
        "workspaces.archive.v1",
        "workspaces.create.v1",
        "workspaces.get.v1",
        "workspaces.list.v1",
        "workspaces.update.v1",
    ]
    assert [item.operation_id for item in plan.contributions.client_operation_registry.items] == [
        "environments.create.v1",
        "environments.disable.v1",
        "environments.enable.v1",
        "environments.get.v1",
        "environments.list.v1",
        "environments.replace.v1",
        "projects.create.v1",
        "projects.delete.v1",
        "projects.get.v1",
        "projects.list.v1",
        "projects.replace.v1",
        "workspaces.archive.v1",
        "workspaces.create.v1",
        "workspaces.get.v1",
        "workspaces.list.v1",
        "workspaces.update.v1",
    ]
    assert plan.contributions.permissions == {
        "workspaces:read": "com.sauronshepherd.ronin.workspaces",
        "workspaces:write": "com.sauronshepherd.ronin.workspaces",
        "projects:read": "com.sauronshepherd.ronin.workspaces",
        "projects:write": "com.sauronshepherd.ronin.workspaces",
    }
    states = manager.start(plan)
    assert states[0].state is PluginState.READY
    manager.stop(plan)


def test_duplicate_routes_are_rejected() -> None:
    first = __import_record(WorkspacesPlugin())
    second_plugin = WorkspacesPlugin()
    second_plugin.manifest = PluginManifest(
        id="com.example.other",
        name=second_plugin.manifest.name,
        version=second_plugin.manifest.version,
        plugin_api=second_plugin.manifest.plugin_api,
        host_requires=second_plugin.manifest.host_requires,
        capabilities=("other.read",),
        permissions=("other:read",),
    )
    second_plugin.register = lambda context: context.contributions.add_route(
        "GET", "/v1/workspaces", context.plugin_id, lambda: [], permission="other:read"
    )
    second = __import_record(second_plugin)
    with pytest.raises(PluginValidationError, match=r"^route collision:"):
        PluginManager().compose((first, second))


def test_route_requires_manifest_permission() -> None:
    plugin = WorkspacesPlugin()
    original_register = plugin.register

    def register_without_permission(context):
        original_register(context)
        context.contributions.add_route(
            "GET", "/v1/invalid", context.plugin_id, lambda: [], permission="other:read"
        )

    plugin.register = register_without_permission
    with pytest.raises(PluginValidationError, match=r"^route permission '.*' is not declared by "):
        PluginManager().compose((__import_record(plugin),))


def test_missing_dependency_is_rejected() -> None:
    plugin = WorkspacesPlugin()
    plugin.manifest = PluginManifest(
        id=plugin.manifest.id,
        name=plugin.manifest.name,
        version=plugin.manifest.version,
        plugin_api=plugin.manifest.plugin_api,
        host_requires=plugin.manifest.host_requires,
        dependencies=(PluginDependency("com.example.missing"),),
    )
    with pytest.raises(PluginValidationError, match=r"^missing plugin dependencies:"):
        PluginManager().compose((__import_record(plugin),))


def test_failed_composition_is_atomic_and_can_be_retried() -> None:
    valid = __import_record(WorkspacesPlugin())
    invalid_plugin = WorkspacesPlugin()
    invalid_plugin.manifest = PluginManifest(
        id="com.example.invalid",
        name=invalid_plugin.manifest.name,
        version=invalid_plugin.manifest.version,
        plugin_api=invalid_plugin.manifest.plugin_api,
        dependencies=(PluginDependency("com.example.missing"),),
    )
    manager = PluginManager()

    with pytest.raises(PluginValidationError, match=r"^missing plugin dependencies:"):
        manager.compose((valid, __import_record(invalid_plugin)))

    assert manager._records == {}
    plan = manager.compose((valid,))
    assert [record.manifest.id for record in plan.records] == [valid.manifest.id]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"id": "Bad.Plugin"}, "invalid plugin id"),
        ({"name": ""}, "incomplete manifest"),
        ({"edition": "enterprise"}, "invalid edition"),
        ({"isolation": "remote"}, "invalid isolation"),
        ({"capabilities": ("same", "same")}, "duplicate capability"),
        ({"permissions": ("same:read", "same:read")}, "duplicate permission"),
        ({"permissions": ("missing-namespace",)}, "permissions must use namespace:name"),
        (
            {
                "dependencies": (
                    PluginDependency("com.example.dep"),
                    PluginDependency("com.example.dep"),
                )
            },
            "duplicate dependency",
        ),
        ({"job_types": ("job", "job")}, "duplicate job type"),
    ],
)
def test_manifest_validation_rejects_invalid_contracts(
    changes: dict[str, object], message: str
) -> None:
    manifest = PluginManifest(
        id="com.example.plugin",
        name="Example",
        version="1.0.0",
        plugin_api="1.0",
    )
    updated = {field: getattr(manifest, field) for field in manifest.__dataclass_fields__}
    updated.update(changes)
    with pytest.raises(PluginValidationError, match=message):
        PluginManifest(**updated).validate()


def test_incompatible_api_is_rejected() -> None:
    plugin = WorkspacesPlugin()
    plugin.manifest = PluginManifest(
        id=plugin.manifest.id,
        name=plugin.manifest.name,
        version=plugin.manifest.version,
        plugin_api="2.0",
    )
    with pytest.raises(PluginCompatibilityError, match="plugin API"):
        PluginManager().compose((__import_record(plugin),))


def test_manager_validates_directly_composed_manifest_before_registration() -> None:
    class InvalidPlugin:
        manifest = PluginManifest(
            id="Bad.Plugin",
            name="Invalid",
            version="1.0.0",
            plugin_api="1.0",
        )
        registered = False

        def register(self, _context) -> None:
            self.registered = True

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            return None

    plugin = InvalidPlugin()
    with pytest.raises(PluginValidationError, match="invalid plugin id"):
        PluginManager().compose((__import_record(plugin),))
    assert plugin.registered is False


@pytest.mark.parametrize(
    ("specifier", "host", "expected"),
    [
        ("", "1.0.0", True),
        ("*", "1.0.0", True),
        (">=1,<2", "1.5.0", True),
        (">=2", "1.5.0", False),
        ("<1", "1.0.0", False),
        ("==1.0.0", "1.0.0", True),
        ("==1.0.0", "1.0.1", False),
    ],
)
def test_host_requirement_subset_is_evaluated_fail_closed(
    specifier: str, host: str, expected: bool
) -> None:
    assert _satisfies_host(specifier, host) is expected


def test_host_requirement_rejects_invalid_versions_and_specifiers() -> None:
    with pytest.raises(PluginCompatibilityError, match="invalid host version"):
        _satisfies_host(">=1", "unknown")
    with pytest.raises(PluginCompatibilityError, match="unsupported host requirement"):
        _satisfies_host("~=1.0", "1.0.0")


@pytest.mark.parametrize("host", ["", "x.0.0", "1"])
def test_host_requirement_parser_rejects_malformed_host_versions(host: str) -> None:
    if host == "1":
        assert _satisfies_host(">=1", host)
    else:
        with pytest.raises(PluginCompatibilityError, match="invalid host version"):
            _satisfies_host(">=1", host)


@pytest.mark.parametrize("specifier", [">=x", "<x", "!="])
def test_host_requirement_parser_rejects_malformed_requirement_components(specifier: str) -> None:
    with pytest.raises((PluginCompatibilityError, ValueError)):
        _satisfies_host(specifier, "1.0.0")


def test_host_requirement_checks_all_comma_separated_bounds() -> None:
    assert _satisfies_host(">=1,<2,==1.5.0", "1.5.0")
    assert not _satisfies_host(">=2,<3", "1.5.0")
    assert not _satisfies_host(">=1,<1", "1.5.0")


def test_host_requirement_compares_minor_versions_not_only_major_versions() -> None:
    assert not _satisfies_host(">=1.10", "1.2.0")
    assert _satisfies_host(">=1.2", "1.10.0")


def test_dependency_version_requirement_is_enforced_before_registration() -> None:
    class Plugin:
        def __init__(self, manifest: PluginManifest) -> None:
            self.manifest = manifest

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            return None

    dependency = Plugin(PluginManifest("com.example.base", "Base", "1.2.0", "1.0"))
    dependent = Plugin(
        PluginManifest(
            "com.example.app",
            "App",
            "1.0.0",
            "1.0",
            dependencies=(PluginDependency("com.example.base", ">=1.3,<2"),),
        )
    )

    with pytest.raises(PluginCompatibilityError, match="requires com.example.base"):
        PluginManager().compose(
            (
                PluginRecord(dependent.manifest, dependent, "test"),
                PluginRecord(dependency.manifest, dependency, "test"),
            )
        )


def test_compose_orders_dependencies_before_dependents() -> None:
    events: list[str] = []

    class Plugin:
        def __init__(self, plugin_id: str, dependencies: tuple[PluginDependency, ...] = ()) -> None:
            self.manifest = PluginManifest(
                id=plugin_id,
                name=plugin_id,
                version="1.0.0",
                plugin_api="1.0",
                dependencies=dependencies,
            )

        def register(self, _context) -> None:
            events.append(f"register:{self.manifest.id}")

        def startup(self) -> None:
            events.append(f"start:{self.manifest.id}")

        def shutdown(self) -> None:
            events.append(f"stop:{self.manifest.id}")

    dependency = Plugin("com.example.dependency")
    dependent = Plugin("com.example.dependent", (PluginDependency("com.example.dependency"),))
    manager = PluginManager()
    plan = manager.compose(
        (
            PluginRecord(dependent.manifest, dependent, "test"),
            PluginRecord(dependency.manifest, dependency, "test"),
        )
    )
    assert [record.manifest.id for record in plan.records] == [
        "com.example.dependency",
        "com.example.dependent",
    ]
    manager.start(plan)
    manager.stop(plan)
    assert events == [
        "register:com.example.dependency",
        "register:com.example.dependent",
        "start:com.example.dependency",
        "start:com.example.dependent",
        "stop:com.example.dependent",
        "stop:com.example.dependency",
    ]


def test_compose_rejects_duplicate_ids_and_dependency_cycles() -> None:
    class Plugin:
        def __init__(self, plugin_id: str, dependencies=()) -> None:
            self.manifest = PluginManifest(
                plugin_id, plugin_id, "1.0.0", "1.0", dependencies=dependencies
            )

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            return None

    first = Plugin("com.example.same")
    with pytest.raises(PluginValidationError, match="duplicate plugin id"):
        PluginManager().compose(
            (
                PluginRecord(first.manifest, first, "test"),
                PluginRecord(first.manifest, first, "test"),
            )
        )

    left = Plugin("com.example.left", (PluginDependency("com.example.right"),))
    right = Plugin("com.example.right", (PluginDependency("com.example.left"),))
    with pytest.raises(PluginValidationError, match="dependency cycle"):
        PluginManager().compose(
            (
                PluginRecord(left.manifest, left, "test"),
                PluginRecord(right.manifest, right, "test"),
            )
        )


def test_critical_start_failure_ignores_shutdown_failure_and_resets_manager() -> None:
    class First:
        manifest = PluginManifest("com.example.first", "First", "1.0.0", "1.0")

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            raise RuntimeError("cleanup failed")

    class Critical:
        manifest = PluginManifest("com.example.critical", "Critical", "1.0.0", "1.0", critical=True)

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            raise RuntimeError("startup failed")

        def shutdown(self) -> None:
            return None

    manager = PluginManager()
    plan = manager.compose(
        (
            PluginRecord(First.manifest, First(), "test"),
            PluginRecord(Critical.manifest, Critical(), "test"),
        )
    )
    with pytest.raises(PluginLoadError, match="critical plugin failed to start"):
        manager.start(plan)
    assert manager._started is False


def test_noncritical_startup_failure_is_degraded_and_manager_starts() -> None:
    plugin = WorkspacesPlugin()
    plugin.startup = lambda: (_ for _ in ()).throw(RuntimeError("optional unavailable"))
    manager = PluginManager()
    plan = manager.compose((__import_record(plugin),))
    result = manager.start(plan)

    assert result[0].state is PluginState.DEGRADED
    assert result[0].error == "optional unavailable"


def test_critical_startup_failure_rolls_back_previous_plugins() -> None:
    class FirstPlugin:
        manifest = PluginManifest("com.example.aaa", "First", "1.0.0", "1.0")

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            return None

    first = FirstPlugin()

    class CriticalPlugin:
        manifest = PluginManifest(
            id="com.example.critical",
            name="Critical",
            version="1.0.0",
            plugin_api="1.0",
            critical=True,
        )

        def register(self, _context) -> None:
            return None

        def shutdown(self) -> None:
            return None

    second = CriticalPlugin()
    shutdowns: list[str] = []
    first.shutdown = lambda: shutdowns.append("first")
    second.startup = lambda: (_ for _ in ()).throw(RuntimeError("fatal"))
    manager = PluginManager()
    plan = manager.compose(
        (PluginRecord(first.manifest, first, "test"), PluginRecord(second.manifest, second, "test"))
    )

    with pytest.raises(PluginLoadError, match="critical plugin failed to start"):
        manager.start(plan)
    assert shutdowns == ["first"]


def test_manager_rejects_double_start_and_stop_is_reverse_order() -> None:
    class LifecyclePlugin:
        def __init__(self, plugin_id: str) -> None:
            self.manifest = PluginManifest(plugin_id, plugin_id, "1.0.0", "1.0")

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            return None

    first = LifecyclePlugin("com.example.first")
    second = LifecyclePlugin("com.example.second")
    events: list[str] = []
    first.startup = lambda: events.append("start:first")
    second.startup = lambda: events.append("start:second")
    first.shutdown = lambda: events.append("stop:first")
    second.shutdown = lambda: events.append("stop:second")
    manager = PluginManager()
    plan = manager.compose(
        (PluginRecord(first.manifest, first, "test"), PluginRecord(second.manifest, second, "test"))
    )
    manager.start(plan)

    with pytest.raises(PluginValidationError, match="already started"):
        manager.start(plan)
    manager.stop(plan)
    assert events == ["start:first", "start:second", "stop:second", "stop:first"]


def test_optional_start_failure_is_cleaned_once_and_not_stopped_again() -> None:
    events: list[str] = []

    class Plugin:
        manifest = PluginManifest("com.example.optional", "Optional", "1.0.0", "1.0")

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            events.append("start")
            raise RuntimeError("unavailable")

        def shutdown(self) -> None:
            events.append("stop")

    manager = PluginManager()
    plan = manager.compose((PluginRecord(Plugin.manifest, Plugin(), "test"),))
    manager.start(plan)
    manager.stop(plan)

    assert events == ["start", "stop"]


def test_manager_shutdown_attempts_all_plugins_before_reporting_failure() -> None:
    shutdowns: list[str] = []

    class FailingPlugin:
        def __init__(self, plugin_id: str) -> None:
            self.manifest = PluginManifest(plugin_id, plugin_id, "1.0.0", "1.0")

        def register(self, _context) -> None:
            return None

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            shutdowns.append(self.manifest.id)
            raise RuntimeError(self.manifest.id)

    first = FailingPlugin("com.example.first")
    second = FailingPlugin("com.example.second")
    manager = PluginManager()
    plan = manager.compose(
        (PluginRecord(first.manifest, first, "test"), PluginRecord(second.manifest, second, "test"))
    )
    manager.start(plan)

    with pytest.raises(PluginLoadError, match="plugin shutdown failed: com.example.second"):
        manager.stop(plan)
    assert shutdowns == ["com.example.second", "com.example.first"]
    assert manager._started is False


def test_discovery_loads_entry_points_in_deterministic_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class EntryPoint:
        def __init__(self, name: str, plugin: WorkspacesPlugin) -> None:
            self.name = name
            self.plugin = plugin

        def load(self):
            return lambda: self.plugin

        def __str__(self) -> str:
            return f"test:{self.name}"

    entries = [EntryPoint("zeta", WorkspacesPlugin()), EntryPoint("alpha", WorkspacesPlugin())]

    class EntryPoints:
        def select(self, *, group: str):
            assert group == "ronin.plugins.v1"
            return entries

    monkeypatch.setattr("studio_runtime.importlib.metadata.entry_points", lambda: EntryPoints())
    records = discover_plugins()

    assert [record.source for record in records] == ["test:alpha", "test:zeta"]


def test_optional_start_failure_is_degraded() -> None:
    plugin = WorkspacesPlugin()
    plugin.startup = lambda: (_ for _ in ()).throw(RuntimeError("dependency unavailable"))
    manager = PluginManager()
    plan = manager.compose((__import_record(plugin),))

    states = manager.start(plan)

    assert states[0].state is PluginState.DEGRADED
    assert states[0].error == "dependency unavailable"


def test_workspace_plugin_delegates_to_injected_service() -> None:
    class Workspace:
        id = "local"
        name = "Local"
        description = "development"
        state = "active"

    class Service:
        def list(self):
            return (Workspace(),)

    plugin = WorkspacesPlugin()
    manager = PluginManager()
    plan = manager.compose((__import_record(plugin),), services={"workspace_service": Service()})
    manager.start(plan)

    assert plugin.list_workspaces() == [
        {
            "id": "local",
            "name": "Local",
            "description": "development",
            "state": "active",
        }
    ]
    manager.stop(plan)


def test_environment_plugin_mutations_pass_canonical_instants() -> None:
    class EnvironmentService:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.environment = EnvironmentDefinition(EnvironmentId("local"), "Local")

        def create(self, workspace_id, environment, *, now):
            assert workspace_id == WorkspaceId("default")
            Instant(str(now))
            self.calls.append("create")
            self.environment = environment
            return environment

        def replace(self, workspace_id, environment, *, now):
            assert workspace_id == WorkspaceId("default")
            Instant(str(now))
            self.calls.append("replace")
            self.environment = environment
            return environment

        def disable(self, workspace_id, environment_id, *, now):
            assert workspace_id == WorkspaceId("default")
            assert environment_id == EnvironmentId("local")
            Instant(str(now))
            self.calls.append("disable")
            self.environment = EnvironmentDefinition(environment_id, "Local", state="disabled")
            return self.environment

        def enable(self, workspace_id, environment_id, *, now):
            assert workspace_id == WorkspaceId("default")
            assert environment_id == EnvironmentId("local")
            Instant(str(now))
            self.calls.append("enable")
            self.environment = EnvironmentDefinition(environment_id, "Local")
            return self.environment

    plugin = WorkspacesPlugin()
    plugin.started = True
    service = EnvironmentService()
    plugin._environment_service = service
    definition = {"id": "local", "name": "Local", "description": "", "state": "active"}

    plugin.create_environment("default", body=definition)
    plugin.replace_environment("default", "local", body=definition)
    plugin.disable_environment("default", "local")
    plugin.enable_environment("default", "local")

    assert service.calls == ["create", "replace", "disable", "enable"]


def test_surface_contributions_are_sorted_and_collision_safe() -> None:
    registry = SurfaceContributionRegistry()
    registry.add(
        SurfaceContribution(
            id="com.example.z.inspect",
            plugin_id="com.example.z",
            namespace="z",
            command="inspect",
            operation_id="z.inspect.v1",
            capability="z:read",
            permission="z:read",
            options=(SurfaceOption("limit", {"type": "integer"}),),
            path="/v1/z/inspect",
        )
    )
    registry.add(
        SurfaceContribution(
            id="com.example.a.inspect",
            plugin_id="com.example.a",
            namespace="a",
            command="inspect",
            operation_id="a.inspect.v1",
            capability="a:read",
            permission="a:read",
            path="/v1/a/inspect",
        )
    )

    assert [item.id for item in registry.items] == [
        "com.example.a.inspect",
        "com.example.z.inspect",
    ]
    with pytest.raises(PluginValidationError, match="surface command collision"):
        registry.add(
            SurfaceContribution(
                id="com.example.a.other",
                plugin_id="com.example.a",
                namespace="a",
                command="inspect",
                operation_id="a.other.v1",
                capability="a:read",
                permission="a:read",
                path="/v1/a/inspect",
            )
        )


def test_surface_contribution_rejects_duplicate_options() -> None:
    with pytest.raises(PluginValidationError, match="duplicate surface option"):
        SurfaceContribution(
            id="com.example.inspect",
            plugin_id="com.example",
            namespace="example",
            command="inspect",
            operation_id="example.inspect.v1",
            capability="example:read",
            permission="example:read",
            options=(
                SurfaceOption("format", {"type": "string"}),
                SurfaceOption("format", {"type": "string"}),
            ),
            path="/v1/example/inspect",
        ).validate()


def test_surface_requires_owned_capability_and_permission() -> None:
    registry = ContributionRegistry()
    registry.add_capability("example.read", "com.example")
    registry.add_permission("example:read", "com.example")
    contribution = SurfaceContribution(
        id="com.example.inspect",
        plugin_id="com.other",
        namespace="example",
        command="inspect",
        operation_id="example.inspect.v1",
        capability="example.read",
        permission="example:read",
        path="/v1/example/inspect",
    )
    with pytest.raises(PluginValidationError, match="surface capability"):
        registry.add_surface(contribution)


def __import_record(plugin: WorkspacesPlugin, *, plugin_id: str | None = None):
    from studio_core.plugins import PluginRecord

    if plugin_id is not None:
        manifest = plugin.manifest
        plugin.manifest = PluginManifest(
            id=plugin_id,
            name=manifest.name,
            version=manifest.version,
            plugin_api=manifest.plugin_api,
            host_requires=manifest.host_requires,
            edition=manifest.edition,
            capabilities=manifest.capabilities,
            permissions=manifest.permissions,
        )
    return PluginRecord(plugin.manifest, plugin, "test")


def test_plugin_manager_forwards_services_and_plugin_settings() -> None:
    captured: dict[str, object] = {}

    class Plugin:
        manifest = PluginManifest(
            id="example.context",
            name="Context",
            version="1.0.0",
            plugin_api="1.0",
        )

        def register(self, context) -> None:
            captured["services"] = context.services
            captured["settings"] = context.settings
            captured["plugin_id"] = context.plugin_id

        def startup(self) -> None:
            return None

        def shutdown(self) -> None:
            return None

    services = {"store": object()}
    settings = {"enabled": True}
    plan = PluginManager().compose(
        (PluginRecord(Plugin.manifest, Plugin(), "test"),),
        services=services,
        settings={"example.context": settings},
    )

    assert captured == {
        "services": services,
        "settings": settings,
        "plugin_id": "example.context",
    }
    with pytest.raises(TypeError):
        captured["services"]["new"] = object()  # type: ignore[index]
    with pytest.raises(TypeError):
        captured["settings"]["new"] = object()  # type: ignore[index]
    assert plan.records[0].state is PluginState.REGISTERED
