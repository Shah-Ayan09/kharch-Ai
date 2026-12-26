# Kharch Stage 1

The SQL is a manual migration for the original PostgreSQL tables. Before rollout,
inspect both tables and their constraints. If either column already exists from
another draft, compare it first. IF NOT EXISTS skips existing columns and cannot
repair an incompatible definition. Take a verified backup and schedule a quiet
window for exclusive table locks and check validation. Apply before switching
existing installations to the new trash handlers. Startup only creates missing
tables. No migration runs automatically.

Omitting both fields means a personal debit. An undecided credit must explicitly
provide direction 'credit' and SQL NULL for bucket. Category remains independent.

## Later balance stage

Both amounts are REAL (single-precision floating point). Existing values may
already have lost decimal digits. A cast cannot recover them. Leave them intact.

1. Confirm currency, scale, range and rounding policy. Snapshot both tables
   and retain IDs, original values and float4send(amount) bytes for comparison.
2. Add nullable, unconstrained NUMERIC shadow columns to both tables. Use
   original bank records or receipts to reconcile exact decimals. Flag missing
   source data, nonfinite values, excess digits and discrepancies for review.
   Never automatically round a float into the new column.
3. During transition, use Decimal from original text and parameterized NUMERIC
   writes for all paths including trash and restore. Backfill in audited batches
   with concurrent changes captured or writes paused.
4. Compare each ID, row counts and exact totals against approved source records.
   Validate scale and range before enforcing precision. Test cutover and rollback
   on a copy. Switch reads only after reconciliation and retain the old columns
   and backup through the rollback window.
