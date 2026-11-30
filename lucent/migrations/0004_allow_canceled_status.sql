-- Polar spells the cancellation status with one "l" ("canceled"). The
-- entitlement layer accepts both spellings, so relax the original check
-- constraint to match. Find the constraint by its definition rather than by
-- name so databases created outside 0001 are handled as well.
DO $lucent_status$
DECLARE
    constraint_name TEXT;
BEGIN
    FOR constraint_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'subscriptions'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE subscriptions DROP CONSTRAINT %I', constraint_name);
    END LOOP;
END
$lucent_status$;

ALTER TABLE subscriptions
    ADD CONSTRAINT subscriptions_status_check
    CHECK (status IN ('active', 'cancelled', 'canceled', 'expired'));
