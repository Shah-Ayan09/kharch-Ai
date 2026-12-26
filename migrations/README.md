# Kharch Personal and Household rollout

## Existing PostgreSQL installation

Do not rely on a Render deploy to migrate existing tables. During a quiet
window, pause writes including SMS, verify a restorable backup and check
the target database and schema. Inspect both tables before applying scripts.

```sql
SELECT table_name, column_name, data_type, column_default, is_nullable
FROM information_schema.columns WHERE table_schema=current_schema()
AND table_name IN ('transactions','deleted_transactions','pool_events');
SELECT conrelid::regclass, conname, pg_get_constraintdef(oid)
FROM pg_constraint WHERE conrelid IN
('transactions'::regclass,'deleted_transactions'::regclass);
```

1. If the original tables lack direction and bucket, run
   `001_direction_bucket.sql` first. It assigns Personal debits to legacy
   rows. If partially migrated, reconcile the actual definitions first.
2. Run `002_pools.sql` before deploying the new handlers. It relaxes the
   Stage 1 rule requiring a debit bucket, removes the Personal default
   and creates the exact amount, snapshot flag and event ledger.
   Review any unexpected check names or definitions instead of bypassing
   the guard. Both scripts use transactions and a five-second lock timeout.
3. Apply `003_expense_details.sql` after 002 and before deploying the ledger UI.
   On installations already running 001 and 002, only 003 is needed.
   It adds nullable description fields and a nullable original_created_at
   timestamp for new trash entries. It does not rewrite historical data.
   Rows already in trash without a saved creation time use the restore time.
4. Recheck both schemas, row counts, categories and original REAL bytes.
   Deploy the matching code, verify reads and resume writes. Do not run old
   writers after this point. They cannot populate the new accounting fields.
   Empty database startup creates the final schema directly.
5. In Settings, enter the current bank amount and Household share once.
   Confirm all SMS up to that point have arrived and the bank value is current.

## Accounting boundary

A transaction gets its after_snapshot flag when first saved, regardless
of the SMS or manual date. A transaction-scoped advisory lock serializes
this with setup, moves, corrections, reassignment and trash operations.
Pending entries saved before setup are already covered by the snapshot.
Trash and restore copy both the flag and the exact amount. No pool decision
means no spending or balance effect until assigned.

New entries use Decimal and NUMERIC(18,2), with a REAL compatibility copy.
Legacy entries keep NULL exact_amount. Historical reports use the existing
REAL representation only as an approximation. No REAL enters the balances.
The ledger stores opening amounts, correction differences and equal and
opposite move deltas. Reverse a mistaken move once, then enter the right
amount. A correction is an adjustment at that moment. Subsequent edits to
counted transactions still affect the adjusted balance.

## Stage 1 reference (before 002)

The SQL is a manual migration for the original PostgreSQL tables. Before rollout,
inspect both tables and their constraints. If either column already exists from
another draft, compare it first. IF NOT EXISTS skips existing columns and cannot
repair an incompatible definition. Take a verified backup and schedule a quiet
window for exclusive table locks and check validation. Apply before switching
existing installations to the new trash handlers. Startup only creates missing
tables. No migration runs automatically.

Omitting both fields means a personal debit. An undecided credit must explicitly
provide direction 'credit' and SQL NULL for bucket. Category remains independent.

## Optional future reconciliation of historical amounts

Both amounts are REAL (single-precision floating point). Existing values may
already have lost decimal digits. A cast cannot recover them. Leave them intact.

1. Confirm currency, scale, range and rounding policy. Snapshot both tables
   and retain IDs, original values and float4send(amount) bytes for comparison.
2. Use a separate unconstrained NUMERIC staging table for historical reconciliation. Use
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
