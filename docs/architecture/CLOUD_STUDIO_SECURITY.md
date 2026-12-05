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
| External response bounds | Incremental identity-encoded reads with separate success/error byte limits and total read deadline | Implemented |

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

### External response exhaustion

Cloud Studio does not decode an external backend response with an unbounded `read()`.
The client rejects oversized declared lengths before reading, counts chunked bytes, rejects
non-identity content encodings, applies separate success/error limits and enforces the
configured total read deadline before JSON decoding. The defaults are 1 MiB for success
responses and 64 KiB for error bodies; both are configurable through the Cloud Studio
environment and bounded to 100 MiB.

### Concurrent snapshot writes

Each snapshot write uses a unique temporary file in the target directory, flushes and
`fsync`s it, then atomically replaces the workspace JSON. Cleanup only removes the writer's
own temporary path, so concurrent writers cannot delete one another's in-flight file. The
defined conflict policy is last atomic replace wins and the resulting file is always a
complete JSON snapshot or the prior complete snapshot.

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
