"""What changed between two schema trees: one variant per kind, closed, and their wire form.

``SchemaDiffer.compare`` returns a :class:`SchemaDiff` whose changes are these
variants and nothing else. A variant carries the model objects themselves
(``core/schema_model.py``): an added column *is* a
:class:`~confiture.core.schema_model.Column`. A change spelled as a string and a
dict — ``type="ADD_COLUMN", details={...}`` — would make every reader dispatch on
a string it has to spell correctly and read keys the differ may never have
written: a column's type read from a key nobody set comes back as ``text``.

The names are past participles on purpose. ``core/replica/classifier.py`` names the
*operations read from a migration file* in the imperative — ``CreateTable``,
``AddColumn``, ``DropColumn`` — and these are *differences between two trees*. Eight
shared names in one package would be two taxonomies spelled alike.

The wire is :meth:`to_wire`. Every payload that carries a change — ``confiture diff
--format json``, ``migrate diff``, the accompaniment report, ``migrate validate
--check-git`` — reads the :class:`~confiture.models.schema.WireChange` it returns,
whose six fields and one line are pinned byte for byte by
``tests/integration/test_diff_goldens.py`` and ``test_wire_goldens.py``. The wire's
``type`` strings live in this module and in no other.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, get_args

from confiture.core.ddl_clauses import column_body, column_type
from confiture.core.ddl_objects import OBJECT_KEYWORD, DDLObject
from confiture.core.schema_model import (
    Column,
    Constraint,
    EnumType,
    Index,
    ObjectRef,
    RelationKind,
    RelationName,
    Sequence,
    Table,
    ref_for,
)
from confiture.models.schema import WireChange
from confiture.models.warnings import BuildWarning

__all__ = [
    "KINDS",
    "OBSERVATIONS",
    "CheckConstraintAdded",
    "CheckConstraintDropped",
    "ColumnAdded",
    "ColumnChange",
    "ColumnDefaultChanged",
    "ColumnDropped",
    "ColumnNotNullValidityChanged",
    "ColumnNullabilityChanged",
    "ColumnOrderChanged",
    "ColumnRenamed",
    "ColumnTypeChanged",
    "DefinitionChange",
    "Dependent",
    "DependentsDropped",
    "DependentsRecreated",
    "EnumOrSequenceChange",
    "EnumTypeAdded",
    "EnumTypeDropped",
    "EnumValuesChanged",
    "ExclusionConstraintAdded",
    "ExclusionConstraintDropped",
    "ForeignKeyAdded",
    "ForeignKeyDropped",
    "IndexAdded",
    "IndexDropped",
    "ObjectAdded",
    "ObjectDropped",
    "ObjectReplaced",
    "RebuildChange",
    "RowSecurityChanged",
    "SchemaChange",
    "SchemaDiff",
    "SequenceAdded",
    "SequenceDropped",
    "TableAdded",
    "TableChange",
    "TableDropped",
    "TableObjectChange",
    "TableRenamed",
    "UniqueConstraintAdded",
    "UniqueConstraintDropped",
    "column_definition",
]


# ---------------------------------------------------------------------------
# The serialisation of a model object, as the wire has always carried it
# ---------------------------------------------------------------------------


def _column_detail(column: Column) -> dict[str, Any]:
    """One column in the shape ``DifferSQLGenerator`` renders it from.

    Identity and generation are present only on a column that has them, so an
    ordinary column's details read exactly as they always have.
    """
    detail: dict[str, Any] = {
        "name": column.folded,
        "type": column_type(column),
        "nullable": not column.not_null,
        "default": column.default,
    }
    if column.identity is not None:
        detail["identity"] = column.identity
    if column.generated is not None:
        detail["generated"] = column.generated
        detail["generated_kind"] = column.generated_kind
    return detail


def column_definition(column: Column) -> str:
    """The column's definition without its name — what ``ADD COLUMN`` takes after the name."""
    return column_body(column)


def _temporal(constraint: Constraint) -> dict[str, Any]:
    """``{"temporal": true}`` on a temporal key (#604), nothing on a plain one.

    Said only where it holds, so a plain key's wire is what it was before
    temporal keys were modelled.
    """
    return {"temporal": True} if constraint.temporal else {}


def _foreign_key_detail(fk: Constraint) -> dict[str, Any]:
    return {
        "kind": "FOREIGN KEY",
        "name": fk.name,
        "columns": list(fk.columns),
        "ref_table": (
            None
            if fk.ref_table is None
            else {"schema": fk.ref_table.schema, "name": fk.ref_table.name}
        ),
        "ref_columns": list(fk.ref_columns),
        "on_delete": fk.on_delete,
        "on_update": fk.on_update,
        **_temporal(fk),
    }


def _unique_detail(uc: Constraint) -> dict[str, Any]:
    return {"kind": "UNIQUE", "name": uc.name, "columns": list(uc.columns), **_temporal(uc)}


def _check_detail(cc: Constraint) -> dict[str, Any]:
    return {"kind": "CHECK", "name": cc.name, "expression": cc.expression}


def _table_details(table: Table) -> dict[str, Any]:
    """A table's columns and constraints, in the shape a ``CREATE TABLE`` is rendered from.

    The constraints travel with the columns: a ``DROP_TABLE`` down recreates the
    table from exactly these, and a table that comes back without its foreign keys
    comes back wrong. The primary key is emitted at table level rather than on
    the column so that a composite one has somewhere to go.
    """
    constraints: list[dict[str, Any]] = [
        {"kind": "PRIMARY KEY", "name": pk.name, "columns": list(pk.columns), **_temporal(pk)}
        for pk in primary_keys(table)
    ]
    constraints.extend(_foreign_key_detail(fk) for fk in table.constraints_of("foreign_key"))
    constraints.extend(_unique_detail(uc) for uc in table.constraints_of("unique"))
    constraints.extend(_check_detail(cc) for cc in table.constraints_of("check"))
    return {
        "columns": [_column_detail(column) for column in table.columns],
        "constraints": [c for c in constraints if c.get("columns") or c.get("expression")],
    }


def primary_keys(table: Table) -> list[Constraint]:
    """*table*'s primary key as its constraint, or as its columns say when it holds none."""
    declared = table.constraints_of("primary_key")
    if declared:
        return list(declared)
    columns = tuple(column.folded for column in table.columns if column.primary_key)
    return [Constraint(kind="primary_key", columns=columns)]


def _nullable(value: bool) -> str:
    return "true" if value else "false"


def _validity(validated: bool) -> str:
    return "VALID" if validated else "NOT VALID"


# ---------------------------------------------------------------------------
# The variants
# ---------------------------------------------------------------------------


class _Change(ABC):
    """What every variant answers the same way: its wire form and its one line.

    ``WIRE`` is the kind as the wire spells it and ``TEMPLATE`` the line
    ``str(change)`` prints; :meth:`_wire_fields` is the rest of the wire, which is
    the one thing each variant has to say about itself.
    """

    __slots__ = ()

    WIRE: ClassVar[str]
    TEMPLATE: ClassVar[str]

    @abstractmethod
    def _wire_fields(self) -> dict[str, Any]:
        """``table``, ``column``, ``old_value``, ``new_value`` and ``details``, where set."""

    def _wire_type(self) -> str:
        return self.WIRE

    def _text(self, wire: WireChange) -> str:
        details = wire.details or {}
        return self.TEMPLATE.format(
            table=wire.table,
            column=wire.column,
            old=wire.old_value,
            new=wire.new_value,
            name=details.get("name", ""),
        )

    def to_wire(self) -> WireChange:
        """The change as every JSON payload carries it."""
        wire = WireChange(type=self._wire_type(), **self._wire_fields())
        return replace(wire, text=self._text(wire))

    def __str__(self) -> str:
        return str(self.to_wire())


def _written_ref(kind: str, written: str) -> ObjectRef:
    """The reference of a type a change spells ``schema.name`` or ``name``."""
    schema, _, name = written.rpartition(".")
    return ref_for(kind, schema or None, name)


class _OfTable(_Change):
    """A table added or dropped whole."""

    __slots__ = ()

    table: Table

    @property
    def ref(self) -> ObjectRef:
        """The table's key in the model."""
        return ref_for("table", self.table.schema, self.table.name)


class _OnTable(_Change):
    """A change to what a table holds: a column, an index or a constraint.

    ``table`` is the relation, schema and name apart; :attr:`ref` is the key the
    model holds it under, since a column, an index and a constraint are keyed by
    nothing of their own. An index may be on a materialized view or a TVIEW
    instead, which its change says (``relation_kind``).
    """

    __slots__ = ()

    table: RelationName

    @property
    def ref(self) -> ObjectRef:
        """The key of the table the change is on: a column and a constraint are a table's."""
        return self.table.ref()


class _OfEnum(_Change):
    """An enum type added or dropped whole."""

    __slots__ = ()

    enum: EnumType

    @property
    def ref(self) -> ObjectRef:
        """The type's key in the model."""
        return ref_for("type", self.enum.schema, self.enum.name)


class _OfSequence(_Change):
    """A sequence added or dropped whole."""

    __slots__ = ()

    sequence: Sequence

    @property
    def ref(self) -> ObjectRef:
        """The sequence's key in the model."""
        return ref_for("sequence", self.sequence.schema, self.sequence.name)


@dataclass(frozen=True)
class TableAdded(_OfTable):
    """A table only the new tree declares."""

    WIRE: ClassVar[str] = "ADD_TABLE"
    TEMPLATE: ClassVar[str] = "ADD TABLE {table}"

    table: Table

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _table_details(self.table)}


@dataclass(frozen=True)
class TableDropped(_OfTable):
    """A table only the old tree declares — carried whole, so a down can recreate it."""

    WIRE: ClassVar[str] = "DROP_TABLE"
    TEMPLATE: ClassVar[str] = "DROP TABLE {table}"

    table: Table

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _table_details(self.table)}


@dataclass(frozen=True)
class TableRenamed(_Change):
    """One table under two names, in one schema.

    Both tables travel so the up and the down each have the spelling and the bare
    name they need: ``ALTER TABLE a.t RENAME TO a.t2`` is a syntax error, since
    the target of a ``RENAME`` is a bare name.
    """

    WIRE: ClassVar[str] = "RENAME_TABLE"
    TEMPLATE: ClassVar[str] = "RENAME TABLE {old} TO {new}"

    old: Table
    new: Table

    @property
    def ref(self) -> ObjectRef:
        """The old table's key: the name the wire's ``table`` carries."""
        return ref_for("table", self.old.schema, self.old.name)

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.old.qualified,
            "old_value": self.old.qualified,
            "new_value": self.new.qualified,
            "details": {"old_name": self.old.name, "new_name": self.new.name},
        }


@dataclass(frozen=True)
class ColumnAdded(_OnTable):
    """A column only the new tree declares, on a table both hold.

    ``table`` is the table's **spelling** — what a finding prints and what
    generated DDL alters — never an identity.
    """

    WIRE: ClassVar[str] = "ADD_COLUMN"
    TEMPLATE: ClassVar[str] = "ADD COLUMN {table}.{column}"

    table: RelationName
    column: Column

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "column": self.column.folded,
            "new_value": column_definition(self.column),
        }


@dataclass(frozen=True)
class ColumnDropped(_OnTable):
    """A column only the old tree declares — carried whole, so a down can restore it."""

    WIRE: ClassVar[str] = "DROP_COLUMN"
    TEMPLATE: ClassVar[str] = "DROP COLUMN {table}.{column}"

    table: RelationName
    column: Column

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "column": self.column.folded,
            "old_value": column_definition(self.column),
        }


@dataclass(frozen=True)
class ColumnRenamed(_OnTable):
    """One column under two names, on one table."""

    WIRE: ClassVar[str] = "RENAME_COLUMN"
    TEMPLATE: ClassVar[str] = "RENAME COLUMN {table}.{old} TO {new}"

    table: RelationName
    old: str
    new: str

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "old_value": self.old, "new_value": self.new}


@dataclass(frozen=True)
class ColumnTypeChanged(_OnTable):
    """A column whose type differs, typmod included — both declarations travel."""

    WIRE: ClassVar[str] = "CHANGE_COLUMN_TYPE"
    TEMPLATE: ClassVar[str] = "CHANGE COLUMN TYPE {table}.{column} FROM {old} TO {new}"

    table: RelationName
    old: Column
    new: Column

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "column": self.old.folded,
            "old_value": column_type(self.old),
            "new_value": column_type(self.new),
        }


@dataclass(frozen=True)
class ColumnNullabilityChanged(_OnTable):
    """A column that became nullable, or stopped being; ``nullable`` is the new tree's."""

    WIRE: ClassVar[str] = "CHANGE_COLUMN_NULLABLE"
    TEMPLATE: ClassVar[str] = "CHANGE COLUMN NULLABLE {table}.{column} FROM {old} TO {new}"

    table: RelationName
    column: str
    nullable: bool

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "column": self.column,
            "old_value": _nullable(not self.nullable),
            "new_value": _nullable(self.nullable),
        }


@dataclass(frozen=True)
class ColumnNotNullValidityChanged(_OnTable):
    """A ``NOT NULL`` column whose constraint is validated on one side and not the other.

    PostgreSQL 18 can hold a NOT NULL ``NOT VALID``: rows from before it may still
    be NULL. ``validated`` is the new tree's. A column whose nullability changes
    too is a :class:`ColumnNullabilityChanged` instead.
    """

    WIRE: ClassVar[str] = "CHANGE_COLUMN_NOT_NULL_VALIDITY"
    TEMPLATE: ClassVar[str] = "CHANGE COLUMN NOT NULL VALIDITY {table}.{column} FROM {old} TO {new}"

    table: RelationName
    column: str
    validated: bool

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "column": self.column,
            "old_value": _validity(not self.validated),
            "new_value": _validity(self.validated),
        }


@dataclass(frozen=True)
class ColumnDefaultChanged(_OnTable):
    """A column whose default differs; ``None`` is no default."""

    WIRE: ClassVar[str] = "CHANGE_COLUMN_DEFAULT"
    TEMPLATE: ClassVar[str] = "CHANGE COLUMN DEFAULT {table}.{column}"

    table: RelationName
    column: str
    old: str | None
    new: str | None

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "column": self.column,
            "old_value": self.old or None,
            "new_value": self.new or None,
        }


@dataclass(frozen=True)
class ColumnOrderChanged(_OnTable):
    """A table whose columns are one set in another order: an observation, not DDL.

    PostgreSQL cannot reorder a table's columns, so no statement carries this:
    it is reported where a database is a side of the comparison, and a
    migration writes nothing for it. ``old`` and ``new`` are each side's order.
    """

    WIRE: ClassVar[str] = "CHANGE_COLUMN_ORDER"
    TEMPLATE: ClassVar[str] = "CHANGE COLUMN ORDER {table}"

    table: RelationName
    old: tuple[str, ...]
    new: tuple[str, ...]

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "old_value": ", ".join(self.old),
            "new_value": ", ".join(self.new),
        }


def _index_detail(index: Index) -> dict[str, Any]:
    return {"name": index.name, "columns": list(index.columns), "unique": index.unique}


class _OnIndexed(_OnTable):
    """A change to one index, on a table, a materialized view or a pg_tviews TVIEW.

    ``relation_kind`` says which the relation is, so :attr:`ref` is the key the
    model holds it under. An index on a relation neither tree declares (#679)
    keeps ``"table"``: nothing says what that relation is.
    """

    __slots__ = ()

    index: Index
    relation_kind: RelationKind

    @property
    def ref(self) -> ObjectRef:
        """The key of the table, materialized view or TVIEW the index is on."""
        return self.table.ref(self.relation_kind)

    def _wire_fields(self) -> dict[str, Any]:
        details = _index_detail(self.index)
        if self.relation_kind != "table":
            details["relation_kind"] = self.relation_kind
        return {"table": self.table.qualified, "details": details}


@dataclass(frozen=True)
class IndexAdded(_OnIndexed):
    """An index only the new side holds on a relation both hold, or on one neither declares.

    ``relation_kind`` is ``"matview"`` for an index on a materialized view both
    sides hold, ``"tview"`` for one on a TVIEW both hold. ``table_declared`` is false for an index on a table neither tree
    declares (#679): someone else's table, which the migration assumes exists.
    """

    WIRE: ClassVar[str] = "ADD_INDEX"
    TEMPLATE: ClassVar[str] = "ADD INDEX {name} ON {table}"

    table: RelationName
    index: Index
    table_declared: bool = True
    relation_kind: RelationKind = "table"


@dataclass(frozen=True)
class IndexDropped(_OnIndexed):
    """An index only the old side holds on a relation both hold, or on one neither declares.

    ``relation_kind`` is ``"matview"`` for an index on a materialized view both
    sides hold, ``"tview"`` for one on a TVIEW both hold. ``table_declared`` is false for an index on a table neither tree
    declares (#679): someone else's table, which the migration assumes exists.
    """

    WIRE: ClassVar[str] = "DROP_INDEX"
    TEMPLATE: ClassVar[str] = "DROP INDEX {name}"

    table: RelationName
    index: Index
    table_declared: bool = True
    relation_kind: RelationKind = "table"


def _fk_wire(fk: Constraint) -> dict[str, Any]:
    return {key: value for key, value in _foreign_key_detail(fk).items() if key != "kind"}


@dataclass(frozen=True)
class ForeignKeyAdded(_OnTable):
    """A foreign key only the new tree declares."""

    WIRE: ClassVar[str] = "ADD_FOREIGN_KEY"
    TEMPLATE: ClassVar[str] = "ADD FOREIGN KEY {name} ON {table}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _fk_wire(self.constraint)}


@dataclass(frozen=True)
class ForeignKeyDropped(_OnTable):
    """A foreign key only the old tree declares."""

    WIRE: ClassVar[str] = "DROP_FOREIGN_KEY"
    TEMPLATE: ClassVar[str] = "DROP FOREIGN KEY {name}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _fk_wire(self.constraint)}


def _check_wire(cc: Constraint) -> dict[str, Any]:
    return {"name": cc.name, "expression": cc.expression}


@dataclass(frozen=True)
class CheckConstraintAdded(_OnTable):
    """A CHECK only the new tree declares, or one whose predicate changed (after a drop)."""

    WIRE: ClassVar[str] = "ADD_CHECK_CONSTRAINT"
    TEMPLATE: ClassVar[str] = "ADD CHECK CONSTRAINT {name} ON {table}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _check_wire(self.constraint)}


@dataclass(frozen=True)
class CheckConstraintDropped(_OnTable):
    """A CHECK only the old tree declares, or one whose predicate changed (before an add)."""

    WIRE: ClassVar[str] = "DROP_CHECK_CONSTRAINT"
    TEMPLATE: ClassVar[str] = "DROP CHECK CONSTRAINT {name}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _check_wire(self.constraint)}


def _unique_wire(uc: Constraint) -> dict[str, Any]:
    return {"name": uc.name, "columns": list(uc.columns), **_temporal(uc)}


@dataclass(frozen=True)
class UniqueConstraintAdded(_OnTable):
    """A UNIQUE constraint only the new tree declares."""

    WIRE: ClassVar[str] = "ADD_UNIQUE_CONSTRAINT"
    TEMPLATE: ClassVar[str] = "ADD UNIQUE CONSTRAINT {name} ON {table}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _unique_wire(self.constraint)}


@dataclass(frozen=True)
class UniqueConstraintDropped(_OnTable):
    """A UNIQUE constraint only the old tree declares."""

    WIRE: ClassVar[str] = "DROP_UNIQUE_CONSTRAINT"
    TEMPLATE: ClassVar[str] = "DROP UNIQUE CONSTRAINT {name}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _unique_wire(self.constraint)}


@dataclass(frozen=True)
class PrimaryKeyAdded(_OnTable):
    """A primary key only the new tree declares on a table both hold."""

    WIRE: ClassVar[str] = "ADD_PRIMARY_KEY"
    TEMPLATE: ClassVar[str] = "ADD PRIMARY KEY {name} ON {table}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _unique_wire(self.constraint)}


@dataclass(frozen=True)
class PrimaryKeyDropped(_OnTable):
    """A primary key only the old tree declares on a table both hold."""

    WIRE: ClassVar[str] = "DROP_PRIMARY_KEY"
    TEMPLATE: ClassVar[str] = "DROP PRIMARY KEY {name}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _unique_wire(self.constraint)}


def _exclusion_wire(ec: Constraint) -> dict[str, Any]:
    options = ec.key_options or ("",) * len(ec.columns)
    return {
        "name": ec.name,
        "method": ec.method,
        "elements": [
            {"element": f"{element} {option}".rstrip(), "operator": operator}
            for element, option, operator in zip(ec.columns, options, ec.operators, strict=True)
        ],
        "where": ec.where,
    }


@dataclass(frozen=True)
class ExclusionConstraintAdded(_OnTable):
    """An EXCLUDE constraint only the new tree declares, or one that changed (after a drop)."""

    WIRE: ClassVar[str] = "ADD_EXCLUSION_CONSTRAINT"
    TEMPLATE: ClassVar[str] = "ADD EXCLUSION CONSTRAINT {name} ON {table}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _exclusion_wire(self.constraint)}


@dataclass(frozen=True)
class ExclusionConstraintDropped(_OnTable):
    """An EXCLUDE constraint only the old tree declares, or one that changed (before an add)."""

    WIRE: ClassVar[str] = "DROP_EXCLUSION_CONSTRAINT"
    TEMPLATE: ClassVar[str] = "DROP EXCLUSION CONSTRAINT {name}"

    table: RelationName
    constraint: Constraint

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.table.qualified, "details": _exclusion_wire(self.constraint)}


def row_security_spelled(enabled: bool, forced: bool) -> str:
    """A table's row-level security as ``ALTER TABLE`` spells its two switches."""
    return f"{'ENABLE' if enabled else 'DISABLE'}, {'FORCE' if forced else 'NO FORCE'}"


@dataclass(frozen=True)
class RowSecurityChanged(_OnTable):
    """A table whose ``ENABLE`` or ``FORCE ROW LEVEL SECURITY`` differs.

    ``enabled`` and ``forced`` are the new tree's, ``was_enabled`` and
    ``was_forced`` the old one's. A table's policies are inert while row-level
    security is off, so one switched off is open to every role its grants admit.
    """

    WIRE: ClassVar[str] = "CHANGE_ROW_SECURITY"
    TEMPLATE: ClassVar[str] = "CHANGE ROW LEVEL SECURITY {table} FROM {old} TO {new}"

    table: RelationName
    enabled: bool
    forced: bool
    was_enabled: bool
    was_forced: bool

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.table.qualified,
            "old_value": row_security_spelled(self.was_enabled, self.was_forced),
            "new_value": row_security_spelled(self.enabled, self.forced),
        }


@dataclass(frozen=True)
class EnumTypeAdded(_OfEnum):
    """An enum type only the new tree declares."""

    WIRE: ClassVar[str] = "ADD_ENUM_TYPE"
    TEMPLATE: ClassVar[str] = "ADD ENUM TYPE {table}"

    enum: EnumType

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.enum.qualified}


@dataclass(frozen=True)
class EnumTypeDropped(_OfEnum):
    """An enum type only the old tree declares."""

    WIRE: ClassVar[str] = "DROP_ENUM_TYPE"
    TEMPLATE: ClassVar[str] = "DROP ENUM TYPE {table}"

    enum: EnumType

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.enum.qualified}


@dataclass(frozen=True)
class EnumValuesChanged(_Change):
    """An enum both trees declare with different labels; each list is sorted."""

    WIRE: ClassVar[str] = "CHANGE_ENUM_VALUES"
    TEMPLATE: ClassVar[str] = "CHANGE ENUM VALUES {table}"

    enum: str
    added: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def ref(self) -> ObjectRef:
        """The type's key in the model; ``enum`` is its spelling."""
        return _written_ref("type", self.enum)

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.enum,
            "details": {"added_values": list(self.added), "removed_values": list(self.removed)},
        }


@dataclass(frozen=True)
class SequenceAdded(_OfSequence):
    """A sequence only the new tree declares."""

    WIRE: ClassVar[str] = "ADD_SEQUENCE"
    TEMPLATE: ClassVar[str] = "ADD SEQUENCE {table}"

    sequence: Sequence

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.sequence.qualified}


@dataclass(frozen=True)
class SequenceDropped(_OfSequence):
    """A sequence only the old tree declares."""

    WIRE: ClassVar[str] = "DROP_SEQUENCE"
    TEMPLATE: ClassVar[str] = "DROP SEQUENCE {table}"

    sequence: Sequence

    def _wire_fields(self) -> dict[str, Any]:
        return {"table": self.sequence.qualified}


class _ObjectChange(_Change):
    """The kinds compared by definition (#288): nineteen of them, three verbs.

    A view, a routine, a trigger and the rest are carried as the whole statement
    that creates them (``DDLObject``), keyed by ``ObjectRef``, so one variant per
    verb covers every kind ``ddl_objects.OBJECT_KEYWORD`` names — which is what
    makes this union finite. The wire spells the kind into the type
    (``ADD_VIEW``, ``REPLACE_FUNCTION``).
    """

    __slots__ = ()

    VERB: ClassVar[str]
    TEMPLATE: ClassVar[str] = "{verb} {keyword} {name}"

    ref: ObjectRef

    def _wire_type(self) -> str:
        return f"{self.VERB}_{self.ref.kind.upper()}"

    def _details(self) -> dict[str, Any]:
        return {
            "kind": self.ref.kind,
            "name": self.ref.qualified,
            "keyword": self._keyword(),
        }

    def _keyword(self) -> str:
        return OBJECT_KEYWORD.get(self.ref.kind, self.ref.kind.replace("_", " ").upper())

    def _text(self, wire: WireChange) -> str:
        name = (wire.details or {}).get("name", wire.table)
        return self.TEMPLATE.format(verb=self.VERB, keyword=self._keyword(), name=name)


@dataclass(frozen=True)
class ObjectAdded(_ObjectChange):
    """An object only the new tree defines.

    ``indexes`` are the ones a materialized view or a TVIEW is created with, as a
    table's travel on ``TableAdded``; ``()`` for every other kind.
    """

    VERB: ClassVar[str] = "ADD"

    ref: ObjectRef
    obj: DDLObject
    indexes: tuple[Index, ...] = ()

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.ref.qualified,
            "new_value": self.obj.create_sql,
            "details": self._details(),
        }


@dataclass(frozen=True)
class ObjectDropped(_ObjectChange):
    """An object only the old tree defines.

    ``indexes`` are the ones a materialized view or a TVIEW held, which its down
    creates again with it; ``()`` for every other kind.
    """

    VERB: ClassVar[str] = "DROP"

    ref: ObjectRef
    obj: DDLObject
    indexes: tuple[Index, ...] = ()

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.ref.qualified,
            "old_value": self.obj.create_sql,
            "details": self._details(),
        }


@dataclass(frozen=True)
class ObjectReplaced(_ObjectChange):
    """An object both trees define, whose canonical definition differs.

    For a view or a routine that is the entire change a migration has to carry,
    and it is invisible to a structural comparison because nothing about the
    object's shape moved. A materialized view is dropped and created again, so
    it carries its indexes: ``new_indexes`` are created after it, and its down
    creates the old one with ``old_indexes``; both ``()`` for every other kind.

    ``index_changes`` is how the recreated matview's indexes differ from the
    dropped one's, by the one index comparison under the comparison's policy:
    what a reader that asks about the indexes rather than the recreate reads
    (drift, #701). They are not changes of the diff: the recreate writes
    ``new_indexes`` whole, so no SQL, order, tier or wire field reads them. A
    TVIEW's index changes will be top-level changes instead, because a TVIEW
    replaced in place keeps its user indexes.
    """

    VERB: ClassVar[str] = "REPLACE"

    ref: ObjectRef
    old: DDLObject
    new: DDLObject
    old_indexes: tuple[Index, ...] = ()
    new_indexes: tuple[Index, ...] = ()
    index_changes: tuple[IndexAdded | IndexDropped, ...] = ()

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.ref.qualified,
            "old_value": self.old.create_sql,
            "new_value": self.new.create_sql,
            "details": self._details(),
        }


@dataclass(frozen=True)
class Dependent:
    """A view, a materialized view or a TVIEW a column change has to drop and create again.

    ``obj`` is its statement on the side it is created from, ``indexes`` the ones a
    materialized view or a TVIEW holds there, and ``attached`` its grants, comment
    and owner: what the other side holds, which a ``DROP`` takes with it, then what
    this side writes, each statement once (#787).
    """

    obj: DDLObject
    indexes: tuple[Index, ...] = ()
    attached: tuple[str, ...] = ()

    @property
    def ref(self) -> ObjectRef:
        """The dependent's key."""
        return self.obj.ref


class _Rebuild(_Change):
    """The relations PostgreSQL will not let a column change pass under (#765).

    ``ALTER COLUMN … TYPE`` and ``DROP COLUMN`` are refused while a view reads the
    column, and a view on that view holds the first one in place. A migration
    drops them first, in reverse dependency order (:class:`DependentsDropped`),
    and creates them again from the new tree once every table is edited, in
    dependency order (:class:`DependentsRecreated`). ``dependents`` are in
    dependency order: each after the ones it reads.
    """

    __slots__ = ()

    TEMPLATE: ClassVar[str] = "{verb} {name}"
    VERB: ClassVar[str]

    dependents: tuple[Dependent, ...]

    @property
    def ref(self) -> ObjectRef:
        """The first dependent: the view the others are created after."""
        return self.dependents[0].ref

    def _wire_fields(self) -> dict[str, Any]:
        return {
            "table": self.ref.qualified,
            "details": {
                "dependents": [
                    {"kind": d.ref.kind, "name": d.ref.qualified} for d in self.dependents
                ]
            },
        }

    def _text(self, wire: WireChange) -> str:
        names = ", ".join(d["name"] for d in (wire.details or {}).get("dependents", ()))
        return self.TEMPLATE.format(verb=self.VERB, name=names)


@dataclass(frozen=True)
class DependentsDropped(_Rebuild):
    """The dependents a column change is refused under, dropped before any table is edited.

    Carried as the old tree holds them: the down creates them again from it.
    """

    WIRE: ClassVar[str] = "DROP_DEPENDENTS"
    VERB: ClassVar[str] = "DROP DEPENDENTS"

    dependents: tuple[Dependent, ...]


@dataclass(frozen=True)
class DependentsRecreated(_Rebuild):
    """The dependents :class:`DependentsDropped` dropped, created again from the new tree."""

    WIRE: ClassVar[str] = "CREATE_DEPENDENTS"
    VERB: ClassVar[str] = "CREATE DEPENDENTS"

    dependents: tuple[Dependent, ...]


SchemaChange = (
    TableAdded
    | TableDropped
    | TableRenamed
    | ColumnAdded
    | ColumnDropped
    | ColumnRenamed
    | ColumnTypeChanged
    | ColumnNullabilityChanged
    | ColumnNotNullValidityChanged
    | ColumnDefaultChanged
    | ColumnOrderChanged
    | IndexAdded
    | IndexDropped
    | ForeignKeyAdded
    | ForeignKeyDropped
    | CheckConstraintAdded
    | CheckConstraintDropped
    | UniqueConstraintAdded
    | UniqueConstraintDropped
    | PrimaryKeyAdded
    | PrimaryKeyDropped
    | ExclusionConstraintAdded
    | ExclusionConstraintDropped
    | RowSecurityChanged
    | EnumTypeAdded
    | EnumTypeDropped
    | EnumValuesChanged
    | SequenceAdded
    | SequenceDropped
    | ObjectAdded
    | ObjectDropped
    | ObjectReplaced
    | DependentsDropped
    | DependentsRecreated
)
"""One difference between two schema trees. Closed: a new kind is a new variant here."""

#: The union in the six groups a renderer answers for, each a function of its own:
#: a 25-arm ``match`` is past the complexity a function here may have.
TableChange = TableAdded | TableDropped | TableRenamed
ColumnChange = (
    ColumnAdded
    | ColumnDropped
    | ColumnRenamed
    | ColumnTypeChanged
    | ColumnNullabilityChanged
    | ColumnNotNullValidityChanged
    | ColumnDefaultChanged
    | ColumnOrderChanged
)
TableObjectChange = (
    IndexAdded
    | IndexDropped
    | ForeignKeyAdded
    | ForeignKeyDropped
    | CheckConstraintAdded
    | CheckConstraintDropped
    | UniqueConstraintAdded
    | UniqueConstraintDropped
    | PrimaryKeyAdded
    | PrimaryKeyDropped
    | ExclusionConstraintAdded
    | ExclusionConstraintDropped
    | RowSecurityChanged
)
EnumOrSequenceChange = (
    EnumTypeAdded | EnumTypeDropped | EnumValuesChanged | SequenceAdded | SequenceDropped
)
DefinitionChange = ObjectAdded | ObjectDropped | ObjectReplaced
RebuildChange = DependentsDropped | DependentsRecreated

#: Every variant, for the guards that must answer for each.
KINDS: frozenset[type[SchemaChange]] = frozenset(get_args(SchemaChange))

#: The variants no statement carries — facts a database holds that DDL cannot
#: change, reported only where a database is a side of the comparison.
OBSERVATIONS: frozenset[type[SchemaChange]] = frozenset({ColumnOrderChanged})


#: ``confiture diff --format json``'s ``summary``, in its key order. A rename, a
#: column's type, nullability or default, an enum's labels and every object compared
#: by definition are not counted there.
_SUMMARY: tuple[tuple[str, tuple[type[SchemaChange], ...]], ...] = (
    ("tables_added", (TableAdded,)),
    ("tables_dropped", (TableDropped,)),
    ("tables_renamed", (TableRenamed,)),
    ("columns_added", (ColumnAdded,)),
    ("columns_dropped", (ColumnDropped,)),
    ("indexes_added", (IndexAdded,)),
    ("indexes_dropped", (IndexDropped,)),
    ("foreign_keys_added", (ForeignKeyAdded,)),
    ("foreign_keys_dropped", (ForeignKeyDropped,)),
    (
        "constraints_added",
        (CheckConstraintAdded, UniqueConstraintAdded, PrimaryKeyAdded, ExclusionConstraintAdded),
    ),
    (
        "constraints_dropped",
        (
            CheckConstraintDropped,
            UniqueConstraintDropped,
            PrimaryKeyDropped,
            ExclusionConstraintDropped,
        ),
    ),
    ("enum_types_added", (EnumTypeAdded,)),
    ("enum_types_dropped", (EnumTypeDropped,)),
    ("sequences_added", (SequenceAdded,)),
    ("sequences_dropped", (SequenceDropped,)),
)


@dataclass
class SchemaDiff:
    """The difference between two schemas."""

    changes: list[SchemaChange] = field(default_factory=list)
    #: Why the diff may not be the whole story: a duplicate definition on
    #: either side, which is not a change but is a reason the comparison read a
    #: tree the build may not produce. Empty when there is nothing to report —
    #: present either way, never absent-on-success.
    warnings: list[BuildWarning] = field(default_factory=list)

    def has_changes(self) -> bool:
        """Check if there are any changes."""
        return len(self.changes) > 0

    def wire(self) -> list[WireChange]:
        """Every change as the wire carries it."""
        return [change.to_wire() for change in self.changes]

    def summary(self) -> dict[str, int]:
        """How many changes of each counted kind — ``confiture diff``'s ``summary``."""
        return {
            key: sum(isinstance(change, kinds) for change in self.changes)
            for key, kinds in _SUMMARY
        }

    def __str__(self) -> str:
        """String representation of diff."""
        if not self.has_changes():
            return "No changes detected"
        return "\n".join(str(c) for c in self.changes)
