-- Migration: golden
-- Version: <version>

-- confiture:tier reversible
-- review: v_things's columns change (id, code → id), which CREATE OR REPLACE VIEW refuses; it is dropped and created, so its grants and comment go, and a dependent view fails the DROP
DROP VIEW IF EXISTS v_things;
CREATE OR REPLACE VIEW v_things AS SELECT id FROM things;

-- confiture:tier destructive
DROP VIEW IF EXISTS v_added;

-- confiture:tier reversible
-- Read by a column change PostgreSQL refuses under them: v_sizes
DROP VIEW IF EXISTS v_sizes;

-- confiture:tier destructive
ALTER TABLE things DROP CONSTRAINT IF EXISTS things_new_ex;

-- confiture:tier destructive
ALTER TABLE things DROP CONSTRAINT IF EXISTS things_new_uq;

-- confiture:tier destructive
ALTER TABLE things DROP CONSTRAINT IF EXISTS things_new_ck;

-- confiture:tier destructive
ALTER TABLE things DROP CONSTRAINT IF EXISTS things_new_fk;

-- confiture:tier destructive
DROP INDEX CONCURRENTLY IF EXISTS things_new_ix;

-- confiture:tier reversible
ALTER TABLE things ALTER COLUMN status SET DEFAULT 'new';

ALTER TABLE things ALTER COLUMN size TYPE VARCHAR(50);

-- confiture:tier reversible
ALTER TABLE things ALTER COLUMN qty DROP NOT NULL;
ALTER TABLE things ADD NOT NULL qty NOT VALID;

-- confiture:tier lock_risky
ALTER TABLE things ALTER COLUMN note SET NOT NULL;

-- confiture:tier irreversible
ALTER TABLE things DROP COLUMN created_at;

-- confiture:tier additive
ALTER TABLE things ADD COLUMN legacy_flag BOOLEAN;

-- confiture:tier lock_risky
ALTER TABLE things ADD CONSTRAINT things_old_ex EXCLUDE USING gist (span WITH &&);

-- confiture:tier lock_risky
ALTER TABLE things ADD CONSTRAINT things_old_uq UNIQUE (code);

-- confiture:tier lock_risky
ALTER TABLE things ADD CONSTRAINT things_old_ck CHECK (qty > 0);

-- confiture:tier lock_risky
ALTER TABLE things ADD CONSTRAINT things_old_fk FOREIGN KEY (pid) REFERENCES parent (id) NOT VALID;
ALTER TABLE things VALIDATE CONSTRAINT things_old_fk;

-- confiture:tier additive
CREATE INDEX CONCURRENTLY IF NOT EXISTS things_old_ix ON things (code);

-- confiture:tier destructive
ALTER TABLE rekeyed DROP CONSTRAINT IF EXISTS rekeyed_pk;

-- confiture:tier lock_risky
ALTER TABLE rekeyed ADD CONSTRAINT rekeyed_pk PRIMARY KEY (a);

-- confiture:tier reversible
ALTER TABLE people RENAME COLUMN display_name TO full_name;

ALTER TABLE parent ENABLE ROW LEVEL SECURITY;

-- confiture:tier irreversible
DROP TABLE audit;

-- confiture:tier reversible
ALTER TABLE ren.tb_orders_history RENAME TO tb_orders_archive;

-- confiture:tier irreversible
DROP SEQUENCE IF EXISTS new_seq;

-- confiture:irreversible no rollback derived for CHANGE_ENUM_VALUES mood

-- confiture:tier destructive
DROP TYPE IF EXISTS new_status;

-- confiture:tier additive
CREATE SEQUENCE IF NOT EXISTS retired_seq;

-- confiture:tier additive
CREATE TYPE retired_status AS ENUM ('a', 'b');

-- confiture:tier additive
CREATE TABLE IF NOT EXISTS legacy (
    id INTEGER NOT NULL,
    PRIMARY KEY (id)
);

-- confiture:tier reversible
CREATE OR REPLACE VIEW v_sizes AS SELECT id, size FROM things;

-- confiture:tier reversible
CREATE OR REPLACE VIEW v_retired AS SELECT 1 AS one;
