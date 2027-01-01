-- Migration: golden
-- Version: <version>

-- confiture:tier destructive
DROP VIEW IF EXISTS v_things;

-- confiture:tier destructive
DROP VIEW IF EXISTS v_sizes;

-- confiture:tier destructive
DROP VIEW IF EXISTS v_retired;

-- confiture:tier irreversible
DROP TABLE ren.tb_orders_archive;

-- confiture:tier irreversible
DROP TABLE things;

-- confiture:tier irreversible
DROP TABLE rekeyed;

-- confiture:tier irreversible
DROP TABLE people;

-- confiture:tier irreversible
DROP TABLE parent;

-- confiture:tier irreversible
DROP TABLE ordered;

-- confiture:tier irreversible
DROP TABLE legacy;

-- confiture:tier irreversible
DROP SEQUENCE IF EXISTS retired_seq;

-- confiture:tier destructive
DROP TYPE IF EXISTS retired_status;

-- confiture:tier destructive
DROP TYPE IF EXISTS mood;

-- schema ren is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_schemas' ? 'ren'
        ) THEN
            DROP SCHEMA IF EXISTS ren;
        END IF;
    END IF;
END $confiture$;
