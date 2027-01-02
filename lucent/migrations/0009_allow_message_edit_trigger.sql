-- Allow the 'message_edit' workflow trigger type in workflow_definitions so
-- bot and dashboard definitions match workflows/schema.py, and ensure any
-- dynamically created legacy archive tables also have RLS enabled.

DO $lucent_trigger_check$
DECLARE
    constraint_name TEXT;
BEGIN
    FOR constraint_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'workflow_definitions'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%trigger_type%'
    LOOP
        EXECUTE format('ALTER TABLE workflow_definitions DROP CONSTRAINT %I', constraint_name);
    END LOOP;
END
$lucent_trigger_check$;

ALTER TABLE workflow_definitions
    ADD CONSTRAINT workflow_definitions_trigger_type_check
    CHECK (trigger_type IN (
        'member_join', 'member_leave', 'message_create', 'message_edit',
        'message_delete', 'reaction_add', 'role_update', 'schedule',
        'safety_alert', 'moderation_event', 'ticket_created'
    ));

DO $lucent_archive_rls$
DECLARE
    archive_table TEXT;
BEGIN
    FOR archive_table IN
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'public'
          AND tablename LIKE 'lucent_legacy_%_archive'
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', archive_table);
    END LOOP;
END
$lucent_archive_rls$;
