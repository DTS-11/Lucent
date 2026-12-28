-- Enable Row-Level Security on all public tables and revoke PostgREST/Data API
-- role privileges. Both the bot (asyncpg) and dashboard (postgres.js) connect
-- directly as the database owner role with BYPASSRLS, so server-side access is
-- preserved while anonymous/authenticated Data API access is denied by default.

ALTER TABLE IF EXISTS public.automation_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.embed_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.guild_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.legacy_restore_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.moderation_case_edits ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.moderation_cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.role_menu_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.role_menus ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.scheduled_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.schema_migrations ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.tags ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.ticket_panels ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.tickets ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.user_preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.wordlists ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.workflow_dedupe ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.workflow_definitions ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.workflow_run_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE IF EXISTS public.workflow_runs ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;

DO $lucent_rls$
DECLARE
    view_name TEXT;
    api_role TEXT;
BEGIN
    FOREACH view_name IN ARRAY ARRAY['star_info', 'user_timezone', 'workflows'] LOOP
        IF EXISTS (
            SELECT 1
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = view_name
              AND c.relkind = 'v'
        ) THEN
            EXECUTE format('ALTER VIEW public.%I SET (security_invoker = true)', view_name);
        END IF;
    END LOOP;

    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM %I', api_role);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE ALL ON TABLES FROM %I',
                current_user,
                api_role
            );
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I',
                current_user,
                api_role
            );
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM %I',
                current_user,
                api_role
            );
        END IF;
    END LOOP;
END
$lucent_rls$;
