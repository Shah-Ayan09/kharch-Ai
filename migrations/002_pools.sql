-- Manual, after 001. Verify the named constraints against the original
-- Stage 1 definitions before running. No UPDATE or conversion of old REALs.
BEGIN;
SET LOCAL lock_timeout = '5s';
-- These generic names can also be generated for unrelated table checks.
-- Fail closed if they differ or the Stage 1 check has another name.
DO $guard$
DECLARE
    c record;
BEGIN
    FOR c IN
        SELECT conrelid::regclass AS relation, conname,
               pg_get_expr(conbin, conrelid) AS expression
        FROM pg_constraint
        WHERE conrelid IN ('transactions'::regclass, 'deleted_transactions'::regclass)
          AND contype = 'c'
    LOOP
        IF (c.conname = c.relation::text || '_check')
           <> (c.expression = '((direction = ''credit''::text) OR (bucket IS NOT NULL))') THEN
            RAISE EXCEPTION 'Review unexpected constraint % on %', c.conname, c.relation;
        END IF;
    END LOOP;
END
$guard$;

ALTER TABLE transactions
    DROP CONSTRAINT IF EXISTS transactions_check,
    ALTER COLUMN bucket DROP DEFAULT,
    ADD COLUMN IF NOT EXISTS exact_amount NUMERIC(18,2) CHECK (exact_amount > 0),
    ADD COLUMN IF NOT EXISTS after_snapshot BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE deleted_transactions
    DROP CONSTRAINT IF EXISTS deleted_transactions_check,
    ALTER COLUMN bucket DROP DEFAULT,
    ADD COLUMN IF NOT EXISTS exact_amount NUMERIC(18,2) CHECK (exact_amount > 0),
    ADD COLUMN IF NOT EXISTS after_snapshot BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS pool_events (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('snapshot','correction','move','reversal')),
    personal NUMERIC(18,2) NOT NULL,
    household NUMERIC(18,2) NOT NULL,
    reverses BIGINT UNIQUE REFERENCES pool_events(id),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
COMMIT;
