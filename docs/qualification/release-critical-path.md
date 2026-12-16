# Public v1 release critical path

Observed on 2026-12-16 at `codex/consolidated-ronin` / `1fc9243ca24b655f727a07b4dfaf80ad848d9df9`.

## Current decision

Public v1 remains `NO-GO` and `release_ready=false`. The versioned capability
ledger reports 13 active qualification families, 1 qualified family, 0 of 10
promoted release gates closed, P11 `in_progress`, and P13 `blocked`.

## Blocking chain

1. Establish the exact release candidate and the policy-selected mandatory
   cases.
2. Complete the applicable qualification families, including the lanes that
   require provider or human approval.
3. Preserve each result in durable candidate-bound evidence. Current candidate
   receipts are structurally valid (68/68), but 50 referenced evidence paths
   are expired or unavailable temporary paths.
4. Rebuild and verify distribution artifacts, SBOM, provenance and licenses
   against the same candidate digest.
5. Re-run the release aggregator from a clean checkout and obtain the required
   human approvals. A green local status check does not satisfy this chain.

## Immediate executable work

- Keep `docs/qualification/candidate-receipt-audit-2026-12-16.json` as the
  derived audit inventory. It does not rewrite or delete historical receipts.
- Add focused regression coverage for the live runner's allowed skip titles,
  filtered selections, unknown skips and the RF3 multi-broker boundary.
- Inspect `tools/generate_release_case_inventory.py`,
  `tools/aggregate_release_evidence.py`, `tools/emit_release_evidence.py`,
  and `tools/verify_release_artifacts.py` before generating a candidate dossier.
- Repeat RF3 only if the candidate or its streaming dependencies change.

## Evidence boundary

The 50 broken references are historical temporary directories. They remain
reported as broken and do not become valid through the receipt manifest. The
RF3 result recorded in iteration 30 is bounded evidence for that candidate and
does not close a Public v1 gate.
