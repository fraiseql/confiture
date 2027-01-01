# Confiture Development Guide

**Project**: Confiture - PostgreSQL Migrations, Sweetly Done 🍓
**Version**: 1.50.0
**Last Updated**: December 6, 2026
**Current Status**: Production-Ready

> **Status**: Production-ready. Actively used in production since March 2026.

---

## 🎯 Project Overview

**Confiture** is a modern PostgreSQL migration tool for Python with a **build-from-scratch philosophy** and **4 migration strategies**. This document guides AI-assisted development.

### Core Philosophy

> **"Build from DDL, not migration history"**

The `db/schema/` directory is the **single source of truth**. Migrations are derived, not primary.

### The Four Mediums

1. **Build from DDL** (`confiture build`) - Fresh databases in <1s
2. **Incremental Migrations** (`confiture migrate up`) - ALTER for simple changes
3. **Production Sync** (`confiture sync`) - Copy data with anonymization
4. **Schema-to-Schema** (`confiture migrate schema-to-schema`) - Zero-downtime via FDW

---

## 📚 Essential Reading

Before coding, read these documents in order:

1. **[PRD.md](./PRD.md)** - Product requirements, user stories, success metrics
2. **[ARCHITECTURE.md](./ARCHITECTURE.md)** - Technical architecture and design decisions
3. **[docs/](./docs/)** - User guides and API documentation

---

## 🏗️ Development Methodology

### TDD Approach

Confiture follows **disciplined TDD cycles**:

```
┌─────────────────────────────────────────────────────────┐
│                    TDD CYCLE                            │
│                                                         │
│ ┌─────────┐  ┌─────────┐  ┌─────────────┐  ┌─────────┐ │
│ │   RED   │─▶│ GREEN   │─▶│  REFACTOR   │─▶│   QA    │ │
│ │ Failing │  │ Minimal │  │ Clean &     │  │ Verify  │ │
│ │ Test    │  │ Code    │  │ Optimize    │  │ Quality │ │
│ └─────────┘  └─────────┘  └─────────────┘  └─────────┘ │
└─────────────────────────────────────────────────────────┘
```

### TDD Discipline

**RED**: Write specific failing test
```bash
uv run pytest tests/unit/test_builder.py::test_build_schema_local -v
# Expected: FAILED (not implemented yet)
```

**GREEN**: Minimal implementation to pass
```bash
uv run pytest tests/unit/test_builder.py::test_build_schema_local -v
# Expected: PASSED (minimal working code)
```

**REFACTOR**: Clean up, optimize
```bash
uv run pytest tests/unit/test_builder.py -v
# All tests still pass after refactoring
```

**QA**: Full validation
```bash
uv run pytest --cov=confiture --cov-report=term-missing
uv run ruff check .
uv run ty check python/confiture/
```

---

## 🛠️ Technology Stack

### Core Dependencies

```toml
# pyproject.toml dependencies
[project.dependencies]
python = ">=3.14"
typer = ">=0.24"          # CLI framework
pydantic = ">=2.12.2"     # Configuration validation
pyyaml = ">=6.0"          # YAML parsing
psycopg = {version = ">=3.3", extras = ["binary", "pool"]}  # PostgreSQL driver
rich = ">=13.7"           # Terminal formatting
sqlglot = ">=28.0"        # SQL dialect-aware parsing (transpilation)
pglast = ">=8.7"          # PostgreSQL's own C parser (libpg_query) — the one parser

[project.optional-dependencies]
ast = []                  # empty alias: an older `fraiseql-confiture[ast]` still resolves

dev = [
    "pytest>=8.0",
    "pytest-asyncio>=0.23",
    "pytest-cov>=4.1",
    "pytest-json-report>=1.5",
    "ruff>=0.6",
    "ty>=0.0.7",           # Astral's type checker (replaces mypy)
    "maturin>=1.7",
]
```

### Architecture: one model

Confiture parses DDL once, reads the live catalog once, types what changed, and exposes
exactly that as the seam its consumers build on. Each "one X" below is a module and a
guard test; the guard fails on a second implementation, and its allow-list — where it
has one — is a table of **reasons**, each naming the different question a module asks.
An allow-list entry that matches nothing fails too, so an entry is an edit, never an
escape. Keep every guard green; when a change makes an entry match nothing, delete it
in the same change.

**One parser: pglast** (PostgreSQL's own C parser, `libpg_query`), a hard dependency.
There is no regex or sqlparse fallback: `tests/unit/test_single_parser.py` fails on a
fallback switch, an availability flag or a probe, and
`tests/unit/docs/test_no_optional_parser.py` fails on any document, help string or
docstring that tells a reader to install a parser confiture depends on. `[ast]` is an
empty alias kept so an older `fraiseql-confiture[ast]` still resolves. A file pglast
rejects is a **finding**, never a clean result: `IDEM_UNPARSEABLE`,
`PFLIGHT_UNPARSEABLE` (forces `window_safe: false`), lint's `UNPARSEABLE`, an
unclassified change-set entry, `DIFFER_400`. `core/parser_info.py` names the parser on
`confiture --version`'s second line and in every JSON payload's `parser` key.

**One lexer** — `core/sql_lexer.py` is the only module that tokenises SQL text
(`split_statements`, `strip_comments`, `tokens`, `code_text`, `directives`,
`blank_copy_blocks`, `copy_blocks`, `transaction_statements`), and `parse_file` is **the one way into the parser** for any
text a file holds: it blanks `COPY … FROM stdin` data, then parses once.
`tests/unit/test_one_parse_entry.py` fails on a `pglast` parser call elsewhere; its
allow-list names what each remaining caller parses that can never hold a `COPY` block
(one expression, one generated statement, one PL/pgSQL fragment, a catalog
definition). `tests/unit/test_no_silent_parse_failure.py` fails on an
`except ParseError` that answers with nothing (`[]`, `None`, `False`, `continue`); its
allow-list says who reports the failure instead. A regex elsewhere whose
pattern carries a lexical marker (`--`, `/*`, a dollar quote, a `'…'` shape, `stdin`,
`\.`) fails `tests/unit/test_one_sql_lexer.py`; a regex matching a statement's shape
counts against the shrink-only `sql_keyword_regex` budget. Read a `-- confiture:<name>`
directive through `directives()`. The scanner reads `parser_info.ascii_shadow` of the
text — one `x` per non-ASCII character, lexically the same to PostgreSQL — because
pglast reports a syntax error's offset in neither characters nor bytes once a
multibyte character precedes it, and this text is cut at that offset. A `COPY … FROM
stdin` block is **blanked, never stripped**: the text pglast reads keeps the file's length, lines and offsets, so every
`file:line` after the block stays true. The same blanking makes a file lint could not
parse cost that file rather than the build.

**One PL/pgSQL compiler call** — `core/plpgsql_parse.parse_body()` returns
`Compiled(tree, text, neutralised)`; `tests/unit/test_plpgsql_parse.py` pins the
shapes pglast 8's compiler refuses, and the trigger shapes its serialiser wrote as
invalid JSON before 8.5 (#272). Its catalogue stub refuses any schema-qualified type
outside `pg_catalog`/`public` and resolves an array of an unknown type to `_record`,
so the qualifier and the array suffix are blanked with spaces (offsets kept),
and which ones to blank is the compiler's answer — each blank is tested by putting it
back — never a model of PL/pgSQL's grammar. A serialisation is never edited: one that
does not decode raises, and the routine is named as unread. A body blanking cannot fix — on pglast 8 a type the stub does not know is a
`record`, which a multi-target `INTO` refuses (#558) — may have a declared variable's
type **substituted** with `text` (`Compiled.substituted`); the declaration sections say
where a type is written, the compiler which substitutions are needed, one at a time,
and `record` is never one. A substitution keeps every newline. Do not call
`pglast.parse_plpgsql` directly; do not replace the oracle with a grammar.

**One PL/pgSQL fragment reader** — `core/plpgsql_fragments.py` reads the SQL a compiled
body holds. How a `PLpgSQL_expr` is read depends on the slot it sits in — a statement,
an expression, an assignment target, a dynamic string — and `SLOTS[(node, slot)]` says
which, so `v := (SELECT count(*) …)` and a `FOR … IN EXECUTE` body are read, and a
fragment pglast rejects is an `UNREAD` finding, never `[]`. `fragments(compiled)` is
what `references` (and through it build_003, build_004 and prep-seed level 3) and
`data_assertions` read.
`tests/unit/test_one_fragment_reader.py` fails on a module that picks a `PLpgSQL_expr`
or its `query` out of a tree itself; its allow-list is empty.

**One TVIEW read graph** — `core/linting/tview_reads.py` reads every view, matview, TVIEW
(both spellings) and routine the build keeps once — its queries, where each node is
written, and the plain views and routines it reads — and walks a TVIEW's **chain** as
pg_tviews does: through plain views, stopping at a matview or another TVIEW, and through
routines only for a rule that reads bodies (pg_tviews sees a called function's tables
through `function_reads`, never through its body). `session_reads` and `tree_walks` read
it; a query pglast rejects is an unread holder, reported `degraded`.
`tests/unit/test_one_tview_read_graph.py` fails on a module that pairs `tview_calls` with
`tview_query_tree` or resolves a `RangeVar` to an inventory view itself; its allow-list
names `tview_preflight` (registered queries against a migration, no tree).
The graph also keeps every relation a holder names and answers whether it reads a column
(`reads_column`): `core/view_dependents.py` reads it, over each side's own statements, for
the views a column change must drop and create again (`DependentsDropped`/`DependentsRecreated`,
#765).

**`plpgsql_check` is an analysis engine, not a second parser** (`core/linting/bodies.py`,
the `body` rule family). Only a built schema knows that `v_pk` is `UUID`, so the DDL is
materialised into a throwaway database (`ExpectedSchemaDB.from_source()`) and PostgreSQL
is asked; its diagnosis is reported verbatim, message and SQLSTATE. The extension is in
no stock PostgreSQL, so the rule reports `skipped` rather than an empty result when it
cannot run, and the `plpgsql-check` CI leg is where it does.

**One migration scope** — `core/migration_scope.walk(sql)` is how a classifier reads a
migration's statements: each with the scope the statements before it leave
(`Step.before`/`after`: the transaction the file runs in, the constraints it added,
the TVIEWs it dropped). The replica classifier, the change-set walker and the TVIEW
preflight read it; `tests/unit/test_one_migration_walk.py` fails on one of them calling
the lexer itself. A fact that **tightens** a verdict (a constraint added → its
validation is `lock_risky`) matches by identity; one that **loosens** a verdict
matches only as written, and a statement the fold cannot read is never assumed. What the
database holds is the one outside fact: `walk(sql, start=Present(...))`, plain data
(never a connection, never `SchemaFacts` — that is glue), read under `migrate preflight
--against` and folded across the pending files by `preflight.pending_starts` through
`leaves` (an `IF NOT EXISTS` create, or a `pg_tviews_create_or_replace()`, of a relation it
lacks is a creation); absence loosens, so a name is held wherever it may be and anything unreadable
forgets the set.
The loosening fact they share is **a relation the file creates**: a plain `CREATE TABLE`,
`CREATE TABLE … AS`, `CREATE MATERIALIZED VIEW` or `pg_tviews_create()`, which PostgreSQL
proves new. `Scope.exempts(kind, …)` says whether an operation reaches only that relation
(`EXEMPT` lists the kinds; a `CASCADE`, a foreign key to a relation the file did not create,
or dropping one that holds such a key do not), and `migration_scope.targets(stmt)` names
what each operation of a statement acts on, for both classifiers: replica `safe`, tier
`additive`, a lock that blocks no one, no expand/contract plan. A drop, rename onto or
`SET SCHEMA` under any spelling, a `search_path` change, `ATTACH`/`INHERIT`, and any
`DO`/`CALL`/`EXECUTE` or function call forget it; `IF NOT EXISTS` never proves it.

**One creates directive** — `core/created_relations.py` writes and reads
`-- confiture:creates <relation>`. The generator writes one line per relation
`DifferSQLGenerator.creates()` names — a table or materialized view created with no
`IF NOT EXISTS` — only in a file that runs in one transaction (`runs_in_one_transaction`,
the predicate `migrate up` reads; the down follows the up); an autocommit file keeps
`IF NOT EXISTS` and declares nothing, because a failed one is run again from the top.
`declared()` is what `migrate validate`/`fix --idempotent` read: matched as written (the
loosening direction), each part folded as PostgreSQL folds it, and a line that names no
relation of one or two parts declares nothing. Preflight never reads it: its proof that a
relation is new is the plain `CREATE`. `tests/unit/test_one_creates_directive.py` fails on
the directive spelled or matched anywhere else; its allow-list is empty.

**One type canonicaliser** — `core/type_lattice.py`: `canonical_type` decides that
`int8` and `bigint` are one type, `same_type` whether two declarations are, and
`core/ddl_walk.type_name` reads a pglast `TypeName` for it (drops the `pg_catalog`
qualifier, keeps the array suffix). `tests/unit/test_one_type_canonicaliser.py`
allow-lists one other table, `ddl_walk`'s spelling table, which writes the upper-case
type a generated migration prints. A type's identity and its spelling are two fields,
deliberately: a signature drops typmods (PostgreSQL ignores them there) and a column
type keeps them, or `varchar(50)` and `varchar(100)` would compare equal.

**One path matcher** — `core/path_globs.py` answers "does this path, relative to its
include directory, match this configured glob", in **gitignore's** dialect: a pattern
with no `/` matches the filename at any depth, one with a `/` is left-anchored, `**`
spans zero or more components, `*` and `?` never cross a separator.
`PurePath.match`/`full_match`/`fnmatch` on a *path* elsewhere fails
`tests/unit/test_one_path_matcher.py`; its allow-list names the modules that match an
*object* name instead (a seed profile's globs are over bare filenames of a flat
listing, on purpose).

**One SQL-tree walk** — `core/builder.files_under` is how confiture lists a tree of
`.sql` files: every file under the directory, at any depth, sorted by path, the same
answer `include_dirs` builds from. A second walk was a second answer, and each one
disagreed with the first: level 1 read a nested seed level 5 never ran, `apply_seeds`
loaded the top level of a tree `validate_seeds` read whole, `migrate diff --to <dir>`
compared against a schema without its subdirectories. `tests/unit/test_one_sql_tree_walk.py`
fails on a `glob`/`rglob` of `.sql`, an `iterdir()` that keeps `.sql` files, or an
`os.walk` elsewhere; its allow-list, keyed
`module:receiver`, names the directories that are flat listings read by name
(migrations, schema snapshots, `.verify.sql` sidecars), not trees. A git ref is read
by `GitRepository.materialise` — the ref's include directories copied, unfiltered,
into a scratch tree — plus `SchemaBuilder._select()` over the copy, the only place
confiture lists a git tree: the same guard fails on a git argv naming `ls-tree`,
`ls-files`, `archive` or `cat-file` elsewhere, and its second table,
`ALLOWED_GIT_READS`, keyed `module:function`, names the materialiser's own functions.

**One schema read** — `core/schema_read.py`: a tree is read as the files it is made of
(`Segment`), **each parsed once, on its own** (`sql_lexer.parse_file` → `ParsedFile`,
`COPY … FROM stdin` data blanked, never stripped), into a `SchemaRead` carrying the
parsed files, the inventory, `ddl_objects`' declared objects, the warnings, the names
that need quotes, and two models — `model`, what the tree *writes*, and `catalogued`,
what PostgreSQL *holds* once it is applied (a partition with its parent's columns). A
reader comparing with a database reads `catalogued`; a reader generating DDL reads
`model`. Every object, column and index is placed **in the file that wrote it, at the
line in that file** — never at a line of the files joined together — and an `offset`
is the tree's (`ParsedFile.base` plus the offset in the file), so "declared before"
holds across files. A position is not what a column is (`compare=False`). `drift`,
`squash`, `migrate diff`, `platform.parse_schema`/`diff`, the signature checkers,
`compare_refs` (the `migrate validate` git checks) and `confiture lint` read through it; a file PostgreSQL rejects is `DIFFER_400`
(`SCHEMA_202` from drift, `UNPARSEABLE` from lint) naming that file and line, and
costs that file alone.

**One DDL reader: `core/ddl_walk.py`**, shared by every walker of a DDL tree.
- *ALTER folding.* `column_edit`, `adds_primary_key` and `object_edits` decide what an
  `ALTER`, `DROP` or rename does to the schema a tree declares. Every `AlterTableType`
  member is in `FOLDED`, `MODELLED_ELSEWHERE` or `NOT_AN_EXPECTED_SCHEMA_FACT`, and every
  `Alter…`/`Drop…`/`Rename…Stmt` node in `FOLDED_STATEMENTS`, `MODELLED_STATEMENTS` or
  `NOT_AN_EXPECTED_SCHEMA_STATEMENT` (`tests/unit/test_alter_subtypes_are_exhaustive.py`,
  `tests/unit/test_ddl_statement_kinds_are_exhaustive.py`);
  `tests/unit/test_one_alter_folder.py` fails on a module elsewhere that names an
  `AlterTableType` member. The fold is **order-aware** — `DROP TABLE IF EXISTS x;
  CREATE TABLE x (…);` is everyday DDL, and an order-blind fold deletes a table the tree
  declares.
- *Constraints.* `read_constraint(node, column=None)` returns a
  `schema_model.Constraint` or a `ColumnFact` wherever the grammar puts the node — on a
  column, at table level, in `ALTER TABLE … ADD CONSTRAINT` — and
  `read_column_constraints` folds a column's clauses in order (a trailing
  `DEFERRABLE` qualifies the constraint before it). Every `ConstrType` member is in
  `MODELLED_CONSTRAINTS` or `NOT_MODELLED_CONSTRAINTS`
  (`tests/unit/test_constraint_reader_is_exhaustive.py`). It is the one foreign-key reader:
  `tests/unit/test_one_constraint_reader.py` fails on a module that reads a key's
  fields off the node (`pktable`, `fk_attrs`, …) or matches one with a regex.
  `build.two_pass` (`core/fk_extractor.py`) cuts a key out of its `CREATE TABLE`
  by node location and writes it back through `constraint_body`. A key the model
  cannot hold whole (`ddl_walk.model_holds`: `MATCH FULL`, `SET NULL (col)`,
  `NOT ENFORCED`) stays where it was written. An unnamed constraint is
  identified by what it says, and generated DDL omits its `CONSTRAINT` clause so
  PostgreSQL names it as it would the author's own.
- *Column types.* `Column.type_key` is the identity (typmod kept), `raw_sql_type` the
  spelling generated DDL writes (`written_type`: the canonical name plus the parser's
  typmod, since pglast has already folded `INT` to `int4`), `type_text` the author's
  spelling a finding prints. A type the map does not know is kept exactly as the parser
  holds it, case included.

**One object list** — `core/ddl_objects.py` decides what a statement *defines* for
everything `migrate validate --require-migration` must notice (views, routines,
triggers, extensions, schemas, …), with two renderings: `definition` neutralises
`OR REPLACE`/`IF NOT EXISTS` so a view that gains one is the same view, `create_sql`
re-renders with the clause each kind supports so a generated migration re-applies.
Every `Create…Stmt` in pglast's grammar is in exactly one of `TRACKED_NODES`,
`MODELLED_ELSEWHERE` or `NOT_A_SCHEMA_OBJECT`
(`tests/unit/test_ddl_objects_are_exhaustive.py`). `ObjectRef` is a **bucket**, not an
identity: a routine's key carries its signature bucket and definitions are paired
inside it, so `fn(bigint)` and `fn(int8)` are one routine.

**One object identity** — `(schema, name)`, a missing qualifier folded to
`core/schema_identity.DEFAULT_SCHEMA`. Identity folds; **spelling never does**:
`qualified` prints what the author wrote and never invents `public.`, because a project
whose `search_path` is not `public` would have its generated DDL moved to another
schema. `tests/unit/test_one_object_identity.py` fails on a module that spells its own
`or "public"` or keys a model by a bare `.name`; both allow-lists are empty. Renames are
matched within one schema (moving a table between schemas is `SET SCHEMA`). Two
definitions of one `(schema, name)` are resolved by `duplicates.wins` — `build_001`'s
rule, so the diff reads the tree the build produces — and reported as `DIFFER_402`.

**One relation reference** — a relation one object names (a foreign key's target, an
index's table, a partition's parent, the table a change is on) is
`schema_model.RelationName`: schema and name, filled apart from the parser's
`RangeVar` and the catalog's two names, never joined and split again, because a quoted
name may hold a dot (`app."a.b"`). Compare `.identity`; write it with
`ddl_clauses.relation`. A name a caller types is read by `sql_lexer.name_parts`.
`tests/unit/test_one_relation_reference.py` fails on a module that splits text on a
dot; its allow-list names what each remaining split reads instead (a module path, a
file name, a configured label) or, for a type's key, that `naming_003` refuses the
dotted name it would misread. confiture supports only names that need no quotes:
`naming_003` and `naming_004` report the rest, `SchemaDiffer.compare` refuses them on
either side (`DIFFER_403`) so no generated statement writes one, the seam's
`parse_schema` and `introspect` refuse them too (`DIFFER_403`, `introspect` only in the
schemas it reads) so no model a consumer composes SQL from holds one, and generated DDL
still quotes through `quote_identifier`, and a model folds a quoted part as PostgreSQL does. A test of that second layer uses the
`quoted_names_allowed` fixture.

**One identifier quoter** — `core/schema_identity.quote_identifier` writes an identifier
into generated text, quoting it when PostgreSQL's own keyword lists (pglast's
`RESERVED` and `TYPE_FUNC_NAME`) or its characters need it; `identifier_identity` reads
one back. A role is an identity and a spelling like any object: `OwnershipExpectation`
carries `owner_identity` (compared) and `owner_spelling` (written). SQL that is
*executed* is a template string handed to psycopg (`{name:i}`), never this
(`tests/unit/test_one_sql_composition.py`, `tests/unit/test_template_parameters.py`).
`tests/unit/test_one_identifier_quoter.py` fails on a module elsewhere that doubles a
`"` into an identifier or undoubles one out of it; the allow-list is empty.

**One schema model** — `core/schema_model.py`: `Table`, `Column`, `Constraint`,
`Index`, `EnumType`, `Sequence`, `Routine`, `View`, `Trigger`, `TView` (a pg_tviews TVIEW), and the `SchemaModel` that
keys them by `ObjectRef`. It imports no parser and no driver (a subprocess test pins
that, which is why `confiture/core/__init__.py` resolves its names lazily).
`inventory.build_model(sql)` reads a DDL tree into it; the differ, drift and prep-seed
level 2 read that model, and the lint rules read the inventory it is built from. `tests/unit/test_one_schema_model.py` fails on a
class elsewhere named like a model type or carrying a model's fields; its allow-list
names the question each remaining class answers. `SchemaModel.to_json()` is the model's
one wire: sorted, byte-stable, published as `schema-model.schema.json`, and the model
goldens in `tests/fixtures/model_goldens/model/` are those bytes
(`tests/unit/test_port_parity_corpus.py`).

**One answer to where a value comes from** — `Column.value_source` (`ValueSource`:
identity, generated, sequence, value generator, expression, constant, none), derived from
the column's own fields and `Column.default_kind`, which each reader classifies from the
default's parse tree while it holds it (`ddl_walk.default_kind`). `writable_columns`
reads `filled_by_postgresql`, a rule asking whether a key can collide reads
`unique_without_author_input`; the two are kept apart (a `gen_random_uuid()` default is
writable). `tests/unit/test_one_value_source.py` fails on `SERIAL_TYPES` or a
`nextval(` string anywhere else.

**One tokeniser for a name's words** — `schema_identity.identifier_words`
(`stripeApiKey` → `stripe api key`) and `contains_words` (whole words, in order). A rule
matching a name by meaning reads it; `tests/unit/test_one_name_tokeniser.py` fails on a
`.split("_")` elsewhere unless the module writes a name or reads a fixed format.

**One numbering** — `core/tree_prefix.py` parses a prefix (`prefix_text`, `prefix_value`,
`bare_prefix`), decides how siblings are numbered (`numbering`: hex when any prefix
carries a hex letter, the modal width), and writes them (`format_prefix`, and
`prefixes`, the one sequence the allocator and `renumber` draw from, which skips a hex
value that would read as a word: `ab9` → `ac0`). `tests/unit/test_one_numbering.py`
fails on a tree tool that parses or formats a prefix itself.

**One `migration:` block reader** — `config/environment.migration_block(data, source)` reads
and validates a config's `migration:` block, wherever the file lives (#832): an absent block is
the defaults, a bad value or an unknown key is `CONFIG_002`. The migrate commands reach it
through `cli/commands/migrate/_settings.migration_settings(path)` (`None` only when the file is
absent). `tests/unit/test_one_migration_block_reader.py` fails on a `.get("migration", …)` or
a `MigrationConfig` built elsewhere; its allow-list is empty.

**One live reader** — `core/live_catalog.py` is the only module that reads schema facts
from `pg_catalog`, `information_schema` or the catalog views, into the same model
(`read`, plus routines, views and triggers). `tests/unit/test_one_live_reader.py` fails
on a SQL-shaped string naming the catalog anywhere else; its allow-list holds only
modules asking something that is not a schema fact (ownership, ACLs, dependency
graphs, confiture's own ledger, operational state). The parse side and the live side of
one tree are the same model — `tests/integration/test_parse_live_parity.py`, with each
normalisation it needs named and measured in `normalise_for_parity` — so drift
(`core/drift.py`) compares a model to a model, and a database built from its own DDL has
no drift by construction.

**One change union** — `core/schema_change.py`: a closed union of change variants and
the `SchemaDiff` that carries them, `to_wire()` per variant for the JSON. Every variant
declares an up renderer, a down renderer, a destructive verdict, an accompaniment class
and a risk tier from the one `RiskTier` taxonomy
(`tests/unit/test_schema_change_is_exhaustive.py`); `core/differ_sql.py` is the one
renderer, matching per group and closed by `assert_never`, and `core/ddl_clauses.py`
holds the one clause builder per element (`constraint_body`, `column_body`): the text
after `ADD` in an `ALTER` and the element in a `CREATE TABLE` are the same text. Assert
generated SQL by parsing it with pglast, never by matching strings.

**One comparison** — `SchemaDiffer.compare_sides(old, new, policy)` is the only place two
schemas are compared. The policy follows from who wrote each side (`SchemaModel.source`):
two trees `AUTHOR` (renames by similarity, everything as written), a tree and a database
`CATALOGUED` (every `PARITY_NORMALISATIONS` rule applied as code, no fuzzy renames, and
`policy.author` names the tree's side, whose unnamed constraints and indexes pair by what
they say whatever PostgreSQL named them), two databases `EXACT`. `migrate diff` (any
sides), `platform.diff`, `confiture drift` and `migrate validate --check-drift`/
`--require-migration` between two refs all ask it. **Drift is a rendering**:
`drift.DRIFT_OF` maps every change variant to a drift kind and severity or says why drift
has none (`tests/unit/test_drift_renders_the_engine.py` holds it exhaustive and fails on a
`_compare_*` in `drift.py`), and `tests/integration/test_drift_agrees_with_diff.py`
perturbs a built database one way at a time and holds every drift item to a diff change
on the same object. A fact no statement changes (column order) is an **observation**
(`schema_change.OBSERVATIONS`): no SQL, no tier, emitted only where a database is a side.
Drift kinds and severities are a fraisier contract: tell fraisier before moving one.

Each policy states its **fidelity** (`as_written`, `structural`, `materialised`): how
closely an expression is compared. With a scratch server (`scratch_url` in the
environment, `--scratch-url` on `drift` and `migrate diff`), `schema_sources.materialised_side`
builds the tree into a throwaway database (`ExpectedSchemaDB`) and reads it back, and
`MATERIALISED` compares PostgreSQL's reading with PostgreSQL's reading — every parity
rule but `analysed_expressions`, `view_definitions` and `standard_bodies`, so a CHECK,
an index predicate, a view's query and a `RETURN …` / `BEGIN ATOMIC` routine body
compare as stored. What the catalog reads by existence alone (a
domain, a type, an aggregate, a policy, …) keeps the tree's statement on that side, so
only its existence is compared and a migration still creates it; the side carries the
read's notes (`DIFFER_402`, `DIFFER_403`) too. A payload carries `"fidelity"` only when it is
`materialised`; `docs/reference/comparison-fidelity.md` says what each tier compares.
Every other comparator is a rendering of the engine too: the body checks hand it sides
whose statements carry one slot (`differ.slot_side`; `function_body_drift.changed_bodies`),
the signature checks ask `function_signature_drift.unpaired_routines` (`--require-migration`'s
over the routines of the two trees its DDL half compared, `GitSchemaBuilder.read_at_ref`,
never a changed file on its own), and the baseline
detector compares a database with each schema-history snapshot (model wire,
`<version>_<name>.json`) through `database_side`. `tests/unit/test_bodies_render_the_engine.py`
and `tests/unit/test_routines_are_paired_once.py` fail on a comparator of its own.

**One expression comparison** — `ddl_walk.same_value(old, new, slot=…, types=…, constants=…)`
decides whether two expressions are one value. A tree and a database compare a default as
a parse tree whose constants the database's server spells (`ConstantSpellings`, read by
`core/server_constants.py` and carried on the database's `Side`), each typed by its cast or
by the column; two trees or two databases compare as written.
`tests/unit/test_one_expression_comparison.py` fails on a module comparing an expression
field (`default`, `expression`, `where`, …) with `==`/`!=`, and on an expression field the
engine names that its table does not answer for.

**The seam** — `confiture.platform` re-exports what a tool builds on: `parse_schema`,
`introspect`, `diff`, `dependency_order`, `writable_columns`, `column_facts`,
`naming_hints`, `view_columns`, `view_reads`, `write_copy_seed`, `write_insert_seed`, `apply_seeds`, `validate_seeds`,
`tier_of`, the model types and the change union. A function that needs a database takes
a URL (confiture opens, commits and closes it) or any object meeting the `Connection`
Protocol (the caller owns its transaction). What the seam refuses it refuses in a
`ConfiturError` — `NotInModelError` is also a `KeyError` — never a driver's exception,
and a typo (a missing path, a bare `str` where names are expected) is never an empty
success. `tests/contract/test_platform_surface.py`
pins every name, signature and field; `tests/unit/test_platform_leaks_no_driver_types.py`
fails on a `pglast` or `psycopg` type in any signature; `docs/reference/platform-api.md`
is generated (`scripts/gen_platform_reference.py`). `confiture schema dump-model` writes
the model's wire from DDL or a live database, and
[the port's boundary](docs/architecture/rust-port-boundary.md)
(`scripts/gen_port_boundary.py`) places every `core/` module in the 2027 crate, in
Python glue, or outside the port.

**Confiture never switches a caller's connection.** A seam function or `MCPServer` that
is handed a connection runs in the mode it arrives in: when the call needs the other
one (`apply_seeds` and `validate_seeds` need a transaction, `MCPServer(conn)` needs
autocommit), `core/connection.require_mode` refuses with `CONFIG_013` (exit 5) before it
touches anything. Given a URL instead, confiture opens the connection in the mode it
needs and owns it. Flipping `autocommit` on a caller's connection would commit, or
abandon, work the caller has not finished.

#### Python migrations: the static evaluator

The SQL a `.py` migration hands to `self.execute(...)` / `self.execute_file(...)` is
resolved by `core/idempotency/static_eval/`, not by pattern-matching the call's
argument. It evaluates every form that is a pure function of the file's own text —
literals, names bound exactly once in the scope that reads them, `Path(__file__)`
arithmetic, file reads, whitelisted pure `str` methods, one-line reader helpers — and
refuses everything else with a `Refusal` code, a reason and a `remedy`. Scoping comes
from the stdlib `symtable`, never from an enumerated list of binding forms. **It never
imports, executes, `eval`s or `compile`s** — a guard test pins that.

- **Reach is a pinned table.** `tests/fixtures/idempotency_shapes/` holds one migration
  per argument shape and `tests/unit/idempotency/test_extractor_coverage.py` pins what each resolves to.
  Widening the grammar is an edit to that table; a refactor that narrows it fails the
  row that regressed. `CONFITURE_CORPUS_DIR=<dir of real .py migrations>` enables a
  floor test on a real corpus.
- **Test fixtures for "dynamic SQL" use a loop variable or a parameter.**
  `sql = "…"; self.execute(sql)` resolves; a test built on it proves nothing.

Every file-naming shape (`execute_file`, `read_text`, the runtime's
`Migration.execute_file`, the import checker's IMP010) resolves through
`core/sql_path.py`: project root → the migration's directory → cwd, first existing file
wins; static analyzers additionally confine the winner to the project root. Do not add
a fourth resolver.

#### pglast: one major

Confiture depends on **`pglast>=8.7`, uncapped**: one major, which `uv.lock` pins. 8.7 is
the printer that spells the expressions the model's wire and the goldens hold, so every
install writes the same bytes; 8.5 was the first pglast whose libpg_query serialises a
trigger body as valid JSON (#272), and 8 embeds PostgreSQL 18's grammar, so 18's
constraint attributes are readable.

**Never compare a parse-node enum against a literal ordinal.** PostgreSQL 18 inserted a
member into `AlterTableType`, so pglast 8 renumbered everything after it: a literal
silently stops matching, the walker drops the operation, and a replica-unsafe migration
reads `window_safe: true`. Resolve by name through the one shared module:

```python
from confiture.core._pglast_enums import member as _pg_member

_AT_DROP_COLUMN = _pg_member("AlterTableType", "AT_DropColumn")
```

Add the member to `REQUIRED_MEMBERS` there — `tests/unit/test_pglast_enum_binding.py`
enumerates from it, and checks inline literals (`if sub_int == 17:`) as well as constant
blocks. If a member is missing, `enums_are_usable()` raises `CONFIG_011` naming the
installed pglast at first use, so a later major that drops or renames one refuses to
start rather than misreading DDL.

### Native extension (schema hash only)

Confiture bundles one native function, `confiture._core.hash_files`, behind
`SchemaBuilder.compute_hash()`. It computes byte-for-byte the digest the Python
path computes (a parity test holds it) and is absent on an sdist/editable
install without a Rust toolchain — the Python path then runs and says so once
at INFO. Building the schema is pure Python.

```toml
# Cargo.toml
[dependencies]
pyo3 = { version = "0.23", default-features = false, features = ["macros"] }
sha2 = "0.10"             # Hashing
```

`scripts/cargo-test.sh` runs the crate tests (they link libpython, so the script
puts the interpreter's `LIBDIR` on the loader path; the `extension-module` feature
is on only for maturin); `[lints]` forbid `unsafe` and deny `clippy::all` + `pedantic`.

> ⚠️ **`confiture-core` (this PyO3 crate) is a performance accelerator for the
> Python package, NOT the start of a Rust rewrite.** Confiture's **1.x line is
> Python**; a full **Rust 2.x port** is a separate, planned, scoped milestone for
> **Q3–Q4 2027** (per `fraise-stack/ROADMAP.md`), shaped as a standalone crate
> that `fraisier-core` embeds — not a fold-in. Do not begin divergent Rust
> migration-engine work in this crate or conflate it with the port. Confiture is
> also an **ops-path-only** concern (invoked by fraisier at deploy time via the
> [fraisier adapter contract](./docs/reference/fraisier-adapter-contract.md));
> there is no `fraiseql`-core dependency on it. See ARCHITECTURE.md Decision 8.

---

## 📁 Project Structure

The tree below is generated from the repository by `scripts/gen_tree.py` (`--check` runs in CI;
`--write` refreshes it). A module's comment is the first line of its docstring — write the docstring,
not the tree.

<!-- BEGIN GENERATED: tree -->
```
confiture/
├── python/confiture/
│   ├── __init__.py               # Confiture: PostgreSQL migrations, sweetly done 🍓
│   ├── error_code_table.py       # The error-code catalog as data: one mapping per code, no logic
│   ├── error_codes.py            # Error code registry and definitions for structured error handling
│   ├── exceptions.py             # Confiture exception hierarchy
│   ├── sql_text.py               # The text of a statement confiture executes, for a message, a log line o…
│   ├── url_redaction.py          # DSN credential helpers (core-side, import-safe)
│   ├── cli/
│   │   ├── __init__.py
│   │   ├── dry_run.py            # Dry-run mode helpers for CLI integration
│   │   ├── dsn.py                # Database-URL resolution for the CLI (#152 precedence contract) and the…
│   │   ├── error_json.py         # Structured error envelope + JSON-aware CLI error boundary (issue #145)
│   │   ├── generate.py           # CLI commands for the `confiture generate` subcommand group
│   │   ├── git_validation.py     # CLI helpers for git-aware schema validation
│   │   ├── help_text.py          # A command's help as paragraphs Rich can re-wrap: a sentence's line brea…
│   │   ├── helpers.py            # Shared helpers for Confiture CLI commands
│   │   ├── idempotency.py        # ``migrate validate --idempotent`` / ``migrate fix --idempotent``: scopi…
│   │   ├── lint_formatter.py     # Output formatting for linting results
│   │   ├── main.py               # Main CLI entry point for Confiture
│   │   ├── markup.py             # What confiture prints as data, and what it prints as its own markup
│   │   ├── options.py            # Shared CLI option factories and the option aliases more than one comman…
│   │   ├── ownership.py          # ``migrate fix --ownership``: apply the ownership expectation to a live…
│   │   ├── plugins.py            # Commands other distributions add to ``confiture``: the ``confiture.plug…
│   │   ├── prep_seed_formatter.py # Formatter for prep-seed validation reports
│   │   ├── schema_to_schema.py   # ``confiture migrate schema-to-schema`` — Medium 4 (FDW) CLI
│   │   ├── seed.py               # CLI commands for seed data validation
│   │   ├── seed_copy.py          # ``confiture seed convert``: the COPY-format tool
│   │   ├── seed_drift.py         # ``confiture seed drift``: compare the seeded rows of a seed-built datab…
│   │   ├── sync.py               # ``confiture sync`` — Medium 3 (Production Data Sync) CLI
│   │   ├── test_db.py            # ``confiture test-db``: provision isolated template/clone test databases
│   │   ├── commands/             # CLI command modules for Confiture (37 modules)
│   │   └── formatters/           # (9 modules)
│   ├── config/                   # Configuration module for Confiture
│   │   ├── __init__.py           # Configuration module for Confiture
│   │   ├── _env_vars.py          # Shared ``${VAR}`` expansion for Confiture YAML configuration
│   │   ├── environment.py        # Configuration models for Confiture
│   │   └── project.py            # The facts true in every environment of a project: ``db/project.yaml``
│   ├── core/                     # Core migration execution and schema building components
│   │   ├── __init__.py           # Core migration execution and schema building components
│   │   ├── _pglast_enums.py      # Name-resolved PostgreSQL parse-node enum members (issue #192)
│   │   ├── backfill.py           # The batched backfill between expand and contract: bounded, observable,…
│   │   ├── backfill_gate.py      # The backfill gate: a generated step the author completes before ``migra…
│   │   ├── baseline_detector.py  # Which migration level a live database is at, read against the schema-hi…
│   │   ├── bootstrap.py          # ``confiture bootstrap`` planner and executor (issue #137 part 1)
│   │   ├── build_order.py        # Whether a build order survived a renumbering: the build's selection at…
│   │   ├── builder.py            # Schema builder - builds PostgreSQL schemas from DDL files
│   │   ├── change_order.py       # The order a generated migration applies its changes in: one PostgreSQL…
│   │   ├── checksum.py           # Migration file checksum computation and verification
│   │   ├── connection.py         # Database connection management for CLI commands
│   │   ├── cor_extractor.py      # Extract CREATE OR REPLACE targets from pending migrations
│   │   ├── created_by_up.py      # What a migration's up created that its down may drop: an extension or a…
│   │   ├── created_relations.py  # The relations a migration says it creates: ``-- confiture:creates <rela…
│   │   ├── cte_debugger.py       # CTE step-through debugger: execute each CTE in isolation to find failur…
│   │   ├── data_assertions.py    # A `RAISE EXCEPTION` guarded on data inside a migration, which `migrate…
│   │   ├── ddl_clauses.py        # Where a column and a constraint become DDL text: one clause each, every…
│   │   ├── ddl_objects.py        # The schema objects a DDL tree defines, and what makes two of them the s…
│   │   ├── ddl_walk.py           # Helpers shared by the AST walkers that read DDL, and what a statement m…
│   │   ├── dependent_objects.py  # Live dependent-objects checker for ``migrate preflight``
│   │   ├── desired_state.py      # Where ``migrate diff`` reads its desired state from (issue #196)
│   │   ├── destructive.py        # The destructive gate: who may generate, and who may apply, a migration…
│   │   ├── differ.py             # Schema differ for detecting database schema changes
│   │   ├── differ_sql.py         # Render a schema change as DDL: the up and the down each variant is, in…
│   │   ├── drift.py              # Schema drift detection for Confiture
│   │   ├── dry_run.py            # SAVEPOINT-based dry-run execution with guaranteed rollback
│   │   ├── dry_run_summary.py    # The ``--dry-run`` summary: what confiture knows about the pending migra…
│   │   ├── error_context.py      # Enhanced error context system for user-friendly error messages
│   │   ├── error_handler.py      # CLI error handler for structured error output
│   │   ├── expand_contract.py    # The expand/contract plan: the classifier's online advice as explicit, c…
│   │   ├── expected_db.py        # Build an "expected" schema into a throwaway database for pg-normalised…
│   │   ├── fk_extractor.py       # Two-pass foreign keys: every table first, then every foreign key (``bui…
│   │   ├── function_body_checker.py # Check that function/procedure body changes include an accompanying migr…
│   │   ├── function_body_drift.py # Function body drift detection
│   │   ├── function_body_normalizer.py # Normalise PostgreSQL function bodies for drift comparison
│   │   ├── function_signature_checker.py # Check that function parameter type changes include DROP FUNCTION for ol…
│   │   ├── function_signature_drift.py # Detect stale function overloads by comparing the routines a tree declar…
│   │   ├── git.py                # Git integration for schema validation
│   │   ├── git_accompaniment.py  # Migration accompaniment validation
│   │   ├── git_schema.py         # Schema building and comparison from git refs
│   │   ├── grant_accompaniment.py # Grant accompaniment validation
│   │   ├── import_checker.py     # Import-check validation for Python migration modules
│   │   ├── large_tables.py       # Large table migration patterns
│   │   ├── ledger.py             # Migration ledger existence probe
│   │   ├── live_catalog.py       # The one reader of a live database's schema: ``pg_catalog`` in, the sche…
│   │   ├── lock_profile.py       # What lock a DDL operation takes, and whether it rewrites the heap (issu…
│   │   ├── locking.py            # Distributed locking for migration coordination
│   │   ├── mcp_http.py           # HTTP transport adapter for MCPServer using FastAPI
│   │   ├── mcp_server.py         # MCPServer: exposes Confiture operations and PostgreSQL functions as MCP…
│   │   ├── migration_analyzer.py # Analyze migration SQL for non-transactional statements
│   │   ├── migration_down.py     # Whether a Python migration's ``down()`` does anything, read from its so…
│   │   ├── migration_generator.py # Migration file generator from schema diffs
│   │   ├── migration_grant_extractor.py # Static extraction of ``CREATE TABLE`` and ``GRANT`` statements from a
│   │   ├── migration_reads.py    # Which files a migration reads at run time, and which of them sit under…
│   │   ├── migration_scope.py    # One migration scope: what the statements before this one did, as every…
│   │   ├── migration_verifier.py # Migration verification using .verify.sql sidecar files
│   │   ├── migrator.py           # The migrator's public face: :class:`Migrator`, :class:`MigratorSession`…
│   │   ├── model_facts.py        # What the model says about the objects in it, for a caller that writes i…
│   │   ├── ownership_fixer.py    # Auto-fixer for ownership coverage gaps in migration files (issue #124)
│   │   ├── parser_info.py        # What parses the SQL: pglast's version and the PostgreSQL grammar it emb…
│   │   ├── path_globs.py         # The one path matcher: does this path, relative to its include directory…
│   │   ├── pg_tviews_update.py   # Bring a database's pg_tviews catalog to the library its server loaded (…
│   │   ├── pgtap_generator.py    # Generate pgTAP test scaffolds from PostgreSQL functions
│   │   ├── plpgsql_fragments.py  # Every SQL fragment in a compiled PL/pgSQL body, read by the statement i…
│   │   ├── plpgsql_parse.py      # Compiling a PL/pgSQL body with a compiler that has no catalogue (#270,…
│   │   ├── policy_expressions.py # Whether two policies' ``USING`` and ``WITH CHECK`` say the same thing
│   │   ├── preconditions.py      # Migration preconditions for fail-fast validation
│   │   ├── preflight.py          # Pre-flight migration checks
│   │   ├── progress.py           # Progress tracking for long-running operations
│   │   ├── psql_applier.py       # Shared COPY-aware SQL applier backed by ``psql``
│   │   ├── relation_exclusion.py # The relations another tool owns, left out of a comparison: ``diff.exclu…
│   │   ├── restorer.py           # Three-phase pg_restore orchestrator
│   │   ├── risk_tier.py          # Risk-tier taxonomy for the migration-adapter seam (issue #197)
│   │   ├── schema_analyzer.py    # Schema analysis and validation for dry-run mode
│   │   ├── schema_artifact.py    # Cacheable schema-artifact dumper (Medium 1, CI provisioning)
│   │   ├── schema_change.py      # What changed between two schema trees: one variant per kind, closed, an…
│   │   ├── schema_exporter.py    # The JSON schemas confiture publishes, and the one place they come from
│   │   ├── schema_facts.py       # What a live database can tell preflight that migration files cannot (is…
│   │   ├── schema_identity.py    # Where an unqualified schema object lands: the one default schema
│   │   ├── schema_model.py       # The one model of what a schema declares: tables, types, sequences, rout…
│   │   ├── schema_read.py        # One read of DDL: the files it came from in, statements, objects and the…
│   │   ├── schema_snapshot.py    # Schema history snapshot writer
│   │   ├── schema_sources.py     # Where a schema is read from: DDL text, files, a project's build, or a l…
│   │   ├── schema_to_schema.py   # Schema-to-Schema Migration using Foreign Data Wrapper (FDW)
│   │   ├── server_constants.py   # How a server spells a tree's constants, so a default is compared as a v…
│   │   ├── sql_lexer.py          # The one SQL lexer: libpg_query's scanner and parser, nothing hand-writt…
│   │   ├── sql_path.py           # Where does a SQL-file path written in a migration point? One answer
│   │   ├── sql_utils.py          # Shared SQL utility functions
│   │   ├── squash.py             # Retire old migrations into one baseline: the schema they build, as one…
│   │   ├── ssh_tunnel.py         # SSH tunnel context manager for remote database access
│   │   ├── step_runner.py        # Drive an expand/contract plan stage by stage, with a checkpoint after e…
│   │   ├── strategy.py           # Migration strategy header parser
│   │   ├── stub_generator.py     # Generate typed Python wrapper stubs from PostgreSQL functions
│   │   ├── syncer.py             # Production data synchronization
│   │   ├── temp_database.py      # Temporary database lifecycle and pg_dump wrapper
│   │   ├── test_db.py            # Test-database provisioning primitive (CI-path)
│   │   ├── translations.py       # Which entity rows have no translation in a required locale, counted liv…
│   │   ├── tree_allocator.py     # SQL function tree file allocation
│   │   ├── tree_prefix.py        # What a numbered filename's prefix is, and where the file it names sorts
│   │   ├── tree_renumber.py      # SQL function tree renumber — safe file-move with cross-reference rewrit…
│   │   ├── tview_preflight.py    # What preflight says about a migration that a pg_tviews TVIEW cannot sur…
│   │   ├── type_lattice.py       # Is an `ALTER COLUMN … TYPE` widening or narrowing (issue #199)?
│   │   ├── unified_linter.py     # Unified SQL linter orchestrating Squawk, SQLFluff, and other tools
│   │   ├── view_body_drift.py    # View (and materialized-view) body-drift detection
│   │   ├── view_dependents.py    # The views a column change is refused under: what a migration drops and…
│   │   ├── view_facts.py         # What a view outputs and what it reads, answered from the model alone (#…
│   │   ├── view_manager.py       # View dependency manager for ALTER COLUMN TYPE migrations
│   │   ├── _migrator/            # (23 modules)
│   │   ├── anonymization/        # PII anonymization framework (library API) (24 modules)
│   │   ├── change_set/           # The preflight change set: what a migration set changes, and how risky i… (6 modules)
│   │   ├── hooks/                # Enhanced Hook System (18 modules)
│   │   ├── idempotency/          # Idempotency validation for SQL migrations (20 modules)
│   │   ├── introspection/        # Introspection layer for PostgreSQL schemas, functions, and dependencies (5 modules)
│   │   ├── linting/              # Rule Library System (47 modules)
│   │   ├── replica/              # Replica-aware forward-compatibility analysis (issue #139) (3 modules)
│   │   ├── scaffold/             # Scaffold package — pluggable SQL function file generation (4 modules)
│   │   ├── seed/                 # Seed data management and optimization (31 modules)
│   │   └── validation/           # Validation orchestration for ``confiture migrate validate`` modes (17 modules)
│   ├── models/                   # Confiture migration models
│   │   ├── __init__.py           # Confiture migration models
│   │   ├── debug_models.py       # Data models for CTE step-through debugging
│   │   ├── error.py              # Error models for structured error handling: the severity every error an…
│   │   ├── function_info.py      # Data models for PostgreSQL function/procedure introspection
│   │   ├── git.py                # Data models for git-based validation reports
│   │   ├── introspection.py      # Data models for schema introspection output
│   │   ├── lint.py               # Linting models for schema validation
│   │   ├── mcp_models.py         # Data models for MCP (Model Context Protocol) server
│   │   ├── migration.py          # Migration base class for database migrations
│   │   ├── pgtap_models.py       # Data models for pgTAP test scaffold generation
│   │   ├── preflight.py          # Models for the preflight dependent-objects check
│   │   ├── results.py            # Command result models for structured output
│   │   ├── schema.py             # A schema change as it crosses a wire: :class:`WireChange`
│   │   ├── sql_file_migration.py # SQL file-based migrations
│   │   ├── stub_models.py        # Data models for Python stub generation from PostgreSQL functions
│   │   ├── unified_lint.py       # Models for unified SQL linting results
│   │   └── warnings.py           # The build-time warning every envelope that carries ``warnings[]`` repor…
│   ├── platform/                 # The seam a tool builds on: one schema model, what changed, and what a w…
│   │   └── __init__.py           # The seam a tool builds on: one schema model, what changed, and what a w…
│   ├── schemas/                  # The JSON schemas confiture publishes: the one source
│   │   └── __init__.py           # The JSON schemas confiture publishes: the one source
│   ├── sql/
│   │   └── __init__.py
│   └── testing/                  # Confiture Migration Testing Framework
│       ├── __init__.py           # Confiture Migration Testing Framework
│       ├── loader.py             # Migration loader utility for testing
│       ├── pytest_plugin.py      # Pytest plugin for confiture migration testing
│       ├── sandbox.py            # Migration testing sandbox
│       ├── worker_db.py          # Per-worker test-database name/URL resolution for pytest-xdist
│       ├── fixtures/             # Test fixtures and utilities for Confiture migration testing (4 modules)
│       ├── frameworks/           # Testing frameworks for Confiture migration validation (3 modules)
│       └── pytest/               # Pytest integration for confiture migration testing (1 module)
│
├── tests/                        # unit (no database), integration, e2e, contract, performance
│   ├── contract/
│   ├── e2e/
│   ├── fixtures/
│   ├── integration/
│   ├── performance/
│   └── unit/
│
├── db/                           # the repo's own schema, migrations and snapshots
│   ├── environments/
│   ├── schema/
│   └── schema_history/
│
├── docs/                         # the mkdocs site: guides, reference, api, features
│   ├── api/
│   ├── architecture/
│   ├── features/
│   ├── guides/
│   ├── operations/
│   ├── reference/
│   ├── release-notes/
│   ├── research/
│   └── security/
│
├── examples/                     # runnable example projects (examples.yml runs them in CI)
├── plugins/                      # distributions that add commands through confiture.plugins (pgGit)
│   └── fraiseql-confiture-pggit/
│
├── scripts/                      # generators (--check in CI) and developer helpers
├── src/                          # the confiture._core extension (file hashing)
├── ci/                           # local Dagger pipeline mirroring quality-gate.yml
│   └── pg-tviews/
│
├── .github/workflows/
│   ├── examples.yml
│   ├── lockfile-bump.yml
│   ├── migration-deployment-gates.yml
│   ├── migration-performance.yml
│   ├── publish.yml
│   ├── python-version-matrix.yml
│   └── quality-gate.yml
│
├── pyproject.toml
├── uv.lock
├── Cargo.toml
├── Cargo.lock
├── mkdocs.yml
├── docker-compose.yml
├── ARCHITECTURE.md
├── PRD.md
├── CLAUDE.md
├── CHANGELOG.md
└── README.md
```
<!-- END GENERATED: tree -->

---

## 🧪 Testing Strategy

### Test Pyramid

```
        ┌─────────────┐
        │     E2E     │  10% - Full workflows
        │   (slow)    │
        ├─────────────┤
        │ Integration │  30% - Database operations
        │  (medium)   │
        ├─────────────┤
        │    Unit     │  60% - Fast, isolated
        │   (fast)    │
        └─────────────┘
```

### Test Categories

**Unit Tests** (60% of tests):
```python
# tests/unit/test_builder.py
def test_find_sql_files():
    """Test file discovery without database"""
    builder = SchemaBuilder(env="test")
    files = builder.find_sql_files()
    assert len(files) > 0
    assert all(f.suffix == ".sql" for f in files)
```

**Integration Tests** (30% of tests):
```python
# tests/integration/test_build_local.py
@pytest.mark.asyncio
async def test_build_creates_database(test_db):
    """Test actual database creation"""
    builder = SchemaBuilder(env="test")
    await builder.build()

    # Verify tables exist
    async with test_db.connection() as conn:
        result = await conn.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public'")
        assert result.scalar() > 0
```

**E2E Tests** (10% of tests):
```python
# tests/e2e/test_complete_workflow.py
def test_full_migration_cycle():
    """Test: init -> build -> migrate -> verify"""
    runner = CliRunner()

    # Initialize
    result = runner.invoke(cli, ["init"])
    assert result.exit_code == 0

    # Build
    result = runner.invoke(cli, ["build", "--env", "test"])
    assert result.exit_code == 0

    # Migrate
    result = runner.invoke(cli, ["migrate", "up"])
    assert result.exit_code == 0
```

### Running Tests

```bash
# All tests
uv run pytest

# Unit tests only (fast)
uv run pytest tests/unit/ -v

# Integration tests (requires PostgreSQL)
uv run pytest tests/integration/ -v

# With coverage
uv run pytest --cov=confiture --cov-report=html

# Watch mode (during development)
uv run pytest-watch

# Specific test
uv run pytest tests/unit/test_builder.py::test_find_sql_files -v
```

---

## 🌱 Prep-Seed Validation

Confiture includes a comprehensive **5-level prep-seed validation system** for catching data transformation issues before deployment.

### Overview

The prep-seed pattern transforms UUID-based foreign keys into BIGINT keys using resolution functions. The validation system catches common issues:
- ❌ Seed files targeting wrong schemas (Level 1)
- ❌ Schema mapping mismatches (Level 2)
- ❌ Schema drift in resolution functions (Level 3)
- ❌ Missing tables/columns at runtime (Level 4)
- ❌ NULL FKs and constraint violations after execution (Level 5)

### Quick Usage

```python
from pathlib import Path
from confiture.core.seed.validation.prep_seed.orchestrator import (
    OrchestrationConfig,
    PrepSeedOrchestrator,
)

# Configure validation
config = OrchestrationConfig(
    max_level=5,  # Run all levels
    seeds_dir=Path("db/seeds/prep"),
    schema_dir=Path("db/schema"),
    database_url="postgresql://localhost/test",  # Required for levels 4-5
    level_5_mode="comprehensive",  # Check all constraints
)

# Run validation
orchestrator = PrepSeedOrchestrator(config)
report = orchestrator.run()

# Check results
if report.has_violations:
    for v in report.violations:
        print(f"[{v.severity}] {v.message}")
```

### Validation Levels

| Level | Type | Speed | Use Case | Database |
|-------|------|-------|----------|----------|
| 1 | Seed files | ~1s | Pre-commit | ✗ |
| 2 | Schema consistency | ~2s | Pre-commit | ✗ |
| 3 | Resolution functions | ~3s | Pre-commit | ✗ |
| 4 | Runtime compatibility | ~10s | CI/CD | ✓ |
| 5 | Full execution | ~30s | Integration tests | ✓ |

### Configuration Options

```python
OrchestrationConfig(
    # Required
    max_level: int,              # 1-5: which levels to run
    seeds_dir: Path,             # Location of seed files
    schema_dir: Path,            # Location of schema files

    # Optional
    database_url: str | None = None,      # Required for levels 4-5
    stop_on_critical: bool = True,        # Halt on CRITICAL violations
    show_progress: bool = True,           # Show progress indicators

    # Schema customization
    prep_seed_schema: str = "prep_seed",   # Schema for prep tables
    catalog_schema: str = "catalog",       # Schema for final tables
    tables_to_validate: list[str] | None = None,  # Specific tables
    level_5_mode: str = "standard",       # "standard" or "comprehensive"
)
```

### Example: CI/CD Integration

```bash
#!/bin/bash

# Static validation (no database, ~5s)
python -c "
from pathlib import Path
from confiture.core.seed.validation.prep_seed.orchestrator import (
    OrchestrationConfig,
    PrepSeedOrchestrator,
)

config = OrchestrationConfig(
    max_level=3,
    seeds_dir=Path('db/seeds/prep'),
    schema_dir=Path('db/schema'),
)
orchestrator = PrepSeedOrchestrator(config)
report = orchestrator.run()

if report.has_violations:
    print('❌ Static validation failed')
    exit(1)
"

# Full validation with database (~40s)
python -c "
import os
from pathlib import Path
from confiture.core.seed.validation.prep_seed.orchestrator import (
    OrchestrationConfig,
    PrepSeedOrchestrator,
)

config = OrchestrationConfig(
    max_level=5,
    seeds_dir=Path('db/seeds/prep'),
    schema_dir=Path('db/schema'),
    database_url=os.environ['DATABASE_URL'],
    level_5_mode='comprehensive',
    stop_on_critical=True,
)
orchestrator = PrepSeedOrchestrator(config)
report = orchestrator.run()

# Fail on CRITICAL violations
critical_count = len([v for v in report.violations if v.severity == 'CRITICAL'])
if critical_count > 0:
    print(f'❌ {critical_count} critical violations found')
    exit(1)
"

echo "✅ All seed validation passed"
```

### Testing

Unit tests for the orchestrator:
```bash
uv run pytest tests/unit/seed_validation/prep_seed/test_orchestrator.py -v
```

Integration tests with database:
```bash
uv run pytest tests/integration/test_orchestrator_integration.py -v
```

### See Also

- **[Prep-Seed Validation Guide](./docs/guides/prep-seed-validation.md)** - Comprehensive guide
- **[Example: Prep-Seed Project](./examples/06-prep-seed-validation)** - Working example

---

## 🚀 Development Workflow

### Setting Up

```bash
# Clone repository
git clone https://github.com/evoludigit/confiture.git
cd confiture

# Install uv (if not installed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Create virtual environment and install dependencies
uv sync --all-extras

# Install pre-commit hooks
uv run pre-commit install

# Verify installation
uv run confiture --version
```

### Daily Development

```bash
# 1. Create feature branch
git checkout -b feature/schema-diff

# 2. Write failing test (RED)
vim tests/unit/test_differ.py
uv run pytest tests/unit/test_differ.py::test_detect_column_rename -v
# Should FAIL

# 3. Implement minimal code (GREEN)
vim python/confiture/core/differ.py
uv run pytest tests/unit/test_differ.py::test_detect_column_rename -v
# Should PASS

# 4. Refactor (REFACTOR)
vim python/confiture/core/differ.py
uv run pytest tests/unit/test_differ.py -v
# All tests still pass

# 5. Quality checks (QA)
uv run ruff check .
uv run ty check python/confiture/
uv run pytest --cov=confiture

# 6. Commit (pre-commit hooks run automatically)
git add .
git commit -m "feat: detect column rename in schema diff"

# 7. Push and create PR
git push origin feature/schema-diff
```

---

## 🎨 Code Style

### Python Style Guide

Follow **PEP 8** with these additions:

```python
# Good: Descriptive names
def build_schema_from_ddl_files(env: str) -> str:
    """Build schema by concatenating DDL files for given environment."""
    ...

# Bad: Vague names
def build(e: str) -> str:
    ...

# Good: Type hints everywhere
def find_sql_files(self, directory: Path) -> list[Path]:
    return sorted(directory.rglob("*.sql"))

# Bad: No type hints
def find_sql_files(self, directory):
    return sorted(directory.rglob("*.sql"))

# Good: Docstrings (Google style)
def migrate_up(self, target: str | None = None) -> None:
    """Apply pending migrations up to target version.

    Args:
        target: Target migration version. If None, applies all pending.

    Raises:
        MigrationError: If migration fails.

    Example:
        >>> migrator = Migrator(env="production")
        >>> migrator.migrate_up(target="003_add_user_bio")
    """
    ...
```

### Formatting

```bash
# Auto-format with ruff
uv run ruff format .

# Check code
uv run ruff check .

# Type checking (using Astral's ty type checker)
uv run ty check python/confiture/
```

### Adding or changing a CLI option

`docs/reference/cli.md` carries one generated block per command (usage,
arguments, options) between `<!-- BEGIN GENERATED: cli confiture … -->` markers.
After changing a Typer command run `python scripts/gen_cli_reference.py --write`
and keep the hand prose around the block; `--check` (and
`tests/unit/docs/test_doc_sync_cli.py`) fails on a stale block, an undocumented
flag, an example using a flag the command has not got, or a section for a
command that does not exist.

### Printing to the console

confiture prints through `cli/markup.py`'s `Printer` (`helpers.console`,
`helpers.error_console`): it takes a `t"…"` template, a literal or a Rich
renderable, never a computed `str` — ty's `invalid-argument-type` is an error under
`cli/`, so `out.print(name)` does not type-check. A template's literal text is
confiture's markup; `render(t)` writes each interpolation as data (credentials
masked, control characters escaped, brackets escaped) unless it is a `Markup`
confiture built (`markup(…)`) or a nested template. Text that is data whole is a
`rich.text.Text`. A table is `markup.Table`, whose cells are templates;
`printer.rich` is handed to a Rich object that draws (`Progress(console=out.rich)`),
never printed through. `tests/unit/test_console_prints_templates.py` fails on a
Rich `Console`/`Table` built elsewhere, `.rich` printed through, an f-string
printed, or `verbatim(` outside `markup.py`; `core/` cannot import `cli/`, so its
two printing modules are listed there with that reason.

### Adding a `confiture lint` rule

Register it in `python/confiture/core/linting/rule_registry.py` — **do not add a
per-rule CLI flag.** `--select` / `--ignore` / `--list-rules` are driven by that
registry (#150), and the three flags that predate it (`--replica-safe`,
`--check-tenant-isolation`, `--check-security-definer`) survive only as aliases.
A rule that emits violations without a registry entry still reports (unregistered
codes are never filtered out), but it is invisible to `--list-rules` and cannot
be selected or ignored.

Confiture runs `E, W, F, I, B, C4, UP, ARG, SIM`, `RUF`, `ERA`, `PTH`, `PERF`,
`PL` and `C901`, the last two with their design metrics baselined in
`tests/budgets.json`.
Only `FURB` and `TCH` are still off. `[tool.ruff.lint]` in `pyproject.toml` is the
source of truth and documents the rationale, per-rule ignores included.

### Pre-commit Hooks

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.6.0
    hooks:
      - id: ruff
        args: [--fix]
      - id: ruff-format
```

Note: Type checking is handled by Astral's `ty` in CI/CD (see quality-gate.yml).
For local type checking, run: `uv run ty check python/confiture/`

---

## 🐛 Debugging

### pytest Debugging

```bash
# Run test with print statements
uv run pytest tests/unit/test_builder.py::test_find_sql_files -v -s

# Drop into debugger on failure
uv run pytest --pdb

# Run specific test with debugging
uv run pytest tests/unit/test_builder.py::test_find_sql_files --pdb -v
```

### Database Debugging

```bash
# Connect to test database
psql postgresql://localhost/confiture_test

# Check applied migrations
SELECT * FROM tb_confiture ORDER BY applied_at DESC;

# Check schema version
SELECT version FROM tb_confiture ORDER BY applied_at DESC LIMIT 1;
```

---

## 📝 Documentation

### Docstring Format (Google Style)

```python
def build_schema(env: str, output_path: Path | None = None) -> str:
    """Build schema by concatenating DDL files for given environment.

    This function reads all SQL files from db/schema/ directory in
    deterministic order and concatenates them into a single schema file.

    Args:
        env: Environment name (e.g., "local", "production").
        output_path: Optional custom output path. If None, uses
            db/generated/schema_{env}.sql.

    Returns:
        Generated schema content as string.

    Raises:
        FileNotFoundError: If schema directory doesn't exist.
        ConfigurationError: If environment config is invalid.

    Example:
        >>> builder = SchemaBuilder(env="local")
        >>> schema = builder.build_schema("local")
        >>> print(len(schema))
        15234

    Note:
        Files are processed in alphabetical order. Use numbered
        directories (00_common/, 10_tables/) to control order.
    """
    ...
```

### README Updates

When adding features, update README.md:

```markdown
## Features

- ✅ Build from DDL (Medium 1)
- ✅ Incremental migrations (Medium 2)
- ✅ Schema diff detection (NEW!)
- ⏳ Production sync (Medium 3) - Coming soon
- ⏳ Zero-downtime migrations (Medium 4) - Coming soon
```

---

## 🔒 Security

### Sensitive Data

**Never commit**:
- Database credentials (use environment variables)
- `.env` files
- Production data dumps
- API keys

**Always**:
- Use `psycopg3` parameterized queries (SQL injection prevention)
- Validate user input (file paths, environment names)
- Anonymize PII in production sync

```python
# Good: Parameterized query
cursor.execute(
    "SELECT * FROM users WHERE email = %s",
    (user_email,)
)

# Bad: String interpolation (SQL injection risk!)
cursor.execute(f"SELECT * FROM users WHERE email = '{user_email}'")
```

---

## 🤝 Contributing

### Branch Naming

```
feature/schema-diff          # New feature
fix/migration-rollback-bug   # Bug fix
docs/zero-downtime-guide     # Documentation
refactor/builder-cleanup     # Refactoring
test/integration-coverage    # Test improvements
```

### Commit Messages

Follow **Conventional Commits**:

```
feat: add schema diff detection
fix: correct column type mapping in differ
docs: update migration strategies guide
test: add integration tests for schema builder
refactor: simplify file discovery logic
perf: optimize hash computation for large files
```

### Pull Request Template

```markdown
## Description
Brief description of changes

## Type of Change
- [ ] Bug fix
- [x] New feature
- [ ] Breaking change
- [ ] Documentation

## Checklist
- [x] Tests pass (`uv run pytest`)
- [x] Code formatted (`uv run ruff format`)
- [x] Type checking passes (`uv run ty check python/confiture/`)
- [x] Documentation updated

## Testing
Describe testing performed

## Related Issues
Closes #123
```

---

## 🎯 Current Status

Confiture is **production-ready** (in production since March 2026). The four mediums
(build-from-DDL, incremental migrations, production sync, schema-to-schema via FDW), the
5-level prep-seed validation, schema linting, the library API (`Migrator.from_config()` +
`MigratorSession`), and the introspection layer are all implemented.

For the current version, the full shipped-feature list, and live test counts, see
**[CHANGELOG.md](./CHANGELOG.md)** — the single source of truth for release status.

---

## 🚨 Common Pitfalls

### ❌ Don't: Mix business logic with CLI
```python
# Bad: Business logic in CLI
@app.command()
def build(env: str):
    files = sorted(Path("db/schema").rglob("*.sql"))  # Logic in CLI!
    schema = "".join(f.read_text() for f in files)
```

### ✅ Do: Separate concerns
```python
# Good: CLI calls core logic
@app.command()
def build(env: str):
    builder = SchemaBuilder(env=env)  # Core logic
    builder.build()                    # Delegate
```

This is enforced, not advised: `tests/unit/test_cli_has_no_apply_loop.py` fails on a
migration loop under `cli/`, and `tests/budgets.json` caps every function's length
and complexity per file — the numbers only go down (`scripts/budgets.py --check`).

---

### ❌ Don't: Skip type hints
```python
# Bad
def build_schema(env):
    return schema
```

### ✅ Do: Add complete type hints
```python
# Good
def build_schema(env: str) -> str:
    return schema
```

---

### ❌ Don't: Use bare except
```python
# Bad
try:
    conn.execute(sql)
except:  # What error? Why?
    pass
```

### ✅ Do: Catch specific exceptions
```python
# Good
try:
    conn.execute(sql)
except psycopg.OperationalError as e:
    raise MigrationError(f"Database connection failed: {e}") from e
```

---

## 📊 Implementation Capabilities

- ✅ **CLI**: commands across schema, migrate, admin, seed, generate subgroups; other
  distributions add theirs through the `confiture.plugins` entry point (pgGit's `branch`
  and `coordinate`: `plugins/fraiseql-confiture-pggit/`)
- ✅ **Validation System**: 5-level prep-seed orchestrator with full database support
- ✅ **CI/CD**: Multi-platform wheel building, quality gates (ruff + ty + pytest)
- ✅ **Python Support**: 3.14 (the floor; the next CPython is run by hand before it is declared)
- ✅ **Library API**: `Migrator.from_config()` + `MigratorSession` context manager
- ✅ **Introspection layer**: `FunctionIntrospector`, `TypeMapper`, `DependencyGraph`
- ✅ **Structured error hierarchy**: `ConfiturError` + error codes + exit codes
- ✅ **Structured output**: JSON/CSV/YAML for all major commands

For live test counts and per-release detail, see **[CHANGELOG.md](./CHANGELOG.md)**.

---

## 🆘 Getting Help

### Resources

- **Project Docs**: `docs/`
- **API Reference**: `docs/api/`
- **Examples**: `examples/`

### Questions to Ask

When stuck, ask:
1. "What test should I write first?" (RED)
2. "What's the simplest code to make this pass?" (GREEN)
3. "How can I improve this without breaking tests?" (REFACTOR)
4. "Does this meet quality standards?" (QA)

---

## 🎉 Philosophy

> **"Make it work, make it right, make it fast - in that order."**

1. **Make it work**: Write failing test, minimal implementation
2. **Make it right**: Refactor, clean code, documentation
3. **Make it fast**: Optimize with Rust extension when needed

**Always follow TDD cycles. Always.**

---

**Last Updated**: December 6, 2026
**Version**: 1.50.0

---

*Making jam from strawberries, one commit at a time.* 🍓→🍯
