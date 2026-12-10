# Cloud Studio

Cloud Studio is the community plugin for designing and emulating cloud topologies locally.

## Architecture

The topology (`CloudTopology`) is the stable contract shared by the visual editor, the
in-memory emulator, external emulators, and Terraform export. `EmulatorBackend` is the
intermediate abstraction. It currently supports `in-memory`, `floci`, and `localstack`.
Floci is the supported OSS runtime behind this contract; the core plugin does not import cloud SDKs or connect to cloud providers. The first vertical slice supports
S3, Lambda, SQS, and DynamoDB resource types.

The UI should use the catalog endpoint to render a palette and serialize canvas nodes/edges
to the topology endpoint. React Flow is a suitable optional frontend implementation.

**AWS Emulator reference decision (2026-11-13):** the official AWS Emulator is
the second reference, not an implemented Ronin backend. Floci remains the
external qualification backend, `in-memory` remains the default and LocalStack
remains optional. Promotion ahead of Floci is blocked pending complete
mandatory conformance, zero required skips, no regressions, rollback evidence,
and maintainer approval. See
[CLOUD_STUDIO_AWS_EMULATOR_ADOPTION.md](CLOUD_STUDIO_AWS_EMULATOR_ADOPTION.md).

## Running an external backend

Start `examples/cloud-studio/compose.floci.yaml` and set
`RONIN_CLOUD_STUDIO_BACKEND=floci`. Provider-specific cloud credentials are not accepted
by Ronin OSS; the emulator endpoint is the only external dependency of this feature.

The plugin reads `RONIN_CLOUD_STUDIO_ENDPOINT` when present. Terraform output contains the
AWS provider endpoint overrides, so the same generated configuration can be used with
Terraform or OpenTofu against localhost. External HTTP endpoints must use HTTPS and are
resolved and pinned per request; loopback/private/link-local/reserved destinations are
blocked by default. Local emulator qualification uses the explicit
`allow_private_network=True` profile, and the plugin exposes the equivalent
`RONIN_CLOUD_STUDIO_ALLOW_PRIVATE_NETWORK=true` opt-in for trusted local networks.
External JSON responses are read incrementally with a 1 MiB success limit and a
64 KiB error-body limit by default. Configure them with
`RONIN_CLOUD_STUDIO_MAX_RESPONSE_BYTES` and `RONIN_CLOUD_STUDIO_MAX_ERROR_BYTES`;
declared `Content-Length`, unsupported content encodings, oversized chunked bodies and
slow total reads fail closed before JSON decoding.

Snapshots are stored as atomic JSON files under `RONIN_CLOUD_STUDIO_SNAPSHOTS` (default
`.ronin/cloud-studio`) and are addressed by workspace name through the snapshot API routes.
Every Cloud Studio route requires exactly one canonical `workspace_id` query parameter.
The control plane authorizes that value and forwards the same query unchanged to the
plugin; the plugin uses it for backend and snapshot selection. A body `workspace` or
`workspace_id`, when present for compatibility, must match the canonical query value.
The browser editor can also import and download standalone topology JSON files.
`tools/cloud_studio_web_audit.mjs` provides a browserless local audit for required controls,
accessibility attributes, interaction handlers, and JavaScript syntax.
`tools/cloud_studio_e2e.py` runs a real Chromium headless smoke test covering drag/drop,
zoom, inspector editing, auto-layout, and JSON download.
Edges are rendered in an SVG overlay and auto-layout places resources in dependency columns;
positions are serialized in imported/exported topology JSON.

## API surface

| Method | Route | Purpose |
|---|---|---|
| GET | `/v1/cloud-studio/catalog?workspace_id={workspace_id}` | Resource catalog for the palette |
| GET | `/v1/cloud-studio/backend?workspace_id={workspace_id}` | Backend health/readiness |
| POST | `/v1/cloud-studio/validate?workspace_id={workspace_id}` | Validate a topology |
| POST | `/v1/cloud-studio/plan?workspace_id={workspace_id}` | Compute local plan |
| POST | `/v1/cloud-studio/apply?workspace_id={workspace_id}` | Apply to the selected backend |
| GET | `/v1/cloud-studio/refresh?workspace_id={workspace_id}` | Read current emulator state |
| POST | `/v1/cloud-studio/destroy?workspace_id={workspace_id}` | Destroy local state |
| POST | `/v1/cloud-studio/terraform?workspace_id={workspace_id}` | Generate provider configuration and HCL |
| POST/GET | `/v1/cloud-studio/snapshots?workspace_id={workspace_id}` | Save/load workspace snapshots |
| POST | `/v1/cloud-studio/import?workspace_id={workspace_id}` | Import the safe scalar HCL subset |

## Compatibility matrix

| Resource | In-memory | Floci | LocalStack |
|---|---:|---:|---:|
| S3 bucket | yes | yes | yes |
| Lambda function | yes | yes | yes |
| SQS queue | yes | yes | yes |
| DynamoDB table | yes | yes | yes |

The catalog exposes the same matrix and property schemas to the visual inspector. Unknown
properties remain forward-compatible, while known properties are type-checked before HCL
generation.

The checked-in smoke fixture under `examples/cloud-studio/terraform` can be run against the
Floci compose service with `terraform init`, `terraform validate`, and `terraform apply`.
The smoke run has been verified end-to-end with Floci 2.1.0 and `hashicorp/aws` 6.65.0,
including `terraform destroy`; the final state was empty.

External Terraform workspaces accept `TF_PLUGIN_CACHE_DIR` to reuse a local provider
cache. Commands have bounded timeouts and return captured stdout/stderr on non-zero exit;
timeouts raise an explicit error instead of leaving the API request hanging indefinitely.

The supported external emulator backend is selected with `RONIN_CLOUD_STUDIO_BACKEND=floci`.
`RONIN_CLOUD_STUDIO_TERRAFORM_ROOT` isolates Terraform files and state from snapshot files.
Set `RONIN_CLOUD_STUDIO_IAC=tofu` to use OpenTofu instead of Terraform; both binaries use
the same provider-compatible HCL contract. Workspace names reject traversal characters and
are stored in separate snapshot/state paths.
Against a healthy Floci container, the plugin API has been verified with return code 0 for
`plan`, `apply`, and `destroy`.

Terraform integration is intentionally export-first in v0.1. A later `terraform-provider-cloud-studio`
binary should speak Terraform's provider RPC protocol and delegate CRUD to the same emulator
port. This keeps Terraform's separate-process isolation and avoids embedding Go/RPC concerns
in Ronin's Python host.

## Safety and scope

In-memory emulation is deterministic and local-only for unit tests. Floci is the required
OSS qualification backend and is local-only. Ronin makes no cloud-provider connectivity
or provider-parity claim; provider-specific adapters are out of scope for this project.
