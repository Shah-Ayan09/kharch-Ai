-- Apply after 002, before switching application versions.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS description TEXT;
ALTER TABLE deleted_transactions
    ADD COLUMN IF NOT EXISTS description TEXT,
    ADD COLUMN IF NOT EXISTS original_created_at TIMESTAMP;
COMMIT;
