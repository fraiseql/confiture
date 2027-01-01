-- The localized-field index fraiseql compile prints for the deployer to create: --emit-ddl
-- does not carry it (it indexes tv_product, which the artifact does not declare), so a
-- deployer composes it into the tree beside the artifact.
CREATE INDEX IF NOT EXISTS "ix_tv_product_name_fr" ON "tv_product" (((data->'name'->>'fr') COLLATE "fr-x-icu"));
