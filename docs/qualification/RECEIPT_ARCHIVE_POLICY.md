# Qualification receipt archive policy

## Purpose

Qualification receipts are evidence records, not release claims by themselves.
This policy separates current candidate evidence from historical diagnostic
records while preserving the original bytes and their audit trail.

## Scopes

### Current candidate scope

Only receipts under `docs/qualification/candidates/` using
`ronin.candidate-receipt/v1` may participate in a candidate release bundle.
Every referenced artifact must be present, hashable and bound to the same
candidate SHA. A candidate receipt with missing evidence remains invalid.

### Historical scope

Receipts under `daily/`, `handoffs/` and historical family records are retained
for context. They may be classified as `historical_unverified` when their
external evidence is no longer available, but this classification never turns
the receipt into a pass and never closes a release gate.

### Legacy scope

Receipts without a schema, malformed JSON or unsupported schemas remain invalid.
They are not migrated by rewriting their original files. A future migration may
produce a separate derived manifest, but it must retain the original path,
digest, classification, source SHA when known and reason for exclusion.

## Required audit behavior

`python -m tools.qualification_receipt_audit` must:

- fail non-zero for invalid JSON, missing/unsupported schemas, missing local
  references, unresolved SHAs or invalid candidate receipts;
- report counts separately for valid, invalid, legacy, schema errors, broken
  references and unresolved SHAs;
- never treat a missing external path as a successful test result;
- never rewrite or delete a historical receipt;
- remain deterministic for the same checkout and corpus.

The current audit is intentionally red: it finds legacy records and historical
evidence that are not portable into this checkout. The corpus may be archived
only after a maintainer approves the retention manifest and its storage
location. Until then, `NO-GO` is the authoritative release state.

The derived manifest can be produced with:

```text
python -m tools.qualification_receipt_audit \
  --archive-manifest .tmp/qualification-receipt-archive-manifest.json
```

The manifest records original receipt digests and classifications but is marked
`proposed_pending_maintainer_approval`; producing it never changes the audit
exit code and never promotes an invalid receipt.

## Archive procedure

1. Freeze the corpus and compute a SHA-256 for every original receipt.
2. Generate a separate manifest containing path, receipt digest, schema,
   candidate/source SHA, date, classification and reason.
3. Store the manifest and original receipts in an immutable retention location.
4. Verify the manifest from a clean checkout.
5. Keep current candidate receipts in the release scope; do not make an
   archive exclusion an implicit pass.
6. Record the maintainer decision and retention location in the candidate
   handoff.
