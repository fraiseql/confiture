-- Migration: golden
-- Version: <version>

-- confiture:tier destructive
DROP FUNCTION IF EXISTS fn_resolve_tb_vendor();

-- confiture:tier destructive
DROP FUNCTION IF EXISTS fn_resolve_tb_product();

-- confiture:tier irreversible
DROP TABLE prep_seed.tb_product;

-- confiture:tier irreversible
DROP TABLE prep_seed.tb_vendor;

-- confiture:tier irreversible
DROP TABLE catalog.tb_product;

-- confiture:tier irreversible
DROP TABLE catalog.tb_vendor;

-- confiture:tier destructive
DROP TYPE IF EXISTS catalog.product_status;

-- schema prep_seed is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_schemas' ? 'prep_seed'
        ) THEN
            DROP SCHEMA IF EXISTS prep_seed;
        END IF;
    END IF;
END $confiture$;

-- schema catalog is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_schemas' ? 'catalog'
        ) THEN
            DROP SCHEMA IF EXISTS catalog;
        END IF;
    END IF;
END $confiture$;
