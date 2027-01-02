-- Migration: init_from_spec
-- Version: 20260101000000

-- confiture:tier additive
CREATE SCHEMA IF NOT EXISTS fraiseql;

-- confiture:tier additive
CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public;

-- confiture:creates tb_post
-- confiture:tier additive
CREATE TABLE tb_post (
    id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT,
    score DOUBLE PRECISION
);

-- confiture:creates tb_user
-- confiture:tier additive
CREATE TABLE tb_user (
    id INTEGER NOT NULL,
    email TEXT NOT NULL,
    display_name TEXT,
    is_active BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

-- confiture:tier reversible
CREATE OR REPLACE FUNCTION fraiseql.unaccent(text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL safe RETURNS NULL ON NULL INPUT RETURN public.unaccent(CAST('"public".unaccent' AS regdictionary), $1);
