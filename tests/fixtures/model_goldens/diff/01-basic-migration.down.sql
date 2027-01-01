-- Migration: golden
-- Version: <version>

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
