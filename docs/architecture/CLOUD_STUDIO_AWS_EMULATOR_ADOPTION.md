# Cloud Studio - AWS Emulator as secondary reference

**Decision:** 2026-11-13. **Status:** documented reference; runtime **missing**.

## Non-regression baseline

- Keep `in-memory` as default and Floci as the proven external qualification backend.
- Keep Floci Compose, S3/ML tests, Terraform tests and current CI intact.
- LocalStack remains optional. Do not advertise new resource capabilities yet.
- AWS Emulator is for development/CI, not production or security certification.

## Phases, dependencies and completion gates

### AWS-0 - decision (documented)

The `EmulatorBackend` and `CloudTopology` contracts are unchanged. These
documents record Floci retention and a secondary candidate; no runtime or
provider qualification is claimed, and no existing task is closed by this
documentation alone.

### AWS-1 - local boot and trust (missing)

Pin the official release/checksum, restrict host networking to loopback, use
`EMULATOR_TELEMETRY=off` in tests, verify TLS certificates without disabling
validation globally, and pass health and teardown checks without an AWS account
or outbound AWS endpoints. Review heavyweight builds, TLS, volatile state and
dependency licenses.

### AWS-2 - backend adapter (missing)

Reuse the existing `EmulatorBackend`, `CloudTopology`, Terraform exporter and
Cloud Studio lifecycle. Support an optional
`RONIN_CLOUD_STUDIO_BACKEND=aws-emulator` only after AWS-1, with a safe endpoint,
ephemeral mock credentials, bounded timeouts and explicit unsupported
operations. Do not silently reuse Floci authentication assumptions.

### AWS-3 - conformance (missing)

Compare S3 read/write/retry/cleanup, SQS send/receive/ack, DynamoDB conditional
operations, Lambda invocation/events and Terraform/OpenTofu
plan/apply/refresh/destroy where supported. Record exact SHA, image/package
digests, versions, expected effects, negative errors, recovery and mandatory
skip counts. AWS-emulated behavior is not evidence for real AWS or a vendor
migration.

### AWS-4 - possible replacement (blocked)

Promote AWS Emulator over Floci only after 100% of mandatory Floci-passing
scenarios pass with zero required skips/failures on the same Ronin SHA,
including negative, restart, cleanup, idempotency and Terraform behavior;
resource budgets and network isolation pass; rollback to Floci is proven; and
maintainers approve the change in a separate PR/ADR. Failure preserves Floci.

### AWS-VER - independent qualification (missing)

Add a separate CI lane, qualification receipts, license/NOTICE review and
supply-chain/reproducibility checks. Preserve Floci CI and evidence, and make
no claim about AWS production security.

## Mandatory completion protocol

For every phase: define scope, implement, test, correct and rerun if needed,
commit/push only after PASS, verify remote CI, and report the accepted scope
separately from Public v1 release qualification. This decision does not change
the current release gates or their `NO-GO` state.

Sources: <https://github.com/aws/aws-emulator>,
<https://github.com/aws/aws-emulator/releases>, and
<https://docs.aws.amazon.com/emulator/latest/userguide/what-is-service.html>.
Review upstream CC0-1.0 and Apache-2.0 (`vendor/`) licensing before any
redistribution.
