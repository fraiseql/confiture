-- Migration: golden
-- Version: <version>

-- confiture:tier destructive
DROP TRIGGER IF EXISTS update_users_updated_at ON users;

-- confiture:tier destructive
DROP TRIGGER IF EXISTS update_tasks_updated_at ON tasks;

-- confiture:tier destructive
DROP TRIGGER IF EXISTS set_task_completed_at_trigger ON tasks;

-- confiture:tier destructive
DROP TRIGGER IF EXISTS update_projects_updated_at ON projects;

-- confiture:tier destructive
DROP TRIGGER IF EXISTS prevent_delete_project_with_tasks_trigger ON projects;

-- confiture:tier destructive
DROP VIEW IF EXISTS user_project_summary;

-- confiture:tier destructive
DROP VIEW IF EXISTS project_task_stats;

-- confiture:tier destructive
DROP VIEW IF EXISTS active_user_dashboard;

-- confiture:tier destructive
DROP FUNCTION IF EXISTS public.update_updated_at_column();

-- confiture:tier destructive
DROP FUNCTION IF EXISTS public.set_task_completed_at();

-- confiture:tier destructive
DROP FUNCTION IF EXISTS public.prevent_delete_project_with_tasks();

-- confiture:tier irreversible
DROP TABLE tasks;

-- confiture:tier irreversible
DROP TABLE projects;

-- confiture:tier irreversible
DROP TABLE users;

-- extension "uuid-ossp" is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_extensions' ? 'uuid-ossp'
        ) THEN
            DROP EXTENSION IF EXISTS "uuid-ossp";
        END IF;
    END IF;
END $confiture$;

-- extension pgcrypto is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_extensions' ? 'pgcrypto'
        ) THEN
            DROP EXTENSION IF EXISTS pgcrypto;
        END IF;
    END IF;
END $confiture$;

-- extension pg_trgm is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_extensions' ? 'pg_trgm'
        ) THEN
            DROP EXTENSION IF EXISTS pg_trgm;
        END IF;
    END IF;
END $confiture$;

-- extension btree_gist is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_extensions' ? 'btree_gist'
        ) THEN
            DROP EXTENSION IF EXISTS btree_gist;
        END IF;
    END IF;
END $confiture$;
