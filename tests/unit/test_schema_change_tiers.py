"""A schema change's tier is the change set's tier for the SQL confiture writes for it.

A variant declares its tier (``change_set.diff_tiers.tier_of``)
from the one taxonomy the change set uses. This holds the two readings to each
other — the tier a difference declares, and the worst tier ``classify_statements``
(the classifier ``migrate preflight`` runs, and the one that writes each generated
statement's ``-- confiture:tier`` directive) gives the statement the renderer writes
for it — over every kind, and over each kind compared by definition that a
migration is derived for.

Six disagreements are declared — a type change's source, an addition written
``CREATE OR REPLACE``, an addition guarded in a ``DO`` block, a relation
created with its indexes, which are written plain, a view dropped to be created
again by the change after it, and a table's row-level security switched, which the
change set does not classify — and each entry is asserted to **still disagree**: the day the renderer or the classifier closes one, its entry
fails and goes. A change the renderer writes no statement for has nothing to
agree with and is not compared.
"""

from pathlib import Path

import pytest

from confiture.core.change_set import classify_statements
from confiture.core.change_set.diff_tiers import tier_of
from confiture.core.differ import SchemaDiffer
from confiture.core.differ_sql import DERIVED_KINDS, DifferSQLGenerator
from confiture.core.migration_analyzer import runs_in_one_transaction
from confiture.core.risk_tier import RiskTier, worst_tier
from confiture.core.schema_change import (
    ObjectAdded,
    ObjectDropped,
    ObjectReplaced,
    SchemaChange,
    TableAdded,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "every_change"

#: Where the difference knows what the statement cannot say, and why.
DISAGREEMENTS: dict[str, str] = {
    "ColumnTypeChanged": (
        "a statement states the target type and never the source, so the change set "
        "leaves it untiered without a live database (#199); the diff holds both types"
    ),
    "ObjectAdded[view]": (
        "an added view is written CREATE OR REPLACE so the migration re-applies; the "
        "statement reads as a replacement, the change is an addition"
    ),
    "ObjectAdded[function]": "as a view: CREATE OR REPLACE, and an addition",
    "ObjectAdded[procedure]": "as a view: CREATE OR REPLACE, and an addition",
    "ObjectAdded[domain]": (
        "PostgreSQL has no IF NOT EXISTS for a domain, so the CREATE is guarded in a DO "
        "block on duplicate_object (#335), and the change set does not read a DO body"
    ),
    "ObjectAdded[type]": "as a domain: a composite or range type's CREATE is guarded in DO",
    "ObjectAdded[policy]": "as a domain: a policy's CREATE is guarded in DO",
    "ObjectAdded[tview, indexed]": (
        "written pg_tviews_create_or_replace(), which may replace a TVIEW that exists, so "
        "the TVIEW is not proven new and its plain CREATE INDEX reads lock_risky"
    ),
    "DependentsDropped": (
        "its drops are classified alone here; a migration writes DependentsRecreated after "
        "them, and the change set reads each drop the file creates again as the "
        "replacement the pair is (change_set.rebuilt, #765)"
    ),
    "RowSecurityChanged": (
        "the change set classifies no `ALTER TABLE … ROW LEVEL SECURITY` subcommand; the "
        "difference knows it switches a table's policies on or off, and back"
    ),
    "ObjectAdded[tview]": (
        "a pg_tviews TVIEW is written tviews.pg_tviews_create_or_replace() so the "
        "migration re-applies; the call reads as a replacement, the change is an addition"
    ),
}

_TABLE = "CREATE TABLE t (a int);"
#: One definition per kind a migration is derived for, and a second to replace it with.
_DEFINITIONS: dict[str, tuple[str, str]] = {
    "view": ("CREATE VIEW v AS SELECT 1 AS one;", "CREATE VIEW v AS SELECT 2 AS one;"),
    "matview": (
        "CREATE MATERIALIZED VIEW m AS SELECT 1 AS one;",
        "CREATE MATERIALIZED VIEW m AS SELECT 2 AS one;",
    ),
    "function": (
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'select 1';",
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'select 2';",
    ),
    "procedure": (
        "CREATE PROCEDURE p() LANGUAGE sql AS 'select 1';",
        "CREATE PROCEDURE p() LANGUAGE sql AS 'select 2';",
    ),
    "aggregate": (
        "CREATE AGGREGATE ag(int) (SFUNC = int4pl, STYPE = int);",
        "CREATE AGGREGATE ag(int) (SFUNC = int4pl, STYPE = int, INITCOND = '0');",
    ),
    "domain": ("CREATE DOMAIN d AS int;", "CREATE DOMAIN d AS int CHECK (VALUE > 0);"),
    "type": ("CREATE TYPE ct AS (a int);", "CREATE TYPE ct AS (a int, b int);"),
    "trigger": (
        "CREATE TRIGGER tr AFTER INSERT ON t FOR EACH ROW EXECUTE FUNCTION f();",
        "CREATE TRIGGER tr AFTER UPDATE ON t FOR EACH ROW EXECUTE FUNCTION f();",
    ),
    "extension": ("CREATE EXTENSION pgcrypto;", "CREATE EXTENSION pgcrypto SCHEMA app;"),
    "schema": ("CREATE SCHEMA app;", "CREATE SCHEMA app AUTHORIZATION someone;"),
    "policy": (
        "CREATE POLICY p ON t USING (true);",
        "CREATE POLICY p ON t USING (a > 0);",
    ),
    "tview": (
        "CREATE TABLE tv_t AS SELECT a FROM t;",
        "CREATE TABLE tv_t AS SELECT a, a + 1 AS b FROM t;",
    ),
    "table_indexed": (
        "CREATE TABLE ti (a int); CREATE INDEX ix_ti ON ti (a);",
        "CREATE TABLE ti (a int); CREATE INDEX ix_ti ON ti (a DESC);",
    ),
    "tview_indexed": (
        "CREATE TABLE tv_i AS SELECT a FROM t; CREATE INDEX ix_tv_i ON tv_i (a);",
        "CREATE TABLE tv_i AS SELECT a, a + 1 AS b FROM t; CREATE INDEX ix_tv_i ON tv_i (b);",
    ),
    "matview_indexed": (
        "CREATE MATERIALIZED VIEW mi AS SELECT 1 AS one; CREATE INDEX ix_mi ON mi (one);",
        "CREATE MATERIALIZED VIEW mi AS SELECT 2 AS one; CREATE INDEX ix_mi ON mi (one);",
    ),
}


def _label(change: SchemaChange) -> str:
    """The variant, its kind, and ``indexed`` for a relation added with its indexes."""
    indexed = isinstance(change, TableAdded | ObjectAdded) and bool(
        change.table.indexes if isinstance(change, TableAdded) else change.indexes
    )
    kind = (
        [change.ref.kind]
        if isinstance(change, ObjectAdded | ObjectDropped | ObjectReplaced)
        else []
    )
    tags = [*kind, *(["indexed"] if indexed else [])]
    return f"{type(change).__name__}[{', '.join(tags)}]" if tags else type(change).__name__


def _changes() -> list[SchemaChange]:
    old = (FIXTURES / "old.sql").read_text()
    new = (FIXTURES / "new.sql").read_text()
    found = list(SchemaDiffer().compare(old, new).changes)
    for first, second in _DEFINITIONS.values():
        before, after = _TABLE + first, _TABLE + second
        for old_sql, new_sql in (("", before), (before, ""), (before, after)):
            found.extend(
                change
                for change in SchemaDiffer().compare(old_sql, new_sql).changes
                if getattr(change, "ref", None) is not None
            )
    return found


CHANGES = _changes()


def _written(change: SchemaChange) -> str | None:
    """The up the generator writes for *change* alone: plain where it runs in one transaction."""
    sql = DifferSQLGenerator().generate_up(change)
    if sql is None or not runs_in_one_transaction(sql):
        return sql
    return DifferSQLGenerator().generate_up(change, plain_creates=True)


def _statement_tier(change: SchemaChange) -> tuple[bool, RiskTier | None]:
    """Whether the renderer writes a statement for *change*, and the change set's tier for it."""
    sql = _written(change)
    entries = classify_statements(sql) if sql else []
    return bool(entries), worst_tier(entry.tier for entry in entries)


def test_every_derived_kind_is_measured() -> None:
    measured = {change.ref.kind for change in CHANGES if getattr(change, "ref", None)}
    assert measured >= DERIVED_KINDS


@pytest.mark.parametrize("change", CHANGES, ids=_label)
def test_a_change_declares_the_tier_of_what_confiture_writes_for_it(
    change: SchemaChange,
) -> None:
    written, statement_tier = _statement_tier(change)
    if not written:
        pytest.skip("the renderer writes no statement for this change")
    declared = tier_of(change)
    if _label(change) in DISAGREEMENTS:
        assert declared != statement_tier, (
            f"{_label(change)} now agrees with the change set: delete its DISAGREEMENTS entry"
        )
    else:
        assert declared == statement_tier


def test_every_declared_disagreement_is_seen() -> None:
    assert set(DISAGREEMENTS) <= {_label(change) for change in CHANGES}


@pytest.mark.parametrize(
    ("old", "new", "tier"),
    [
        ("", _DEFINITIONS["tview"][0], RiskTier.ADDITIVE),
        (_DEFINITIONS["tview"][0], "", RiskTier.DESTRUCTIVE),
        (*_DEFINITIONS["tview"], RiskTier.LOCK_RISKY),
    ],
    ids=["add", "drop", "replace"],
)
def test_a_tview_is_tiered_as_a_materialized_view(old: str, new: str, tier: RiskTier) -> None:
    """Its rows are derived from its base tables, as a matview's are (#504).

    A replacement is ``pg_tviews_create_or_replace()``: nothing is dropped, and the
    base tables' writers wait while the rows are reconciled or recomputed.
    """
    (change,) = SchemaDiffer().compare(_TABLE + old, _TABLE + new).changes
    assert tier_of(change) == tier


def test_a_matview_index_is_tiered_as_a_concurrent_create_index() -> None:
    mv = "CREATE TABLE t (a int);\nCREATE MATERIALIZED VIEW mv AS SELECT a FROM t;\n"
    (change,) = SchemaDiffer().compare(mv, mv + "CREATE INDEX ix_mv ON mv (a);\n").changes
    assert tier_of(change) == RiskTier.ADDITIVE
    assert _statement_tier(change) == (True, RiskTier.ADDITIVE)
