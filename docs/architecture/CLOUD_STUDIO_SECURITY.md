# Cloud Studio Security Review

## Scope

This review covers topology input, HCL import/export, snapshots, external process execution,
endpoint configuration, credentials, and packaged UI assets.

## Controls

| Area | Control | Status |
|---|---|---|
| HCL import | Scalar-only parser; no evaluation | Implemented |
| Resource input | Known property type validation | Implemented |
| Workspace paths | Unsafe traversal names rejected | Implemented |
| Snapshots | Atomic file replacement | Implemented |
| Terraform state | Separate configurable workspace root | Implemented |
| Process execution | Timeout and captured output | Implemented |
| Endpoint URLs | HTTP/HTTPS scheme allowlist | Implemented |
| Credentials | Mock values only in generated local config | Implemented |
| LocalStack token | Environment-only configuration | Implemented |
| Container isolation | Compose-local scope and explicit volumes | Documented |
| Workspace authorization | Canonical workspace_id query is authorized before plugin dispatch and reused for backend/snapshot selection | Implemented |

## Threats and mitigations

### Arbitrary HCL execution

The importer does not use an HCL evaluator or invoke Terraform. It accepts only known resource
blocks and scalar assignments.

### Path traversal

Workspace names are validated before being converted into snapshot filenames. Terraform roots
are explicit configuration, not derived from user-provided workspace strings.

### Workspace confusion

Cloud Studio does not infer authorization from the default workspace for an unscoped
request. Every route requires exactly one workspace_id query parameter; the control
plane authorizes that value, audits mutations against it, and forwards it unchanged to
the plugin. A body workspace field cannot override or disagree with the canonical query.
Cross-workspace requests are denied before the plugin can select a backend or snapshot.

### Command hanging

Terraform/OpenTofu subprocesses have a bounded timeout. Non-zero commands and timeouts become
explicit errors rather than unbounded API requests.

### Credential leakage

Local provider configuration uses mock credentials. Real tokens are read from process environment
only and are not included in manifests, fixtures, snapshots, or generated logs.

### Emulator parity

Cloud Studio reports backend health and documents compatibility. A local emulator must never be
treated as proof that a topology is safe for production cloud deployment.

## Release checklist

- Run all Cloud Studio tests.
- Run the web audit and Chromium E2E.
- Build the wheel and inspect entry points/assets.
- Scan generated artifacts for tokens and credentials.
- Verify Terraform state directories are ignored.
- Run the Floci smoke lifecycle when Docker is available.
