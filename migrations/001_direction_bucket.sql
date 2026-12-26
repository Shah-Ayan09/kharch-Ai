-- Manual only. Both tables must already exist with the original Kharch schema.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE transactions
    ADD COLUMN IF NOT EXISTS direction TEXT NOT NULL DEFAULT 'debit'
        CHECK (direction IN ('debit', 'credit')),
    ADD COLUMN IF NOT EXISTS bucket TEXT DEFAULT 'personal'
        CHECK (bucket IN ('personal', 'household'))
        CONSTRAINT transactions_check CHECK (direction = 'credit' OR bucket IS NOT NULL);

ALTER TABLE deleted_transactions
    ADD COLUMN IF NOT EXISTS direction TEXT NOT NULL DEFAULT 'debit'
        CHECK (direction IN ('debit', 'credit')),
    ADD COLUMN IF NOT EXISTS bucket TEXT DEFAULT 'personal'
        CHECK (bucket IN ('personal', 'household'))
        CONSTRAINT deleted_transactions_check CHECK (direction = 'credit' OR bucket IS NOT NULL);

COMMIT;
