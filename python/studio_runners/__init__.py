"""Runtime adapter boundaries for provider-neutral execution discovery and execution."""

from .broker import (
    BrokerClient,
    BrokerContainerKernelExecutor,
    BrokerExecutorConfig,
    BrokerProtocolError,
    BrokerRequestError,
)
from .container import (
    AsyncioCommandRunner,
    CancellableCommandRunner,
    CleanupObservation,
    CommandOutcome,
    ContainerExecutionLimits,
    ContainerExecutorConfig,
    DockerContainerKernelExecutor,
    ExecutionEvidenceStore,
)
from .discovery import (
    RuntimeDiscoveryAdapter,
    RuntimeDiscoveryIssue,
    RuntimeDiscoveryReport,
    RuntimeDiscoveryResult,
    discover_runtime_profiles,
)
from .evidence import PortableLocalExecutionEvidenceStore

LocalExecutionEvidenceStore = PortableLocalExecutionEvidenceStore

__all__ = (
    "AsyncioCommandRunner",
    "BrokerClient",
    "BrokerContainerKernelExecutor",
    "BrokerExecutorConfig",
    "BrokerProtocolError",
    "BrokerRequestError",
    "CancellableCommandRunner",
    "CleanupObservation",
    "CommandOutcome",
    "ContainerExecutionLimits",
    "ContainerExecutorConfig",
    "DockerContainerKernelExecutor",
    "ExecutionEvidenceStore",
    "LocalExecutionEvidenceStore",
    "PortableLocalExecutionEvidenceStore",
    "RuntimeDiscoveryAdapter",
    "RuntimeDiscoveryIssue",
    "RuntimeDiscoveryReport",
    "RuntimeDiscoveryResult",
    "discover_runtime_profiles",
)
