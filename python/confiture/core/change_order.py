"""The order a generated migration applies its changes in: one PostgreSQL accepts.

The differ reports a diff grouped by what it compares — tables, then enum types
and sequences, then the objects compared by definition, each group by name. That
order is stable and readable; applied as written, it creates a table before the
schema it lives in, the extension its default calls, the enum type a column has
and the tables its foreign keys reference, and drops a table before the view that
reads it.

:func:`apply_order` ranks each change by what it needs to exist first — a stable
sort, so changes of one rank keep the differ's order — and orders the tables it
adds by their foreign keys. The down file undoes the up in reverse, so one order
serves both.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from typing import assert_never

from confiture.core.introspection.dependency_graph import DependencyCycleError, dependency_order
from confiture.core.model_facts import resolve
from confiture.core.schema_change import (
    CheckConstraintAdded,
    CheckConstraintDropped,
    ColumnAdded,
    ColumnDefaultChanged,
    ColumnDropped,
    ColumnNotNullValidityChanged,
    ColumnNullabilityChanged,
    ColumnOrderChanged,
    ColumnRenamed,
    ColumnTypeChanged,
    Dependent,
    DependentsDropped,
    DependentsRecreated,
    EnumTypeAdded,
    EnumTypeDropped,
    EnumValuesChanged,
    ExclusionConstraintAdded,
    ExclusionConstraintDropped,
    ForeignKeyAdded,
    ForeignKeyDropped,
    IndexAdded,
    IndexDropped,
    ObjectAdded,
    ObjectDropped,
    ObjectReplaced,
    PrimaryKeyAdded,
    PrimaryKeyDropped,
    RowSecurityChanged,
    SchemaChange,
    SequenceAdded,
    SequenceDropped,
    TableAdded,
    TableDropped,
    TableRenamed,
    UniqueConstraintAdded,
    UniqueConstraintDropped,
)
from confiture.core.schema_model import SchemaModel, Table, ref_for
from confiture.core.view_dependents import DEPENDENT_KINDS, with_what_they_read

#: Where a definition kind is created, by what it needs to exist first: a routine
#: may name a table's row type, a view a routine, a trigger its function. A kind
#: not named here is created last.
_CREATED: dict[str, int] = {
    "schema": 0,
    "extension": 1,
    "domain": 2,
    "type": 2,
    "function": 5,
    "procedure": 5,
    "aggregate": 5,
    "view": 6,
    "matview": 7,
}
_CREATED_LAST = 8

#: Where a definition kind is dropped: what depends on the others goes first, and a
#: schema, which everything lives in, last. A kind not named here is dropped first.
_DROPPED: dict[str, int] = {
    "view": -7,
    "matview": -8,
    "function": -6,
    "procedure": -6,
    "aggregate": -6,
    "domain": -4,
    "type": -4,
    "extension": -3,
    "schema": -2,
}
_DROPPED_FIRST = -9

#: The ranks the tables a migration adds and drops sit at.
_TABLES_DROPPED = -5
_TABLES_ADDED = 3
_ALTERED = 4
#: An index added to a TVIEW runs after the TVIEW is created or replaced: a replace
#: may add the column it names, and pg_tviews refuses a rebuild over an invalid
#: index, so its drop stays at ``_ALTERED``.
_TVIEW_INDEX_ADDED = _CREATED_LAST + 1
#: The views a column change is refused under (#765) are dropped after the views a
#: migration drops for good — one of those may read them — and before the routines
#: they may call; they are created again after the routines and before the views a
#: migration adds, which may read them.
_DEPENDENTS_DROPPED = (_DROPPED["view"] + _DROPPED["function"]) / 2
_DEPENDENTS_RECREATED = (_CREATED["function"] + _CREATED["view"]) / 2
_FIXED_RANK: dict[type[SchemaChange], float] = {
    TableDropped: _TABLES_DROPPED,
    DependentsDropped: _DEPENDENTS_DROPPED,
    DependentsRecreated: _DEPENDENTS_RECREATED,
}


def _rank(change: SchemaChange) -> float:
    """Where *change* runs: drops (negative, dependents first), then creations and edits."""
    match change:
        case ObjectDropped(ref):
            return _DROPPED.get(ref.kind, _DROPPED_FIRST)
        case ObjectAdded(ref) | ObjectReplaced(ref):
            return _CREATED.get(ref.kind, _CREATED_LAST)
        case TableDropped() | DependentsDropped() | DependentsRecreated():
            return _FIXED_RANK[type(change)]
        case EnumTypeDropped() | SequenceDropped():
            return _DROPPED["type"]
        case EnumTypeAdded() | EnumValuesChanged() | SequenceAdded():
            return _CREATED["type"]
        case TableAdded() | TableRenamed():
            return _TABLES_ADDED
        case IndexAdded(relation_kind="tview"):
            return _TVIEW_INDEX_ADDED
        case (
            ColumnAdded()
            | ColumnDropped()
            | ColumnRenamed()
            | ColumnTypeChanged()
            | ColumnNullabilityChanged()
            | ColumnNotNullValidityChanged()
            | ColumnDefaultChanged()
            | ColumnOrderChanged()
            | IndexAdded()
            | IndexDropped()
            | ForeignKeyAdded()
            | ForeignKeyDropped()
            | CheckConstraintAdded()
            | CheckConstraintDropped()
            | UniqueConstraintAdded()
            | PrimaryKeyAdded()
            | UniqueConstraintDropped()
            | PrimaryKeyDropped()
            | ExclusionConstraintAdded()
            | ExclusionConstraintDropped()
            | RowSecurityChanged()
        ):
            return _ALTERED
        case _:
            assert_never(change)


#: What a table's edit does to its indexes and constraints: drops one, or adds one.
#: Every other edit changes its columns.
_DETACHING = (
    IndexDropped,
    ForeignKeyDropped,
    CheckConstraintDropped,
    UniqueConstraintDropped,
    PrimaryKeyDropped,
    ExclusionConstraintDropped,
)
_ATTACHING = (
    IndexAdded,
    ForeignKeyAdded,
    CheckConstraintAdded,
    UniqueConstraintAdded,
    PrimaryKeyAdded,
    ExclusionConstraintAdded,
)


_EDITS = (
    *_DETACHING,
    *_ATTACHING,
    ColumnAdded,
    ColumnDropped,
    ColumnRenamed,
    ColumnTypeChanged,
    ColumnNullabilityChanged,
    ColumnNotNullValidityChanged,
    ColumnDefaultChanged,
    ColumnOrderChanged,
)


def _phase(change: SchemaChange) -> int:
    if isinstance(change, _DETACHING):
        return 0
    return 2 if isinstance(change, _ATTACHING) else 1


def _detached_then_attached(edits: list[SchemaChange]) -> list[SchemaChange]:
    """Each table's *edits* together, in the order the tables first appear: its indexes and
    constraints dropped, then its columns changed, then its indexes and constraints added.

    An index or a constraint names columns. Dropped before they change and added after,
    it is never one PostgreSQL cannot build — and neither is it in the down, which
    undoes the up in reverse: the old index comes back after its columns have.

    The edits come ranked, and a table's are grouped within their rank, so each rank's
    slots are refilled with that rank's edits: an index added to a TVIEW keeps its
    place after the TVIEW is replaced.
    """
    by_table: dict[tuple[float, tuple[str, str]], list[SchemaChange]] = defaultdict(list)
    for change in edits:
        if isinstance(change, _EDITS):
            by_table[(_rank(change), change.table.identity)].append(change)
    return [change for found in by_table.values() for change in sorted(found, key=_phase)]


def _in_foreign_key_order(
    tables: Sequence[Table],
) -> tuple[list[Table], list[ForeignKeyAdded]]:
    """*tables*, each after the tables it references, and the foreign keys held back.

    A cycle has no such order. Each table in it is created without its foreign
    keys to the others, and those are returned to be added once every table
    exists — the builder's two-pass split, on the model.
    """
    by_ref = {ref_for("table", t.schema, t.name): t for t in tables}
    held: list[ForeignKeyAdded] = []
    while True:
        model = SchemaModel(tables=by_ref)
        try:
            order = dependency_order(model)
        except DependencyCycleError as cycle:
            members = set(cycle.tables)
            for ref in cycle.tables:
                table = by_ref[ref]
                closing = [
                    fk
                    for fk in table.constraints_of("foreign_key")
                    if resolve(model.tables, fk.ref_table) in members - {ref}
                ]
                held.extend(ForeignKeyAdded(table.relation, fk) for fk in closing)
                kept = tuple(c for c in table.constraints if c not in closing)
                by_ref[ref] = replace(table, constraints=kept)
            continue
        return [by_ref[ref] for ref in order], held


def _written_by_a_rebuild(changes: Sequence[SchemaChange]) -> list[SchemaChange]:
    """*changes* without what a :class:`DependentsRecreated` writes already (#765).

    A view created again from the new tree is created with its new definition and
    its new indexes, so its redefinition and its index changes are not written
    twice.
    """
    rebuilt = {d.ref for c in changes if isinstance(c, DependentsRecreated) for d in c.dependents}
    if not rebuilt:
        return list(changes)
    return [
        c
        for c in changes
        if not (isinstance(c, ObjectReplaced) and c.ref in rebuilt)
        and not (
            isinstance(c, IndexAdded | IndexDropped)
            and c.relation_kind != "table"
            and c.table.ref(c.relation_kind) in rebuilt
        )
    ]


def _with_the_views_they_read(changes: list[SchemaChange]) -> list[SchemaChange]:
    """*changes*, each added view a recreated one reads moved into the recreate (#787).

    The recreate runs before the views a migration adds, which may read it. One it
    reads itself is created in its place instead, in the new tree's dependency
    order, and the recreate is split around it. Nothing moves when the read graph
    cannot place every recreated view.
    """
    for rebuild in [c for c in changes if isinstance(c, DependentsRecreated)]:
        added = {
            c.ref: c
            for c in changes
            if isinstance(c, ObjectAdded) and c.ref.kind in DEPENDENT_KINDS
        }
        recreated = {d.ref: d for d in rebuild.dependents}
        objects = {ref: [d.obj] for ref, d in recreated.items()}
        objects |= {ref: [c.obj] for ref, c in added.items()}
        sequence = with_what_they_read(objects, recreated, added)
        moved = {ref for ref in sequence if ref in added}
        if not moved or not recreated.keys() <= set(sequence):
            continue
        block: list[SchemaChange] = []
        run: list[Dependent] = []
        for ref in sequence:
            if ref in recreated:
                run.append(recreated[ref])
                continue
            if run:
                block.append(DependentsRecreated(tuple(run)))
                run = []
            block.append(added[ref])
        if run:
            block.append(DependentsRecreated(tuple(run)))
        kept = [c for c in changes if not (isinstance(c, ObjectAdded) and c.ref in moved)]
        at = kept.index(rebuild)
        changes = [*kept[:at], *block, *kept[at + 1 :]]
    return changes


def apply_order(changes: Sequence[SchemaChange]) -> list[SchemaChange]:
    """*changes* in an order PostgreSQL accepts, the differ's wherever it already does.

    What a recreated view writes already is left out (:func:`_written_by_a_rebuild`),
    and a view it reads that the migration adds is created with it
    (:func:`_with_the_views_they_read`).
    """
    ranked = sorted(_written_by_a_rebuild(changes), key=_rank)
    added = [c.table for c in ranked if isinstance(c, TableAdded)]
    dropped = [c.table for c in ranked if isinstance(c, TableDropped)]
    tables, held = _in_foreign_key_order(added)
    # A dropped table goes before the tables it references: the reverse of creation.
    # Its down recreates it whole, so the order is taken, never the split.
    whole = {ref_for("table", t.schema, t.name): t for t in dropped}
    dropping = [
        whole[ref_for("table", t.schema, t.name)] for t in _in_foreign_key_order(dropped)[0]
    ][::-1]
    ordered: list[SchemaChange] = []
    edits = _detached_then_attached([c for c in ranked if isinstance(c, _EDITS)])
    for change in ranked:
        if isinstance(change, _EDITS):
            ordered.append(edits.pop(0))
        elif isinstance(change, TableAdded):
            ordered.append(TableAdded(tables.pop(0)))
            if not tables:
                ordered.extend(held)
        elif isinstance(change, TableDropped):
            ordered.append(TableDropped(dropping.pop(0)))
        else:
            ordered.append(change)
    return _with_the_views_they_read(ordered)
