-- A transactional marker makes archived legacy restoration a one-time,
-- retryable migration: failures roll back the marker and can be retried.
CREATE TABLE IF NOT EXISTS legacy_restore_state (
    migration_key TEXT PRIMARY KEY,
    complete BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
