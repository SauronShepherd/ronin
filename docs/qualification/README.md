# Qualification receipt audit scopes

The strict default audit covers every JSON receipt below
`docs/qualification/`, including retained historical daily records. It is
fail-closed and remains the authoritative historical-integrity diagnostic.

Current release work should also run the narrower candidate audit

```text
python -m tools.qualification_receipt_audit --scope candidates
```

The candidate scope checks only `docs/qualification/candidates/`. It does not
promote evidence or change the strict historical result. A candidate receipt
still fails the command when its schema, commit binding or referenced evidence
is invalid. Missing evidence directories under the operating-system temporary
directory therefore remain a release blocker until the evidence is restored,
the receipt is regenerated on the exact candidate, or the project adopts and
records a formal retention decision.

The available scopes are:

- `all` for the complete retained corpus, which is the default.
- `candidates` for current candidate receipts.
- `families` for family-level receipts.
- `daily` for daily receipts.

Historical receipts must not be deleted or rewritten to improve a metric.
Candidate qualification must always be bound to the exact source commit and
its evidence must remain available for independent verification.
