-- Migration: golden
-- Version: <version>

-- confiture:tier destructive
DROP TRIGGER IF EXISTS trigger_tb_user_updated_at ON tb_user;

-- confiture:tier destructive
DROP TRIGGER IF EXISTS trigger_tb_post_updated_at ON tb_post;

-- confiture:tier destructive
DROP TRIGGER IF EXISTS trigger_tb_comment_updated_at ON tb_comment;

-- confiture:tier destructive
DROP FUNCTION IF EXISTS update_updated_at_column();

-- confiture:tier irreversible
DROP TABLE tv_user;

-- confiture:tier irreversible
DROP TABLE tv_post;

-- confiture:tier irreversible
DROP TABLE tv_comment;

-- confiture:tier irreversible
DROP TABLE tb_comment;

-- confiture:tier irreversible
DROP TABLE tb_post;

-- confiture:tier irreversible
DROP TABLE tb_user;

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

-- extension unaccent is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_extensions' ? 'unaccent'
        ) THEN
            DROP EXTENSION IF EXISTS unaccent;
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
