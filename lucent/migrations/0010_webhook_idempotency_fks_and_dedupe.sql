-- Second-pass audit hardening:
--   1. Durable Polar webhook event idempotency table (RLS enabled, API roles revoked).
--   2. Monotonic event ordering column on subscriptions (last_polar_event_at).
--   3. Guild-scoped composite foreign keys for ticket_panels.template_id and
--      role_menus.template_id referencing embed_templates(guild_id, id).
--   4. Per-workflow keying on workflow_dedupe so multiple workflows on the same
--      message do not overwrite each other's bot message tracking.

-- 1. Durable Polar webhook event log
CREATE TABLE IF NOT EXISTS polar_webhook_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    subscription_id TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS polar_webhook_events_received_idx
    ON polar_webhook_events (received_at DESC);

ALTER TABLE public.polar_webhook_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.polar_webhook_events FROM PUBLIC;

DO $lucent_webhook_rls$
DECLARE
    api_role TEXT;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON TABLE public.polar_webhook_events FROM %I', api_role);
        END IF;
    END LOOP;
END
$lucent_webhook_rls$;

-- 2. Monotonic webhook ordering timestamp on subscriptions
ALTER TABLE subscriptions
    ADD COLUMN IF NOT EXISTS last_polar_event_at TIMESTAMPTZ;

-- 3. Guild-scoped composite FKs for ticket_panels and role_menus -> embed_templates
DO $lucent_embed_unique$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'embed_templates'::regclass
          AND contype = 'u'
          AND conname = 'embed_templates_guild_id_id_key'
    ) THEN
        ALTER TABLE embed_templates
            ADD CONSTRAINT embed_templates_guild_id_id_key UNIQUE (guild_id, id);
    END IF;
END
$lucent_embed_unique$;

DO $lucent_composite_fks$
DECLARE
    cleaned_panels INTEGER := 0;
    cleaned_menus INTEGER := 0;
    fk_name TEXT;
BEGIN
    UPDATE ticket_panels tp
    SET template_id = NULL
    WHERE template_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM embed_templates et
          WHERE et.id = tp.template_id
            AND et.guild_id = tp.guild_id
      );
    GET DIAGNOSTICS cleaned_panels = ROW_COUNT;
    IF cleaned_panels > 0 THEN
        RAISE NOTICE 'Cleared % cross-guild or dangling ticket_panels.template_id reference(s)', cleaned_panels;
    END IF;

    UPDATE role_menus rm
    SET template_id = NULL
    WHERE template_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM embed_templates et
          WHERE et.id = rm.template_id
            AND et.guild_id = rm.guild_id
      );
    GET DIAGNOSTICS cleaned_menus = ROW_COUNT;
    IF cleaned_menus > 0 THEN
        RAISE NOTICE 'Cleared % cross-guild or dangling role_menus.template_id reference(s)', cleaned_menus;
    END IF;

    -- Replace legacy single-column FK on ticket_panels(template_id)
    FOR fk_name IN
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_attribute a
          ON a.attrelid = c.conrelid
         AND a.attnum = ANY(c.conkey)
        WHERE c.conrelid = 'ticket_panels'::regclass
          AND c.contype = 'f'
          AND c.confrelid = 'embed_templates'::regclass
          AND array_length(c.conkey, 1) = 1
          AND a.attname = 'template_id'
    LOOP
        EXECUTE format('ALTER TABLE ticket_panels DROP CONSTRAINT %I', fk_name);
    END LOOP;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'ticket_panels'::regclass
          AND conname = 'ticket_panels_guild_template_fkey'
    ) THEN
        ALTER TABLE ticket_panels
            ADD CONSTRAINT ticket_panels_guild_template_fkey
            FOREIGN KEY (guild_id, template_id)
            REFERENCES embed_templates(guild_id, id)
            ON DELETE SET NULL (template_id);
    END IF;

    -- Replace legacy single-column FK on role_menus(template_id)
    FOR fk_name IN
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_attribute a
          ON a.attrelid = c.conrelid
         AND a.attnum = ANY(c.conkey)
        WHERE c.conrelid = 'role_menus'::regclass
          AND c.contype = 'f'
          AND c.confrelid = 'embed_templates'::regclass
          AND array_length(c.conkey, 1) = 1
          AND a.attname = 'template_id'
    LOOP
        EXECUTE format('ALTER TABLE role_menus DROP CONSTRAINT %I', fk_name);
    END LOOP;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = 'role_menus'::regclass
          AND conname = 'role_menus_guild_template_fkey'
    ) THEN
        ALTER TABLE role_menus
            ADD CONSTRAINT role_menus_guild_template_fkey
            FOREIGN KEY (guild_id, template_id)
            REFERENCES embed_templates(guild_id, id)
            ON DELETE SET NULL (template_id);
    END IF;
END
$lucent_composite_fks$;

-- 4. Per-workflow keying on workflow_dedupe (star_info view stays intact)
ALTER TABLE workflow_dedupe
    ADD COLUMN IF NOT EXISTS workflow_id BIGINT NOT NULL DEFAULT 0;

DO $lucent_dedupe_pk$
DECLARE
    pk_name TEXT;
    pk_cols TEXT[];
BEGIN
    SELECT c.conname, array_agg(a.attname ORDER BY u.ord)
    INTO pk_name, pk_cols
    FROM pg_constraint c
    CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS u(attnum, ord)
    JOIN pg_attribute a
      ON a.attrelid = c.conrelid
     AND a.attnum = u.attnum
    WHERE c.conrelid = 'workflow_dedupe'::regclass
      AND c.contype = 'p'
    GROUP BY c.conname;

    IF pk_cols IS DISTINCT FROM ARRAY['guild_id', 'workflow_id', 'source_message_id']::TEXT[] THEN
        IF pk_name IS NOT NULL THEN
            EXECUTE format('ALTER TABLE workflow_dedupe DROP CONSTRAINT %I', pk_name);
        END IF;
        ALTER TABLE workflow_dedupe
            ADD CONSTRAINT workflow_dedupe_pkey
            PRIMARY KEY (guild_id, workflow_id, source_message_id);
    END IF;
END
$lucent_dedupe_pk$;
