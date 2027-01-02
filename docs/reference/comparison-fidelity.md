# Comparison fidelity: how drift and diff compare expressions

`confiture drift` and `confiture migrate diff` ask one comparison the same question, and
the answer depends on who wrote each side. A tree is what an author wrote. A database is
what PostgreSQL stored, and PostgreSQL stores an expression **analysed**: it adds implicit
casts, parenthesises, writes `IN (…)` back as `= ANY (ARRAY[…])`, deparses a view's query,
and prints each constant in its type's output spelling (`'2024-1-1'` comes back
`'2024-01-01'`, a `jsonb` object with its keys sorted). The text an author wrote and the
text PostgreSQL holds are different strings for one expression.

So every comparison runs at one of three **fidelities**, and says which.

| Fidelity | When | An expression is compared |
|---|---|---|
| `as_written` | two trees (`migrate diff OLD.sql NEW.sql`, `--from tree --to tree`) | as each author wrote it, through PostgreSQL's parser |
| `structural` | a tree and a database, no scratch server | a default as a value, its constants spelled by the database's server; every other expression only as existing |
| `materialised` | a tree and a database, with a scratch server | exactly, as PostgreSQL stores it: the tree is built into a scratch database and read back |

## Choosing the materialised tier

Name a writable PostgreSQL server that confiture may create a throwaway database on:

```yaml
# db/environments/production.yaml
database_url: ${DATABASE_URL}
scratch_url: postgresql://localhost/postgres
```

or pass `--scratch-url` to `confiture drift` or `confiture migrate diff --from db` (the flag
wins over the key). `migrate validate --check-live-drift` reads the key as well. The scratch
server is never the environment's own `database_url`, and it does not have to be the server
the database runs on: a read-only production replica is compared at the materialised tier
from a CI or local server. The scratch database is a copy of `template0`, so nothing the server
keeps in `template1` answers for the tree, and it is dropped when the comparison ends, whatever
happens.

The scratch server must be able to build the tree: the extensions it creates must be
installed there, and a tree with pg_tviews TVIEWs needs a pg_tviews confiture reads
(`CONFIG_014` otherwise). A tree that declares TVIEWs without running `CREATE EXTENSION
pg_tviews` itself gets the extension created in the scratch database first, since a
`CREATE TABLE tv_x AS` built without it is a plain table; a scratch server that does not
offer pg_tviews refuses such a tree with `CONFIG_014`. A tree the scratch server cannot build is an error, never a quiet
fall back to the structural tier.

Use a scratch server of the database's PostgreSQL major version. Both sides are compared as
PostgreSQL's deparser prints them, and two majors may print one expression differently.

## What each tier compares

| Slot | `as_written` | `structural` | `materialised` |
|---|---|---|---|
| column default | parse tree | value: parse tree, constants spelled by the database's server | as stored |
| CHECK constraint | parse tree | exists (unnamed ones paired by position) | as stored (unnamed ones paired by what they say) |
| index key that is a column | as written | as written | as stored |
| index expression key | parse tree | exists | as stored |
| partial index predicate | parse tree | exists | as stored |
| view / materialized view query | as written | exists | as stored (deparsed) |
| routine body (`AS '…'`) | as written | as written (PostgreSQL keeps it verbatim) | as written |
| routine body (SQL-standard: `RETURN …`, `BEGIN ATOMIC`) | as written (pglast's printing) | exists | as stored (deparsed) |
| generated column expression | not compared | not compared | not compared |

A named index whose keys, uniqueness or predicate change is dropped and created again, at
every tier: `migrate diff` writes `DROP INDEX` then `CREATE INDEX`, and drift reports
`missing_index` plus `extra_index`, as for a named index rebuilt with another access method.

A materialized view's indexes are compared as a table's are, at every tier: an index
missing, extra, changed or INVALID is an index change on the matview, never a redefinition
of it. A matview that is created, dropped or redefined carries its indexes: `migrate diff`
writes them right after the `CREATE MATERIALIZED VIEW`, plain and `IF NOT EXISTS`.

A pg_tviews TVIEW's indexes are compared as a table's are, at every tier, and never as a
redefinition of the TVIEW. Read from a database, they are the user's: every index on the
TVIEW's table but pg_tviews' own (`tviews.registry.managed_indexes`) and those a
constraint uses. Between a tree and a database (the structural and materialised tiers),
a tree index under the name of one of pg_tviews' own is that index when it is the same
index, as the tier compares it — pg_tviews adopted the tree's statement — and leaves the
comparison; when it is another index, pg_tviews skipped it, and the comparison refuses
with `DIFFER_410`. Between two trees or two databases there is no such step: each side
is compared as it stands.

No tier compares a generated column's expression: no change says how one changed.

A domain, a composite or range type, a policy and a rule are read from a database **whole**:
the catalog's statement for each, read as a tree's is (#708). At the structural tier such an
object is compared by what it is — a domain's base type, collation, NOT NULL and set of CHECKs,
a composite type's attributes, a range's subtype and options, a policy's command, roles and
mode, a rule's event — and an expression in it (a CHECK, a DEFAULT, a policy's USING or WITH
CHECK, a rule's condition and action) only for presence, as a table's CHECK is. At the
materialised tier everything PostgreSQL stores is compared. `migrate diff --generate` writes no
SQL for a redefinition of one: a domain's constraints are altered one at a time, and the
migration says so for you to write.

An aggregate and every other kind no typed section holds are read from a database **by
existence alone**: the catalog says one exists, not how it is made. At every tier such an
object is compared by existence, and one the tree adds is created, in a migration
`migrate diff --generate` writes, with the tree's own statement. One the database holds and
the tree does not declare is a `DIFFER_404` warning: the diff has no statement to drop it with.

An extension that an extension one side holds requires is held by that side too, between a
tree and a database (the structural and materialised tiers). `CREATE EXTENSION pg_tviews
CASCADE` installs jsonb_delta, which pg_tviews requires, so the database holds an extension
the tree never wrote. It is the tree's all the same, whether the tree writes it or not:
drift does not report it, and `migrate diff` neither creates nor drops it. What each
extension requires is the database's server's answer: an installed extension's from
`pg_depend`, any other's from its control file. An extension whose requirer the tree no
longer creates is compared like any other. Where a migration creates or drops several
extensions, each is created after what it requires and dropped before it.

## What drift reports at each tier

The drift kinds and severities are the same at every tier; the materialised tier reports
more of them.

- A table whose `ENABLE` or `FORCE ROW LEVEL SECURITY` differs is `row_security_mismatch`
  (critical), at every tier.
- A routine whose `SECURITY DEFINER` / `INVOKER`, or whose pinned `search_path`, differs is
  `routine_security_mismatch` (critical), at every tier. A changed body alone is still no
  finding.
- A redefined domain, composite or range type or rule is `object_definition_mismatch`
  (warning). At the structural tier, the text of an expression in it is not compared.
- A redefined policy is `object_definition_mismatch` (critical), and so is a policy the
  database holds on a table the tree declares and the tree does not (`extra_object`,
  critical). At the structural tier its `USING` and `WITH CHECK` are compared as the
  database's server plans them (`EXPLAIN`, nothing executed). A policy that server cannot
  plan — the drift role has no `SELECT` on its table — is critical as well (it fails
  closed): grant the role `SELECT` on the table, or compare at the materialised tier
  with a scratch server, where no planning on the database is needed.
- A changed CHECK is `constraint_mismatch` (critical) when PostgreSQL gave it one name on
  both sides, as it does for an unnamed CHECK built from one statement, and
  `missing_constraint` plus `extra_constraint` otherwise. At the structural tier, the
  CHECK's text is not compared.
- A changed partial index predicate or expression key is `missing_index` plus
  `extra_index`.
- An index on a materialized view is reported as an index on a table is: `missing_index`
  (critical when it is unique: a matview holds no constraints, so that index is its only
  uniqueness guarantee) or `extra_index`. At the materialised tier, a matview whose query
  also changed is one redefinition, which `migrate diff` writes as a recreate with every
  index; drift still reports its index differences, as for any matview.
- An index on a TVIEW is reported as an index on a table is (`missing_index`, critical
  when it is unique; `extra_index`); pg_tviews' own indexes never are.
- A view's or a materialized view's query that changed is `view_definition_mismatch`
  (warning) at the materialised tier, where both queries are PostgreSQL's deparse.
  `expected` and `actual` are the two queries' hashes, the `source_hash` and `db_hash`
  `migrate validate --check-body-views` reports; its `--show-diff` prints both queries.
  A matview whose query changed is reported with its index differences beside it. At the
  structural tier a view's query is not compared, so drift reports only that a view
  exists (`missing_view`, `extra_view`, `missing_matview`, `extra_matview`).
- A finding names an object the way the tree side spells it. At the materialised tier that
  side is PostgreSQL's reading of the tree, so every name is schema-qualified
  (`public.tv_post`).

## What a migration generated at the materialised tier contains

`migrate diff --from db --to tree --generate` with a scratch server compares PostgreSQL's
reading of the tree, and writes that reading: qualified names, PostgreSQL's names for the
tree's unnamed constraints, deparsed view queries. It applies to the database exactly; it is
not the tree's text. Without a scratch server the migration is written from the tree as
authored.

## The payload

`confiture drift --format json` and `confiture migrate diff --format json` carry
`"fidelity": "materialised"` when a scratch server read the tree back. The field is absent at
each command's default tier (`structural` for drift and `migrate diff --from db`,
`as_written` for two trees), so a payload from before the field existed reads the same.
