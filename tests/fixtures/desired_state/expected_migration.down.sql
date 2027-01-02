-- Migration: init_from_spec
-- Version: 20260101000000

-- confiture:tier destructive
DROP FUNCTION IF EXISTS fraiseql.unaccent(text);

-- confiture:tier irreversible
DROP TABLE tb_user;

-- confiture:tier irreversible
DROP TABLE tb_post;

-- confiture:tier destructive
DROP EXTENSION IF EXISTS unaccent;

-- confiture:tier irreversible
DROP SCHEMA IF EXISTS fraiseql;
