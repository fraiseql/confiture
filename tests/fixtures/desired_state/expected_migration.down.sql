-- Migration: init_from_spec
-- Version: 20260101000000

-- confiture:tier destructive
DROP FUNCTION IF EXISTS fraiseql.unaccent(text);

-- confiture:tier irreversible
DROP TABLE tb_user;

-- confiture:tier irreversible
DROP TABLE tb_post;

-- extension unaccent is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('tb_confiture') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM tb_confiture AS ledger
            WHERE ledger.version = '20260101000000'
            AND to_jsonb(ledger) -> 'created_extensions' ? 'unaccent'
        ) THEN
            DROP EXTENSION IF EXISTS unaccent;
        END IF;
    END IF;
END $confiture$;

-- schema fraiseql is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('tb_confiture') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM tb_confiture AS ledger
            WHERE ledger.version = '20260101000000'
            AND to_jsonb(ledger) -> 'created_schemas' ? 'fraiseql'
        ) THEN
            DROP SCHEMA IF EXISTS fraiseql;
        END IF;
    END IF;
END $confiture$;
