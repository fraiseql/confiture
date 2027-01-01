-- Migration: golden
-- Version: <version>

-- confiture:irreversible no rollback derived for ADD_STATISTICS app.st_order_line_tenant_order

-- confiture:tier destructive
DROP VIEW IF EXISTS app.v_unit;

-- confiture:tier destructive
DROP VIEW IF EXISTS app.v_order;

-- confiture:tier destructive
DROP FUNCTION IF EXISTS app.fn_create_order(uuid, uuid, text);

-- confiture:tier irreversible
DROP TABLE app.tb_order_line;

-- confiture:tier irreversible
DROP TABLE app.tb_order;

-- confiture:tier irreversible
DROP TABLE app.tb_provider;

-- confiture:tier irreversible
DROP TABLE app.tb_custom_unit;

-- confiture:tier irreversible
DROP TABLE management.tb_organization;

-- confiture:tier irreversible
DROP TABLE catalog.tb_unit;

-- confiture:tier irreversible
DROP TABLE catalog.tb_product;

-- confiture:tier irreversible
DROP TABLE catalog.tb_company;

-- schema management is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_schemas' ? 'management'
        ) THEN
            DROP SCHEMA IF EXISTS management;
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

-- schema app is dropped only if this migration's up created it
DO $confiture$
BEGIN
    IF to_regclass('confiture_migrations') IS NOT NULL THEN
        IF EXISTS (
            SELECT 1 FROM confiture_migrations AS ledger
            WHERE ledger.version = '<version>'
            AND to_jsonb(ledger) -> 'created_schemas' ? 'app'
        ) THEN
            DROP SCHEMA IF EXISTS app;
        END IF;
    END IF;
END $confiture$;
