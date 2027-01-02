# Tracking Table Reference

Confiture records which migrations have been applied in a single table. By default this table is named **`tb_confiture`** and lives in the schema used by the connection's `search_path` (usually `public`).

The table is created automatically on the first migrator operation that needs it (`migrate up`, `migrate baseline`, `migrate status` against a fresh database). No manual setup is required.

## Schema

```sql
CREATE TABLE tb_confiture (
    id                UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    pk_confiture      BIGINT       GENERATED ALWAYS AS IDENTITY UNIQUE,
    slug              TEXT         NOT NULL UNIQUE,
    version           VARCHAR(255) NOT NULL UNIQUE,
    name              VARCHAR(255) NOT NULL,
    applied_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    execution_time_ms INTEGER,
    checksum          VARCHAR(64),
    applied_by        TEXT,
    archived_into     VARCHAR(255),
    created_extensions TEXT[],
    created_schemas   TEXT[]
);

CREATE INDEX idx_tb_confiture_pk_confiture ON tb_confiture(pk_confiture);
CREATE INDEX idx_tb_confiture_slug         ON tb_confiture(slug);
CREATE INDEX idx_tb_confiture_version      ON tb_confiture(version);
CREATE INDEX idx_tb_confiture_applied_at   ON tb_confiture(applied_at DESC);
```

### Columns

| Column | Type | Notes |
|---|---|---|
| `id` | `UUID` | External stable identifier. Survives backups, dumps, replication. |
| `pk_confiture` | `BIGINT` (identity) | Sequential internal key. Use for joins inside the same database. |
| `slug` | `TEXT` | Human-readable reference: `<name>_<version>_<YYYYMMDD_HHMMSS>`, plus `_<reason>` for rows not applied by `up()` (`_baseline`, `_reinit`, `_0003_baseline_from_db`). Unique per row because the version is. |
| `version` | `VARCHAR(255)` | Migration version — `YYYYMMDDHHMMSS` (e.g. `20260520143015`) or the legacy `001`-style. Unique. |
| `name` | `VARCHAR(255)` | The descriptive part of the filename (the bit after the version). |
| `applied_at` | `TIMESTAMPTZ` | When the migration was recorded. Defaults to `NOW()`. |
| `execution_time_ms` | `INTEGER` | Wall-clock time spent running the migration's SQL. `NULL` for rows inserted by `migrate baseline`. |
| `checksum` | `VARCHAR(64)` | SHA-256 of the migration file at apply time. Compared by `migrate validate` and `migrate preflight`. `NULL` for baselined rows. |
| `applied_by` | `TEXT` | The role that applied the migration (`current_user`, or the `apply-as` role). `NULL` on rows from before 0.17.0. |
| `archived_into` | `VARCHAR(255)` | The squashed baseline this row was archived into, or `NULL`. An archived row stays applied and keeps its `applied_at`, checksum and role, but it is history: never pending, never checked against a file, never rolled back. A ledger created before the column gains it the next time `migrate up` runs; read-only commands treat its absence as `NULL`. |
| `created_extensions` | `TEXT[]` | The extensions the database held after this migration's up ran and not before: the ones the up created. `NULL` when it created none, and on rows `migrate up` did not write (a baseline, a squash, an up run by hand). |
| `created_schemas` | `TEXT[]` | The same for schemas. A ledger created before the two columns gains them the next time `migrate up` runs. |

### What a generated down drops

`CREATE EXTENSION IF NOT EXISTS` and `CREATE SCHEMA IF NOT EXISTS` do nothing where the object
already exists, and then the object is not the migration's: something else created it, and
something may use it. So the down `migrate diff --generate` writes drops an extension or a schema
only when this migration's row lists it in `created_extensions` or `created_schemas`:

```sql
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
```

The check is in the file, so a down run by hand with `psql` makes it too. A database with no
ledger, a row with nothing recorded (the up was run by hand) and a ledger from before the columns
existed all drop nothing. The drop never cascades: an extension something else still uses fails
the down instead of taking that object with it. The block names the `tracking_table` the
environment configures when the migration is generated.

> The three-key identity pattern (`id` / `pk_confiture` / `slug`) is the same Trinity pattern Confiture recommends for application tables. See [ARCHITECTURE.md](https://github.com/fraiseql/confiture/blob/main/ARCHITECTURE.md) for the rationale.

## Renaming the table

The table name is configurable per environment:

```yaml
# db/environments/local.yaml
migration:
  tracking_table: my_schema.confiture_history
```

If the name is schema-qualified, Confiture creates the table in that schema. Otherwise, it creates it in the connection's default `search_path`.

### How Confiture decides the ledger exists (0.41.0)

The answer depends on whether the configured name is schema-qualified, and the
two paths ask deliberately different questions (#188):

| Configured name | Question asked | Answers "yes" for |
|---|---|---|
| bare — `tb_confiture` | `to_regclass('tb_confiture')` — resolves through `search_path` | the one relation this session would actually read |
| qualified — `audit.tb_confiture` | `information_schema.tables` filtered on schema **and** name | that exact table |

Before 0.41.0 the bare form matched the name in *any* schema. A ledger in
`staging` therefore reported present to a session whose `search_path` did not
include `staging` — and the very next statement failed with
`relation "tb_confiture" does not exist`. The bare probe now agrees with the
queries it is a precondition for.

Two consequences worth knowing:

- **Presence is not readability.** A role that can see the table but cannot
  `SELECT` from it still gets "present". Deriving readability was considered
  and dropped: `has_table_privilege` *raises* on the missing-`USAGE` case that
  motivates the question, so it would have traded a wrong answer for a crash.
- **Relation kind matters.** A table, partitioned table, view or foreign table
  counts — the kinds `information_schema.tables` reported. A sequence or index
  that happens to share the name does not.

### `--auto-detect-baseline` refuses a ledger it cannot see

Because "absent" got stricter, `migrate up --auto-detect-baseline` gained a
guard. If the configured name does not resolve for this session **but a
relation of that name exists in some other schema**, the command refuses with
exit 5 and names both:

```text
--auto-detect-baseline: 'tb_confiture' does not resolve for this session, but a
relation of that name exists in staging.tb_confiture. Refusing to auto-baseline:
doing so would create a second ledger and mark every migration applied in it.
```

This is the only path in `migrate up` that rewrites migration history without
being asked to, so it stops rather than guesses. Resolve it by pointing at the
ledger you meant — set `migration.tracking_table` to the qualified name, or put
its schema on the connection's `search_path` — and re-run. If the other relation
is unrelated, drop or rename it first.

A ledger that says less than the database holds is not harmless either. A
migration `migrate diff --generate` wrote creates each new table and
materialized view plainly when it runs in one transaction, so if
`--auto-detect-baseline` (or a `migrate baseline` set too low, or a database
built from DDL with no baseline at all) leaves such a migration pending over
relations that already exist, `migrate up` fails it with `42P07` and rolls it
back. Check `migrate status`, then `migrate baseline --through <version>`.

### If you renamed the table before 0.39.0

A set of messages and one query hardcoded the `tb_confiture` default rather than resolving the configured name (#190). If you configured `tracking_table` and are upgrading from an earlier release, note what changed:

| Surface | Before 0.39.0 | 0.39.0 |
|---|---|---|
| `migrate preflight --against` | **queried** the literal `tb_confiture`, raising `UndefinedTable` on a renamed ledger | queries the configured table; presence now goes through `core.ledger` |
| `migrate status` (ledger-absent warning, text + JSON) | named `tb_confiture` | names the configured table |
| `migrate up --auto-detect-baseline` | named `tb_confiture` | names the configured table |
| `migrate introspect` (text + JSON) | printed `tb_confiture`, emitted `tb_confiture_present` | prints the configured table, emits `ledger_present` (see below) |
| `migrate reinit` **confirmation prompt** | named `tb_confiture` | names the configured table |
| `migrate rebuild` backup file | `tb_confiture_backup_<ts>.json` | named after the configured table |
| `MigrationRunner` test fixture | queried the literal, and swallowed *every* error into `[]` | takes `tracking_table=`; only an absent ledger yields `[]`, everything else raises |

**`migrate introspect --format json` key deprecation — completed.** `tb_confiture_present` was deprecated in 0.39.0 and **removed in 0.40.0**. Consumers read `ledger_present`, which does not assume a table name (#186).

The advisory-lock namespace in `core/locking.py` is deliberately *not* affected: it is derived from `SHA256("tb_confiture")` and frozen, because changing it would change the lock key and break coordination with older clients.

## Inspecting from psql

```text
$ psql $DATABASE_URL
\d tb_confiture
                                          Table "public.tb_confiture"
       Column        |           Type           | Nullable |              Default
---------------------+--------------------------+----------+-----------------------------------
 id                  | uuid                     | not null | gen_random_uuid()
 pk_confiture        | bigint                   | not null | generated always as identity
 slug                | text                     | not null |
 version             | character varying(255)   | not null |
 name                | character varying(255)   | not null |
 applied_at          | timestamp with time zone | not null | now()
 execution_time_ms   | integer                  |          |
 checksum            | character varying(64)    |          |
 applied_by          | text                     |          |
 archived_into       | character varying(255)   |          |
 created_extensions  | text[]                   |          |
 created_schemas     | text[]                   |          |
Indexes:
    "tb_confiture_pkey" PRIMARY KEY, btree (id)
    "tb_confiture_pk_confiture_key" UNIQUE CONSTRAINT, btree (pk_confiture)
    "tb_confiture_slug_key" UNIQUE CONSTRAINT, btree (slug)
    "tb_confiture_version_key" UNIQUE CONSTRAINT, btree (version)
    "idx_tb_confiture_applied_at" btree (applied_at DESC)
    "idx_tb_confiture_pk_confiture" btree (pk_confiture)
    "idx_tb_confiture_slug" btree (slug)
    "idx_tb_confiture_version" btree (version)
```

## Common queries

### What's applied, most recent first?

```sql
SELECT version, name, applied_at, execution_time_ms
FROM tb_confiture
ORDER BY applied_at DESC
LIMIT 20;
```

### Was a specific migration applied?

```sql
SELECT version, applied_at FROM tb_confiture WHERE version = '20260520143015';
```

The preferred way is `confiture migrate status --format=json`, which reads this table and reports it alongside the on-disk migration files.

## Manual fixup recipes

These should be rare. Reach for the CLI first (`migrate baseline`, `migrate rebuild`, `migrate reinit`) before editing the table by hand.

### Read-only inspection

Safe at any time:

```sql
SELECT version, name, applied_at, checksum
FROM tb_confiture
ORDER BY version;
```

### Deleting a row for a migration that was rolled back outside Confiture

If you ran `DROP TABLE users;` by hand to undo a botched migration but didn't use `confiture migrate down`, Confiture still thinks it's applied. Delete the row so the migration is re-applicable:

```sql
BEGIN;
DELETE FROM tb_confiture WHERE version = '20260520143015';
COMMIT;
```

Then re-run `confiture migrate up`. Verify with `confiture migrate status` first.

### Re-baselining after manual SQL

If you've been running migrations by hand with `psql` (the legacy bootstrap scenario), don't `DELETE` and re-insert. Use the dedicated command:

```bash
confiture migrate baseline --through 20260520143015
```

That walks `db/migrations/`, marks every file up through the given version as applied, and skips the SQL execution. See [the legacy bootstrap guide](../guides/legacy-bootstrap.md) for the full walkthrough.

## Checksum mismatches

`migrate validate` and `migrate preflight` re-hash each on-disk migration file and compare against the `checksum` column. A mismatch means the file changed after it was applied — usually accidental, occasionally tampering.

### Asking the question on its own

You do not need a deployment command to find out. `verify-checksums` is the read-only comparison — no ledger writes, no migrations applied, no deployment semantics:

```bash
confiture verify-checksums -c db/environments/production.yaml

# Same command, if you looked for it under `migrate` (both names are permanent)
confiture migrate verify-checksums -c db/environments/production.yaml
```

Exit `0` means every file still matches; exit `1` means at least one does not — the CI gate this command exists to trip. `--format json` emits `{ok, was_skipped, ledger_present, summary{checked,mismatched}, issues[]}`; see the [JSON schema](json-schemas.md).

One caveat worth knowing before you gate on it: `--allow-uninitialized` makes a *ledger-less* database exit `0`, and such a run compares nothing at all. It reports `ok: false` with `was_skipped: true` to say so. If your gate reads `ok` and has never once failed, check that it is pointed at a database that actually has a ledger.

### Re-recording a deliberate change

If the change was deliberate (e.g. you reformatted whitespace and you're sure the SQL semantics are identical), re-record that migration's checksum:

```bash
confiture verify-checksums --fix
```

`--fix` re-stamps **only** the migrations the same run reported as mismatched, in a single transaction, preserving `applied_at`, `execution_time_ms`, `applied_by` and the slug. It accepts whatever is on disk now, which is why the help text calls it dangerous — read the diff first.

Do not hand-write an `UPDATE` against the `checksum` column. Earlier revisions of this page suggested one built on `pg_read_binary_file`, which was a poor answer twice over: it is a *server-side* read, so it needs superuser and the migration file sitting on the database host — impossible against a managed or remote database — and it re-implements, without the transaction, what `--fix` already does.

In most cases the right answer is neither: revert the file change. Applied migrations are immutable history.

## See also

- [Legacy bootstrap guide](../guides/legacy-bootstrap.md) — adopting Confiture on a database that already has migrations applied.
- [Incremental migrations guide](../guides/02-incremental-migrations.md) — the day-to-day `migrate up` / `migrate down` workflow.
- [`migrate status` reference](cli.md) — semantic exit codes for CI.
- [`verify-checksums` reference](cli.md#confiture-verify-checksums-file-integrity) — the read-only ledger-vs-files check, and `--fix`.
