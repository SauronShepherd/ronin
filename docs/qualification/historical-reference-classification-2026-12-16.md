# Historical receipt reference classification

This document records the fail-closed classification produced by
`python -m tools.qualification_receipt_audit --scope candidates` on 2026-12-16.

The audit analyzed 68 candidate receipts: 68 receipt documents are schema-valid,
0 have unresolved candidate SHAs, and 50 historical evidence references are not
available at their recorded paths. The derived manifest is
`candidate-receipt-audit-2026-12-16.json`.

The 50 missing references are not reattributed to newer runs:

- 22 candidate receipts are `candidate_invalid` because their recorded evidence
  directories/files are absent. They require either durable archive restoration
  or a new candidate-bound qualification; a new run cannot retroactively repair
  the old receipt.
- The remaining historical references belong to retained historical/legacy
  material and remain audit-visible as missing or unsupported rather than being
  promoted to current evidence.

The current candidate corpus remains usable: 46 candidate receipts are valid,
and the audit reports 68 valid candidate receipt documents overall. This
classification does not close P11/P13, approve licenses, or promote a release;
those gates require the documented human/provider decisions and durable evidence
retention.
