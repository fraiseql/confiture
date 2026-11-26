"""The object inventory the lint rules read.

Built once per lint run from ``pglast.parser.parse_sql``. Table and column names
are kept as written in the source — pglast folds unquoted identifiers to
lowercase, and ``naming_001`` / ``naming_002`` judge the spelling the author
typed — so each identifier is read back from the statement text at the node's
location. A schema qualifier is data on the object, never a reason to miss it.

Every ``CREATE`` is one entry: a second definition of the same key is a second
entry with its own offset, which is what the duplicate check reads. A function's
identity is its name *and* the types of its input parameters, so
``COMMENT ON FUNCTION f(integer)`` documents one overload and not its sibling.
Offsets and lines are character positions into the text that was parsed,
which is what pglast reports.
"""

import bisect
import copy
import functools
import re
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pglast.stream import RawStream

from confiture.core._pglast_enums import member as _pg_member
from confiture.core.ddl_walk import (
    ColumnEdit,
    ColumnFact,
    ObjectEdit,
    added_constraint,
    column_edit,
    default_kind,
    dropped_constraint,
    named_query,
    object_edits,
    object_kinds,
    read_column_constraints,
    read_constraint,
    read_index,
    read_like,
    relation_name,
    render_default,
    routine_body,
    routine_options,
    row_security_edit,
    standard_body,
    storage_pinned,
    tview_calls,
    tview_of,
    tview_options,
    validated_constraint,
    written_type,
)
from confiture.core.ddl_walk import type_name as ddl_type_name

# The fold lives in its own module so a reader that needs it but not a parser
# can have it; imported here because this is where object identity is decided.
from confiture.core.schema_identity import DEFAULT_SCHEMA, identifier_identity
from confiture.core.schema_model import (
    TVIEW_PREFIX,
    Column,
    Constraint,
    EnumType,
    Index,
    ObjectRef,
    RelationName,
    Routine,
    RoutineKind,
    SchemaModel,
    Signature,
    Table,
    TView,
    View,
    ref_for,
    routine_ref,
    tview_ref,
    view_ref,
)
from confiture.core.schema_model import Sequence as SequenceModel
from confiture.core.sql_lexer import ParsedFile
from confiture.core.type_lattice import (
    canonical_type,
    signature_from_type_names,
    signature_type,
    signatures_match,
)

_OBJECT_TABLE = _pg_member("ObjectType", "OBJECT_TABLE")
_OBJECT_FUNCTION = _pg_member("ObjectType", "OBJECT_FUNCTION")
_OBJECT_PROCEDURE = _pg_member("ObjectType", "OBJECT_PROCEDURE")
_OBJECT_ROUTINE = _pg_member("ObjectType", "OBJECT_ROUTINE")
_OBJECT_VIEW = _pg_member("ObjectType", "OBJECT_VIEW")
_OBJECT_MATVIEW = _pg_member("ObjectType", "OBJECT_MATVIEW")
_OBJECT_TYPE = _pg_member("ObjectType", "OBJECT_TYPE")
_OBJECT_DOMAIN = _pg_member("ObjectType", "OBJECT_DOMAIN")
_OBJECT_AGGREGATE = _pg_member("ObjectType", "OBJECT_AGGREGATE")

_PLAIN_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")

#: Which inventory kinds a ``COMMENT ON <object type>`` statement documents.
_COMMENT_TARGETS: dict[int | None, tuple[str, ...]] = {
    _OBJECT_TABLE: ("table", "tview"),
    _OBJECT_FUNCTION: ("function",),
    _OBJECT_PROCEDURE: ("procedure",),
    _OBJECT_ROUTINE: ("function", "procedure"),
    _OBJECT_VIEW: ("view",),
    _OBJECT_MATVIEW: ("matview",),
    _OBJECT_TYPE: ("type",),
    _OBJECT_DOMAIN: ("domain",),
}

#: The SQL keyword that names each inventory kind: what ``COMMENT ON <kind>``
#: and ``CREATE <kind>`` are spelled with, and — capitalised — the noun a
#: finding calls the object. One table, because a rule that invented its own
#: would be free to disagree with the inventory about what a ``matview`` is.
KIND_KEYWORD: dict[str, str] = {
    "table": "TABLE",
    "function": "FUNCTION",
    "procedure": "PROCEDURE",
    "view": "VIEW",
    "matview": "MATERIALIZED VIEW",
    "type": "TYPE",
    "domain": "DOMAIN",
    "aggregate": "AGGREGATE",
    "sequence": "SEQUENCE",
    # A pg_tviews TVIEW is created, commented on and dropped as a TABLE (#504).
    "tview": "TABLE",
}

#: Parameter modes that take part in a function's identity (IN, INOUT, VARIADIC
#: and the default mode); OUT and TABLE parameters do not.
_INPUT_MODES = frozenset({"d", "i", "b", "v"})
#: The schema pglast attaches to a type written in SQL-standard keyword form.
_CATALOG_SCHEMA = "pg_catalog"
#: Languages whose ``AS`` clause names a compiled symbol rather than holding a body.
_SYMBOL_LANGUAGES = frozenset({"c", "internal"})


#: A column, whole: the one model of it (``core/schema_model.py``). The name is
#: kept because the rules and ``drift.py`` have always read ``SchemaColumn``.
SchemaColumn = Column


@dataclass
class SchemaObject:
    """One ``CREATE`` statement, with what the rules need to know about it.

    ``kind`` is one of ``table``, ``function``, ``procedure``, ``aggregate``,
    ``view``, ``matview``, ``type`` (composite or enum), ``domain``,
    ``sequence`` or ``tview`` — the keys of :data:`KIND_KEYWORD`. ``signature`` is the
    comma-joined input parameter types of a routine *as written*, which is what
    a finding prints; ``signature_key`` is the same types canonicalised, which
    is what decides whether two routines are the same routine. Both ``None``
    for every other kind. They are two fields because pglast renders a type the
    way it was written, so ``timestamptz`` and ``timestamp with time zone``
    print differently and must compare equal (#275). ``offset``
    is the character position of the statement in the parsed text; ``file`` is
    set by callers that inventory one file at a time. ``replace`` and
    ``if_not_exists`` record ``CREATE OR REPLACE`` / ``IF NOT EXISTS``, which
    decide what a second definition of the same object does at build time.
    ``line`` is where the object's *name* is written and ``statement_line``
    where its ``CREATE`` begins — the same line for most statements, and not
    for one whose name is on a continuation line. ``comment`` is the text a
    ``COMMENT ON`` left on the object, kept rather than reduced to a flag so a
    rule can ask what the comment *says* and not only that one exists (#250).
    """

    kind: str
    name: str
    schema: str | None
    folded_name: str
    folded_schema: str | None
    line: int
    columns: list[SchemaColumn] = field(default_factory=list)
    #: A table's primary key, UNIQUEs, CHECKs and foreign keys, wherever the
    #: grammar allowed them to be written — on a column, at table level, or in a
    #: later ``ALTER TABLE … ADD CONSTRAINT``.
    constraints: list[Constraint] = field(default_factory=list)
    #: The NOT NULL constraints written at table level (PostgreSQL 18), name -> the
    #: column each covers: what ``ALTER TABLE … VALIDATE CONSTRAINT`` names.
    not_null_constraints: dict[str, str] = field(default_factory=dict)
    #: A table's indexes, folded on from their own ``CREATE INDEX`` statements.
    indexes: list[Index] = field(default_factory=list)
    #: The file and line each of those statements begins on — where a finding
    #: about an index points, and where a directive above it stands.
    index_sites: dict[Index, tuple[str | None, int]] = field(default_factory=dict)
    #: An enum's labels in declaration order; ``None`` for every other kind,
    #: a composite type included.
    enum_values: tuple[str, ...] | None = None
    #: A sequence's numeric options as written (``start``, ``increment``, …).
    sequence_options: dict[str, int | None] = field(default_factory=dict)
    has_primary_key: bool = False
    #: A table's ``ENABLE`` / ``FORCE ROW LEVEL SECURITY``, as its ``ALTER``s left them.
    row_security: bool = False
    force_row_security: bool = False
    is_partition: bool = False
    is_temporary: bool = False
    comment: str | None = None
    signature: str | None = None
    signature_key: Signature | None = None
    offset: int = 0
    file: str | None = None
    replace: bool = False
    if_not_exists: bool = False
    #: The parent of a ``PARTITION OF`` child, as pglast holds it.
    parent: RelationName | None = None
    #: Each table an ``INHERITS`` names, as pglast holds it.
    inherits: tuple[RelationName, ...] = ()
    statement_line: int = 1
    #: What a routine or a view *is*, beyond its identity — a body, a language,
    #: a query. Its name, schema and signature are this object's own, which an
    #: ``ALTER … RENAME`` edits; :func:`schema_model` puts the two together.
    routine: Routine | None = None
    view: View | None = None
    tview: TView | None = None

    @property
    def documented(self) -> bool:
        """Whether a ``COMMENT`` on this object left anything behind.

        ``COMMENT ON TABLE t IS NULL`` *removes* a comment and ``IS ''`` stores
        an empty one; neither documents the object, so what counts is what the
        statement left, not the statement (#250).
        """
        return bool(self.comment and self.comment.strip())

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name

    @property
    def identity(self) -> str:
        """``schema.name(signature)`` for routines, ``schema.name`` otherwise."""
        return (
            f"{self.qualified}({self.signature})" if self.signature is not None else self.qualified
        )


@dataclass(frozen=True)
class NameCollision:
    """A ``CREATE`` naming something its schema already holds as another kind (#638, #648).

    A schema's relation names — tables, views, materialized views, sequences,
    indexes, composite types — are one namespace, and a row-typed relation also
    takes its name among the schema's types. PostgreSQL skips a later
    ``IF NOT EXISTS`` create of a taken name (a notice) and refuses any other
    (:func:`name_clash` says which, and with what SQLSTATE); either way the
    object that took the name is the one the schema keeps, and the model keeps
    it too. Two definitions of one kind are ``build_001``'s instead.

    Attributes:
        name: The name, as written.
        kind: What the statement creates: ``index``, or the inventory kind.
        if_not_exists: Whether the statement says ``IF NOT EXISTS``.
        sqlstate: What PostgreSQL refuses the statement with; ``None`` when it skips it.
        file: The file of the statement that did not create its object.
        line: Its line.
        offset: Its offset in the tree, which identifies the statement.
        taken_by: What holds the name: ``index``, ``constraint`` or the inventory kind.
        taken_file: The file of the statement that took the name.
        taken_line: Its line.
    """

    name: str
    kind: str
    if_not_exists: bool
    sqlstate: str | None
    file: str | None
    line: int
    offset: int
    taken_by: str
    taken_file: str | None
    taken_line: int


@dataclass
class Inventory:
    """The objects a text creates, and the schemas it declares.

    ``schemas`` is kept beside ``objects`` rather than in it: a schema is a
    namespace, not an object in one, and the rules that walk ``objects`` — the
    duplicate check above all — would read a schema re-declared with
    ``IF NOT EXISTS`` in a second file as a duplicate definition, which is
    idiomatic rather than a mistake.
    """

    objects: list[SchemaObject] = field(default_factory=list)
    schemas: list[SchemaObject] = field(default_factory=list)
    #: Each ``CREATE`` whose name its schema already held as another kind when it ran.
    name_collisions: list[NameCollision] = field(default_factory=list)
    #: Each ``CREATE INDEX`` on a relation the tree had not declared when it ran,
    #: in order (#679). The model holds none of them: a relation the tree declares
    #: later is one the build fails at the index for, and one it never declares is
    #: someone else's — ``SchemaRead.dangling_indexes`` carries both to the diff.
    unattached_indexes: list[Index] = field(default_factory=list)

    @property
    def uncreated(self) -> frozenset[tuple[int, str]]:
        """The statements that create nothing, as ``(tree offset, folded name)``."""
        return frozenset(
            (clash.offset, identifier_identity(clash.name)) for clash in self.name_collisions
        )

    @property
    def tables(self) -> list[SchemaObject]:
        return [o for o in self.objects if o.kind == "table"]

    def find(self, folded_schema: str | None, folded_name: str) -> SchemaObject | None:
        """The table a statement refers to; a missing schema on either side matches any."""
        matches = self.find_all(("table",), folded_schema, folded_name)
        return matches[0] if matches else None

    def find_all(
        self,
        kinds: tuple[str, ...],
        folded_schema: str | None,
        folded_name: str,
        signature_key: Signature | None = None,
    ) -> list[SchemaObject]:
        """Every definition of the object a statement names, in source order.

        A missing schema on either side matches any schema; ``signature_key``
        narrows routines to one overload when given. It is the *canonical*
        argument types, never the text a finding prints: a ``COMMENT ON
        FUNCTION f(timestamp with time zone)`` documents ``f(timestamptz)``,
        because PostgreSQL resolves both to one function (#275). The same
        wildcard runs one level down, over each argument's own schema, so
        ``COMMENT ON FUNCTION app.f(custom_t)`` documents
        ``app.f(app.custom_t)``.
        """
        matches: list[SchemaObject] = []
        for obj in self.objects:
            if obj.kind not in kinds or obj.folded_name != folded_name:
                continue
            if (
                folded_schema is not None
                and obj.folded_schema is not None
                and obj.folded_schema != folded_schema
            ):
                continue
            if signature_key is not None and not signatures_match(obj.signature_key, signature_key):
                continue
            matches.append(obj)
        return matches


def _enum_value(value: Any) -> int | None:
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def identifier_at(sql: str, location: int | None, fallback: str) -> list[str]:
    """The (possibly qualified) identifier written at ``location``, quotes stripped.

    Returns one segment per dotted part; ``fallback`` (pglast's folded name) when
    the location is missing or does not start an identifier.
    """
    if location is None or location < 0 or location >= len(sql):
        return [fallback]
    segments: list[str] = []
    pos = location
    while pos < len(sql):
        if sql[pos] == '"':
            end = pos + 1
            text: list[str] = []
            while end < len(sql):
                if sql[end] == '"':
                    if end + 1 < len(sql) and sql[end + 1] == '"':
                        text.append('"')
                        end += 2
                        continue
                    break
                text.append(sql[end])
                end += 1
            segments.append("".join(text))
            pos = end + 1
        else:
            m = _PLAIN_IDENT.match(sql, pos)
            if not m:
                break
            segments.append(m.group(0))
            pos = m.end()
        if pos < len(sql) and sql[pos] == ".":
            pos += 1
            continue
        break
    return segments or [fallback]


@functools.lru_cache(maxsize=8)
def _newlines(sql: str) -> tuple[int, ...]:
    """Where every newline in *sql* is. Cached: one text is asked for thousands of lines."""
    positions: list[int] = []
    position = sql.find("\n")
    while position != -1:
        positions.append(position)
        position = sql.find("\n", position + 1)
    return tuple(positions)


def line_of(sql: str, location: int | None) -> int:
    """The 1-based line *location* falls on.

    A binary search over the text's newlines, not a count from the start: every
    object and column asks, so counting made reading a tree quadratic in its size
    — a 2.9 MB schema spent 5 of its 11 seconds here.
    """
    if location is None or location < 0:
        return 1
    return bisect.bisect_left(_newlines(sql), min(location, len(sql))) + 1


def statement_offset(sql: str, raw: Any) -> int:
    """Where the statement's first token starts, past any whitespace or comment.

    pglast reports character positions into the parsed text (verified against
    non-ASCII prefixes), so no byte-to-character conversion is applied.
    """
    pos = getattr(raw, "stmt_location", 0) or 0
    while pos < len(sql):
        if sql[pos].isspace():
            pos += 1
        elif sql.startswith("--", pos):
            newline = sql.find("\n", pos)
            pos = len(sql) if newline < 0 else newline + 1
        elif sql.startswith("/*", pos):
            close = sql.find("*/", pos + 2)
            pos = len(sql) if close < 0 else close + 2
        else:
            break
    return pos


def _sql_type(type_node: Any) -> str | None:
    """The type PostgreSQL will store for this column, spelled as SQL.

    ``RawStream`` gives the author's own spelling (``bigint``, ``varchar(255)``),
    not pglast's ``int8`` — which is what a finding should print. Two things it
    also gives are normalised away, both because PostgreSQL itself normalises
    them at DDL time and the live side therefore never reports them:

    * the ``pg_catalog.`` qualifier the parser attaches to ``json`` and ``bit``.
      It is the parser's, never the author's: no user schema can be called
      ``pg_catalog``, since the ``pg_`` prefix is reserved (#275).
    * array **dimensionality**. PostgreSQL records that a column is an array and
      never how many ``[]`` the DDL wrote, so ``INTEGER[][]`` *is* ``_int4`` and
      ``format_type`` returns ``integer[]``.

    The dimension collapse belongs here rather than in
    :func:`~confiture.core.type_lattice.canonical_type`: ``SqlType.dimensions``
    is part of a type's identity there, because ``text`` and ``text[]`` are two
    types, and a lattice that dropped the suffix would answer IDENTICAL for a
    change that rewrites every page. Here the question is different — what will the
    database hold — and the answer is one array.

    A *user* schema qualifier stays: ``app.custom_t`` and ``other.custom_t`` are
    two types.
    """
    if type_node is None:
        return None
    written = RawStream()(type_node).removeprefix(f"{_CATALOG_SCHEMA}.")
    return written[: -2 * (written.count("[]") - 1)] if written.count("[]") > 1 else written


def _column(sql: str, node: Any) -> tuple[SchemaColumn, tuple[Constraint, ...]]:
    """One ``ColumnDef``: the column, and the constraints its own clauses add to the table.

    What the clauses *mean* is ``ddl_walk.read_column_constraints``' answer — the
    one reader of a ``Constraint`` node. A primary key among them is applied to
    the column by :func:`_apply_primary_keys`, where a table-level one is too.
    """
    written = identifier_at(sql, getattr(node, "location", None), node.colname)[-1]
    fact, constraints = read_column_constraints(node)
    type_node = getattr(node, "typeName", None)
    column = SchemaColumn(
        name=written,
        folded=node.colname,
        line=line_of(sql, getattr(node, "location", None)),
        type_text=_sql_type(type_node),
        type_key=canonical_type(ddl_type_name(type_node)),
        raw_sql_type=written_type(type_node),
        not_null=fact.not_null,
        default=fact.default,
        default_kind=fact.default_kind,
        identity=fact.identity,
        generated=fact.generated,
        generated_kind=fact.generated_kind,
    )
    return column, constraints


def _add_constraints(table: SchemaObject, constraints: Iterable[Constraint]) -> None:
    """Record *constraints* on *table*; a primary key also marks the columns it covers.

    A primary key makes its columns ``NOT NULL`` whichever spelling declared it.
    ``PRIMARY KEY (id)`` at table level left the column nullable here while the
    differ read it ``NOT NULL`` — so ``confiture drift`` reported a database
    applied verbatim from its own DDL as drifted.
    """
    for constraint in constraints:
        table.constraints.append(constraint)
        if constraint.kind == "primary_key":
            _mark_primary_key(table, constraint)


def _mark_primary_key(table: SchemaObject, constraint: Constraint) -> None:
    """The columns *constraint*, a primary key, covers: part of it, and ``NOT NULL``."""
    table.has_primary_key = True
    covered = set(constraint.columns)
    table.columns = [
        replace(column, primary_key=True, not_null=True, not_null_validated=True)
        if column.folded in covered
        else column
        for column in table.columns
    ]


def _drop_constraint(table: SchemaObject, name: str) -> None:
    """Remove the constraint named *name*; a primary key's columns stay ``NOT NULL``.

    Measured on PostgreSQL 18.4: dropping a primary key leaves its columns'
    not-null constraints in place, and dropping a not-null constraint — by the name
    the tree gave it or PostgreSQL's ``<table>_<column>_not_null`` — makes its column
    nullable.
    """
    column = table.not_null_constraints.pop(name, None) or next(
        (
            c.folded
            for c in table.columns
            if c.not_null and name == f"{table.folded_name}_{c.folded}_not_null"
        ),
        None,
    )
    if column is not None:
        _edited(table, column, not_null=False, not_null_validated=True)
        return
    dropped = [c for c in table.constraints if c.name == name]
    if not dropped:
        return
    table.constraints = [c for c in table.constraints if c.name != name]
    if any(c.kind == "primary_key" for c in dropped):
        table.has_primary_key = False
        table.columns = [replace(column, primary_key=False) for column in table.columns]


def _not_null_written(table: SchemaObject, fact: ColumnFact, *, validated: bool) -> None:
    """A ``NOT NULL`` written at table level (PostgreSQL 18), on the column it names.

    It is recorded under its name — PostgreSQL's ``<table>_<column>_not_null`` when
    the tree wrote none — for a later ``VALIDATE CONSTRAINT``. On a column that is
    ``NOT NULL`` already it changes nothing: PostgreSQL keeps the one it has.
    """
    if fact.column is None or not fact.not_null:
        return
    held = next((c for c in table.columns if c.folded == fact.column), None)
    if held is None:
        return
    name = fact.constraint or f"{table.folded_name}_{fact.column}_not_null"
    table.not_null_constraints[name] = fact.column
    if not held.not_null:
        _edited(table, fact.column, not_null=True, not_null_validated=validated)


def _append_column(sql: str, table: SchemaObject, node: Any, *, file: str | None = None) -> None:
    """Add the column *node* declares, unless the table already holds one of that name.

    A second ``ADD COLUMN a`` is what a database built from the tree never holds:
    with ``IF NOT EXISTS`` PostgreSQL skips it, and without it the build fails at
    that statement — so the column is the one declared first, either way.
    """
    column, constraints = _column(sql, node)
    if any(existing.folded == column.folded for existing in table.columns):
        return
    table.columns.append(replace(column, file=file))
    _add_constraints(table, constraints)


# Two functions over one `TypeName`, and they answer different questions.
# Public, because `func_001` and `sec_002` walk their own files and ask here
# rather than keep a pasted alias table of their own (#275).
# `_type_text` is the **prose**: what a finding prints, spelled the way the
# author wrote it, so `app.fn_c(integer)` and never `app.fn_c(int4)`.
# `_type_key` is the **identity**: what decides whether two routines are the
# same routine. Do not unify them — pglast renders a type as it was written, so
# the prose is exactly what cannot be compared (#275).


def _without_typmods(type_name: Any) -> Any:
    """A copy of ``type_name`` with its typmods blanked; the parsed tree is left as it was.

    Shallow on purpose (#433): ``RawStream`` attaches an ``ancestors`` chain to every
    node it renders, so a deep copy of a rendered argument's type follows it through
    the whole statement — every parameter, once per argument — and a routine with
    ~30 parameters exceeds the recursion limit.
    """
    bare = copy.copy(type_name)
    bare.typmods = None
    return bare


def type_text(type_name: Any) -> str:
    """``integer[]`` for a ``TypeName``, typmods dropped — an argument, as written.

    A leading ``pg_catalog.`` is dropped too. ``RawStream`` prints the qualifier
    pglast attached, which for ``json`` and ``bit`` is the whole rendering:
    kept, a ``doc_002`` finding would read ``Function 'app.fn_j(pg_catalog.json)'
    should have a COMMENT`` and its suggested fix would tell the author to write
    that. No
    user schema can be called ``pg_catalog`` — the ``pg_`` prefix is reserved —
    so the qualifier is always the parser's.
    """
    rendered = RawStream()(_without_typmods(type_name))
    return rendered.removeprefix(f"{_CATALOG_SCHEMA}.")


def type_key(type_name: Any) -> tuple[str | None, str]:
    """``(schema, canonical name)`` — an argument's identity, not its spelling.

    Typmods are dropped first, because PostgreSQL ignores them in a routine
    signature *and* because pglast gives the keyword form ``char`` an implicit
    typmod of 1 that bare ``bpchar`` does not have: without the drop those two
    key as ``char(1)`` and ``char``.

    The schema is kept apart from the name rather than joined, so that "a
    missing schema matches any schema" — the rule ``find_all`` already applies
    to an object's own schema — can be expressed one level down.
    """
    rendered = ddl_type_name(_without_typmods(type_name)) or ""
    schema, _, name = rendered.rpartition(".")
    return (schema or None), signature_type(name)


def _signature(parameters: Any) -> str:
    return ", ".join(type_text(p.argType) for p in _input_parameters(parameters))


def _signature_key(parameters: Any) -> Signature:
    return tuple(type_key(p.argType) for p in _input_parameters(parameters))


def _input_parameters(parameters: Any) -> list[Any]:
    """The parameters that are part of the signature: ``OUT`` and ``TABLE`` are not."""
    return [p for p in parameters or [] if getattr(p.mode, "value", p.mode) in _INPUT_MODES]


def split_names(names: Any) -> tuple[str | None, str]:
    """``(schema, name)`` from a pglast name list; the schema is ``None`` when absent."""
    parts = [getattr(n, "sval", None) for n in names or []]
    parts = [p for p in parts if p is not None]
    return (parts[-2] if len(parts) >= 2 else None), parts[-1]


def _object(
    kind: str, schema: str | None, name: str, line: int, offset: int, **extra: Any
) -> SchemaObject:
    return SchemaObject(
        kind=kind,
        name=name,
        schema=schema,
        folded_name=name,
        folded_schema=schema,
        line=line,
        offset=offset,
        **extra,
    )


def _table_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    rv = stmt.relation
    parts = identifier_at(sql, rv.location, rv.relname)
    name = parts[-1]
    schema = parts[-2] if len(parts) >= 2 else None
    table = SchemaObject(
        kind="table",
        name=name,
        schema=schema,
        folded_name=rv.relname,
        folded_schema=rv.schemaname,
        line=line_of(sql, rv.location),
        is_partition=stmt.partbound is not None,
        is_temporary=getattr(rv, "relpersistence", "p") == "t",
        offset=offset,
        if_not_exists=bool(getattr(stmt, "if_not_exists", False)),
        parent=_parent_name(stmt),
        inherits=_inherited_names(stmt),
    )
    not_nulls: list[ColumnFact] = []
    for elt in stmt.tableElts or []:
        kind = type(elt).__name__
        if kind == "ColumnDef":
            _append_column(sql, table, elt)
        elif kind == "Constraint":
            read = read_constraint(elt)
            if isinstance(read, Constraint):
                _add_constraints(table, (read,))
            elif isinstance(read, ColumnFact):
                not_nulls.append(read)
    for fact in not_nulls:
        # A new table is empty: PostgreSQL validates a `NOT VALID` written here.
        _not_null_written(table, fact, validated=True)
    return table


def _parent_name(stmt: Any) -> RelationName | None:
    """The parent of a ``PARTITION OF`` child (folded, as pglast holds it)."""
    if stmt.partbound is None:
        return None
    names = (relation_name(rv) for rv in getattr(stmt, "inhRelations", None) or ())
    return next((name for name in names if name is not None), None)


def _inherited_names(stmt: Any) -> tuple[RelationName, ...]:
    """Each table an ``INHERITS`` names; ``()`` for a partition."""
    if stmt.partbound is not None:
        return ()
    names = (relation_name(rv) for rv in getattr(stmt, "inhRelations", None) or ())
    return tuple(name for name in names if name is not None)


def _routine_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    schema, name = split_names(stmt.funcname)
    language, body = routine_body(stmt)
    sql_body = standard_body(stmt)
    options = routine_options(stmt)
    kind: RoutineKind = "procedure" if stmt.is_procedure else "function"
    return _object(
        kind,
        schema,
        name,
        line_of(sql, offset),
        offset,
        signature=_signature(stmt.parameters),
        signature_key=_signature_key(stmt.parameters),
        replace=bool(getattr(stmt, "replace", False)),
        routine=Routine(
            name=name,
            kind=kind,
            returns=RawStream()(stmt.returnType) if stmt.returnType is not None else None,
            language=language,
            # A C or internal routine's AS clause names a symbol, not a body.
            body=sql_body or (None if language in _SYMBOL_LANGUAGES else body),
            standard_body=sql_body is not None,
            security_definer=options.security_definer,
            search_path_pinned=options.search_path_pinned,
            volatility=options.volatility,
        ),
    )


def _aggregate_from_define(sql: str, stmt: Any, offset: int) -> SchemaObject | None:
    """``CREATE AGGREGATE``: a routine, identified like one by its input types.

    ``DefineStmt`` is also ``CREATE OPERATOR``, ``CREATE COLLATION`` and the
    rest, so the object type is checked first. ``args`` is ``(parameters,
    direct-argument count)`` in the modern spelling — with ``None`` parameters
    for ``(*)`` — and ``None`` for the ``basetype =`` one, whose types live in
    the definition list instead.
    """
    if _enum_value(stmt.kind) != _OBJECT_AGGREGATE:
        return None
    schema, name = split_names(stmt.defnames)
    args = getattr(stmt, "args", None)
    return _object(
        "aggregate",
        schema,
        name,
        line_of(sql, offset),
        offset,
        signature=_signature(args[0] if args else None),
        signature_key=_signature_key(args[0] if args else None),
        routine=Routine(name=name, kind="aggregate"),
    )


def _relation_object(sql: str, kind: str, rv: Any, offset: int) -> SchemaObject:
    return _object(kind, rv.schemaname, rv.relname, line_of(sql, rv.location), offset)


def _view_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    view = _relation_object(sql, "view", stmt.view, offset)
    view.replace = bool(getattr(stmt, "replace", False))
    names = [alias.sval for alias in stmt.aliases or ()]
    view.view = View(name=view.name, definition=named_query(stmt.query, names, view.name))
    return view


def _from_create_table_as(sql: str, stmt: Any, offset: int) -> SchemaObject | None:
    """``CREATE MATERIALIZED VIEW``, or a pg_tviews TVIEW; any other ``CREATE TABLE AS`` is data.

    pg_tviews takes a ``CREATE TABLE … AS`` whose target is named ``tv_*`` and
    nothing else (#504); the reader applies its rule.
    """
    if _enum_value(stmt.objtype) != _OBJECT_MATVIEW:
        rel = stmt.into.rel
        if _enum_value(stmt.objtype) != _OBJECT_TABLE or not rel.relname.startswith(TVIEW_PREFIX):
            return None
        tview = _relation_object(sql, "tview", rel, offset)
        options = tview_options(stmt)
        tview.tview = tview_of(tview.name, RawStream()(stmt.query), options)
        return tview
    matview = _relation_object(sql, "matview", stmt.into.rel, offset)
    matview.if_not_exists = bool(getattr(stmt, "if_not_exists", False))
    names = [name.sval for name in stmt.into.colNames or ()]
    matview.view = View(
        name=matview.name,
        materialized=True,
        definition=named_query(stmt.query, names, matview.name),
    )
    return matview


def _composite_type_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    return _relation_object(sql, "type", stmt.typevar, offset)


def _enum_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    schema, name = split_names(stmt.typeName)
    labels = tuple(value.sval for value in stmt.vals or ())
    return _object("type", schema, name, line_of(sql, offset), offset, enum_values=labels)


def _domain_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    schema, name = split_names(stmt.domainname)
    return _object("domain", schema, name, line_of(sql, offset), offset)


def _sequence_from_create(sql: str, stmt: Any, offset: int) -> SchemaObject:
    sequence = _relation_object(sql, "sequence", stmt.sequence, offset)
    for option in stmt.options or ():
        arg = getattr(option, "arg", None)
        sequence.sequence_options[option.defname] = getattr(arg, "ival", None)
    sequence.if_not_exists = bool(getattr(stmt, "if_not_exists", False))
    return sequence


#: Which builder reads which parse node. A statement whose node is absent here
#: creates nothing the rules inventory; a builder that returns ``None`` saw a
#: node it shares with another statement (``DefineStmt``, ``CreateTableAsStmt``).
_BUILDERS: dict[str, Callable[[str, Any, int], SchemaObject | None]] = {
    "CreateStmt": _table_from_create,
    "CreateFunctionStmt": _routine_from_create,
    "DefineStmt": _aggregate_from_define,
    "ViewStmt": _view_from_create,
    "CreateTableAsStmt": _from_create_table_as,
    "CompositeTypeStmt": _composite_type_from_create,
    "CreateEnumStmt": _enum_from_create,
    "CreateDomainStmt": _domain_from_create,
    "CreateSeqStmt": _sequence_from_create,
}


def object_from_statement(sql: str, raw: Any) -> SchemaObject | None:
    """The one entry this statement creates, or ``None`` when it creates none."""
    stmt = raw.stmt
    builder = _BUILDERS.get(type(stmt).__name__)
    if builder is None:
        return None
    offset = statement_offset(sql, raw)
    obj = builder(sql, stmt, offset)
    if obj is not None:
        obj.statement_line = line_of(sql, offset)
    return obj


def tviews_from_calls(sql: str, raw: Any) -> list[SchemaObject]:
    """Each TVIEW a ``SELECT`` creates through pg_tviews' functions, in call order.

    ``SELECT tviews.pg_tviews_create_or_replace('tv_post', $$…$$, options => …)`` is
    the TVIEW its ``CREATE TABLE tv_post AS …`` would be, the options passed pinned
    as the CTAS pins them. A call whose name is not a constant names nothing.
    """
    calls = [
        call for call in tview_calls(raw.stmt) if call.action != "drop" and call.name is not None
    ]
    if not calls:
        return []
    offset = statement_offset(sql, raw)
    line = line_of(sql, offset)
    found = []
    for call in calls:
        tview = _object("tview", call.schema, str(call.name), line, offset)
        tview.statement_line = line
        tview.tview = tview_of(tview.name, call.query, call.options)
        found.append(tview)
    return found


def _schema_declaration(sql: str, raw: Any) -> SchemaObject | None:
    """``CREATE SCHEMA app``, or ``None`` for any other statement.

    ``CREATE SCHEMA AUTHORIZATION bob`` names the role, not the schema, so
    there is nothing to record.
    """
    stmt = raw.stmt
    if type(stmt).__name__ != "CreateSchemaStmt" or not getattr(stmt, "schemaname", None):
        return None
    offset = statement_offset(sql, raw)
    declared = _object("schema", None, stmt.schemaname, line_of(sql, offset), offset)
    declared.statement_line = declared.line
    return declared


def _added(parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    _append_column(parsed.text, table, edit.coldef, file=parsed.label)


def _dropped(_parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    table.columns = [column for column in table.columns if column.folded != edit.column]


def _retyped(_parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    """The type as the ``ALTER`` wrote it, on the column the ``CREATE`` declared.

    A retype never invents a column: naming one the tree has not created is an
    ``ALTER`` against a schema built elsewhere, which both readers ignore.
    """
    type_node = getattr(edit.coldef, "typeName", None)
    _edited(
        table,
        edit.column,
        type_text=_sql_type(type_node),
        type_key=canonical_type(ddl_type_name(type_node)),
        raw_sql_type=written_type(type_node),
    )


def _edited(table: SchemaObject, column_name: str | None, **changes: Any) -> None:
    """Replace one column with a copy carrying *changes*; a name not there is ignored."""
    table.columns = [
        replace(column, **changes) if column.folded == column_name else column
        for column in table.columns
    ]


def _set_not_null(_parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    """``SET NOT NULL`` scans the table: on PostgreSQL 18 it validates a ``NOT VALID`` one."""
    _edited(table, edit.column, not_null=True, not_null_validated=True)


def _drop_not_null(_parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    _edited(table, edit.column, not_null=False, not_null_validated=True)


def _set_default(_parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    _edited(
        table,
        edit.column,
        default=render_default(edit.default),
        default_kind=default_kind(edit.default),
    )


def _drop_default(_parsed: ParsedFile, table: SchemaObject, edit: ColumnEdit) -> None:
    _edited(table, edit.column, default=None, default_kind=None)


#: ``ColumnEdit.kind`` -> how the inventory applies it to its own model. The
#: decision itself is ``ddl_walk.column_edit``, shared with the differ, which
#: applies the same edits to a model that shares none of these types (#301).
_COLUMN_APPLIERS: dict[str, Callable[[ParsedFile, SchemaObject, ColumnEdit], None]] = {
    "add": _added,
    "drop": _dropped,
    "retype": _retyped,
    "set_not_null": _set_not_null,
    "drop_not_null": _drop_not_null,
    "set_default": _set_default,
    "drop_default": _drop_default,
}


def _apply_alter(parsed: ParsedFile, stmt: Any, inventory: Inventory) -> None:
    """Fold one ``ALTER TABLE`` into the table the tree already created.

    An ``ALTER`` naming a table this tree never creates has nothing to fold into
    and is ignored: it belongs to a schema built elsewhere.
    """
    rv = stmt.relation
    table = inventory.find(rv.schemaname, rv.relname)
    if table is None:
        # A TVIEW is a table to PostgreSQL, and `SET LOGGED` or `SET (fillfactor = n)`
        # pins its storage as `UNLOGGED` or `WITH (…)` on the `CREATE` does.
        for tview in inventory.find_all(("tview",), rv.schemaname, rv.relname):
            for cmd in stmt.cmds or []:
                if tview.tview is not None and (pinned := storage_pinned(cmd)):
                    tview.tview = replace(tview.tview, **pinned)
        return
    for cmd in stmt.cmds or []:
        node = added_constraint(cmd)
        if node is not None:
            # A table-level constraint, so it lands on the table — which is why
            # it is not a `ColumnEdit`.
            read = read_constraint(node)
            if isinstance(read, Constraint):
                _add_constraints(table, (read,))
            elif isinstance(read, ColumnFact):
                _not_null_written(table, read, validated=read.not_null_validated)
            continue
        if (validated := validated_constraint(cmd)) is not None:
            if (column := table.not_null_constraints.get(validated)) is not None:
                _edited(table, column, not_null_validated=True)
            continue
        if (security := row_security_edit(cmd)) is not None:
            setattr(table, *security)
            continue
        dropped = dropped_constraint(cmd)
        if dropped is not None:
            _drop_constraint(table, dropped)
            continue
        edit = column_edit(cmd)
        apply = _COLUMN_APPLIERS.get(edit.kind) if edit is not None else None
        if apply is not None and edit is not None:
            apply(parsed, table, edit)


def _held_table(
    inventory: Inventory, held: RelationName, before: int | None = None
) -> SchemaObject | None:
    """The table *held* names; declared before *before*, when given."""
    found = inventory.find_all(("table",), held.schema, held.name)
    return next((t for t in found if before is None or t.offset < before), None)


def _apply_like(stmt: Any, table: SchemaObject | None, inventory: Inventory) -> None:
    """Write the columns each ``LIKE`` of a ``CREATE TABLE`` copies, where the clause stands.

    It runs in statement order with the ``ALTER``s, so the source is copied as it
    stands at this ``CREATE`` — an ``ALTER`` after it does not reach the copy, as
    in PostgreSQL (#467). A copy is written where the table's name is: the clause
    that made it is on that statement, and :func:`attribute_files` moves it with
    the table. A source the tree does not declare copies nothing.
    """
    elements = list(stmt.tableElts or [])
    likes = [read_like(element) for element in elements]
    if table is None or not any(likes):
        return
    own = {column.folded: column for column in table.columns}
    columns: list[SchemaColumn] = []
    for element, like in zip(elements, likes, strict=True):
        if like is None:
            written = own.pop(getattr(element, "colname", None) or "", None)
            columns.extend([written] if written is not None else [])
            continue
        source = _held_table(inventory, like.source, before=table.offset)
        copied = source.columns if source is not None else []
        columns.extend(
            replace(like.copy(column), line=table.line, file=table.file) for column in copied
        )
    kept: dict[str, SchemaColumn] = {}
    for column in (*columns, *own.values()):
        kept.setdefault(column.folded, column)
    table.columns = list(kept.values())
    # `PRIMARY KEY (id)` may name a column only the copy brought.
    for constraint in table.constraints:
        if constraint.kind == "primary_key":
            _mark_primary_key(table, constraint)


# An edit's names are as the parser holds them: an unquoted one already folded,
# a quoted one kept. Folding them again would turn "BadT" into a name the tree
# never gave.
def _renamed_object(obj: SchemaObject, edit: ObjectEdit) -> None:
    obj.name = edit.new_name or obj.name
    obj.folded_name = edit.new_name or obj.folded_name


def _moved_object(obj: SchemaObject, edit: ObjectEdit) -> None:
    obj.schema = edit.new_schema or obj.schema
    obj.folded_schema = edit.new_schema or obj.folded_schema


def _renamed_column(obj: SchemaObject, edit: ObjectEdit) -> None:
    obj.columns = [
        replace(column, name=edit.new_name or column.name, folded=edit.new_name or column.folded)
        if column.folded == edit.column
        else column
        for column in obj.columns
    ]


#: ``ObjectEdit.kind`` -> how the inventory applies it to one object it holds.
#: ``drop`` is not here: it removes the object from the inventory rather than
#: editing it, so it is the one case that needs the list.
_OBJECT_APPLIERS: dict[str, Callable[[SchemaObject, ObjectEdit], None]] = {
    "rename": _renamed_object,
    "rename_column": _renamed_column,
    "set_schema": _moved_object,
}


def _targets(inventory: Inventory, edit: ObjectEdit, offset: int) -> list[SchemaObject]:
    """Every object the edit names that the tree had already declared *at* ``offset``.

    ``find_all`` decides what "the same object" means — a missing schema on
    either side matches any, and a routine is narrowed to one overload by its
    canonical argument types. A statement naming a kind the inventory does not
    model (a trigger, a policy, an extension) matches nothing here, and is
    ``ddl_objects``' to answer for.

    The offset is what makes ``DROP TABLE IF EXISTS x; CREATE TABLE x (…);`` —
    an everyday idiom — declare ``x``. :func:`build_inventory` collects every
    ``CREATE`` before it folds anything, so without it a drop would reach a table
    written after it and delete something the tree really does declare.
    """
    if edit.object_kind == "schema":
        candidates = [obj for obj in inventory.schemas if obj.folded_name == edit.name.lower()]
    else:
        signature_key = (
            signature_from_type_names(edit.arg_types) if edit.arg_types is not None else None
        )
        candidates = inventory.find_all(
            object_kinds(edit.object_kind), edit.schema, edit.name, signature_key
        )
    return [obj for obj in candidates if obj.offset < offset]


#: The kinds an index can be built on.
_INDEXED_KINDS = ("table", "matview", "tview")


#: The kinds that hold a name in a schema's relation or type namespace.
_NAMED_KINDS = ("table", "view", "matview", "sequence", "tview", "type", "domain")
#: The constraints PostgreSQL backs with an index of the constraint's name.
_INDEXED_CONSTRAINTS = frozenset({"primary_key", "unique", "exclusion"})

#: The relations whose create also takes their name among the schema's types (a row type).
_ROW_TYPED = frozenset({"table", "view", "matview", "tview", "composite"})
#: What holds a relation name (``pg_class``).
_RELATIONS = _ROW_TYPED | {"sequence", "index"}
#: The types that are no relation, yet hold the name a relation's row type needs.
_TYPES_ONLY = frozenset({"enum", "domain"})
#: :func:`name_clash`'s answer for a create PostgreSQL skips.
SKIPPED = "skipped"


def name_clash(
    holder: str, later: str, *, if_not_exists: bool, replace: bool = False
) -> str | None:
    """What PostgreSQL does with a create of *later* on a name *holder* already holds.

    Measured on PostgreSQL 18.4, both arguments namespace kinds (``table``,
    ``view``, ``matview``, ``tview``, ``sequence``, ``index``, ``composite``,
    ``enum``, ``domain``) of different kinds: :data:`SKIPPED` when it skips the
    statement (``IF NOT EXISTS`` over a relation), the SQLSTATE it refuses the
    statement with, or ``None`` when both stand (an enum or a domain beside a
    sequence or an index, neither of which has a row type).
    """
    if later in _RELATIONS:
        if holder in _TYPES_ONLY:
            return None if later == "index" else "42710"
        if holder not in _RELATIONS:
            return None
        if later == "view" and replace:
            return "42809"
        if later == "composite":
            return "42710" if holder in _ROW_TYPED else "42P07"
        return SKIPPED if if_not_exists else "42P07"
    if later in _TYPES_ONLY and holder in _ROW_TYPED | _TYPES_ONLY:
        return "42710"
    return None


def namespace_kind(obj: SchemaObject) -> str:
    """What *obj* is to PostgreSQL's namespaces: the inventory calls an enum and a composite ``type``."""
    if obj.kind == "type":
        return "enum" if obj.enum_values is not None else "composite"
    return obj.kind


def _takes_name(obj: SchemaObject, inventory: Inventory) -> bool:
    """Whether *obj*'s create takes its name; if not, it leaves the inventory and is recorded."""
    later = namespace_kind(obj)
    for holder in _holders(inventory, obj.folded_schema, obj.folded_name, obj.offset):
        if holder.kind == obj.kind:
            # One kind defined twice: build_001's, and the fold keeps the build's definition.
            return True
        verdict = name_clash(
            holder.namespace_kind,
            later,
            if_not_exists=obj.if_not_exists,
            replace=obj.replace,
        )
        if verdict is None:
            continue
        inventory.objects = [o for o in inventory.objects if o is not obj]
        inventory.name_collisions.append(
            NameCollision(
                name=obj.name,
                kind=obj.kind,
                if_not_exists=obj.if_not_exists,
                sqlstate=None if verdict == SKIPPED else verdict,
                file=obj.file,
                line=obj.line,
                offset=obj.offset,
                taken_by=holder.kind,
                taken_file=holder.file,
                taken_line=holder.line,
            )
        )
        return False
    return True


def _apply_index(parsed: ParsedFile, raw: Any, inventory: Inventory) -> None:
    """Fold a ``CREATE INDEX`` onto the table — or materialized view — the tree declared.

    One on a relation the tree has not declared *by then* is kept aside,
    unattached (#679): the inventory lists every ``CREATE`` before it folds, so
    a relation declared later is found, and an index the build fails at must
    not be placed on it. An index takes its name in its table's schema, among
    every relation there; a statement naming one already taken creates nothing
    (#638).
    """
    relation = raw.stmt.relation
    offset = parsed.base + statement_offset(parsed.text, raw)
    found = [
        obj
        for obj in inventory.find_all(_INDEXED_KINDS, relation.schemaname, relation.relname)
        if obj.offset < offset
    ]
    if not found:
        table = relation_name(relation)
        if table is not None:
            inventory.unattached_indexes.append(read_index(raw.stmt, table=table))
        return
    target = found[0]
    index = read_index(raw.stmt, table=RelationName(target.schema, target.name))
    line = line_of(parsed.text, offset - parsed.base)
    if_not_exists = bool(raw.stmt.if_not_exists)
    for holder in (
        _holders(inventory, target.folded_schema, identifier_identity(index.name), offset)
        if index.name is not None
        else ()
    ):
        verdict = name_clash(holder.namespace_kind, "index", if_not_exists=if_not_exists)
        if verdict is None:
            continue
        inventory.name_collisions.append(
            NameCollision(
                name=index.name,
                kind="index",
                if_not_exists=if_not_exists,
                sqlstate=None if verdict == SKIPPED else verdict,
                file=parsed.label,
                line=line,
                offset=offset,
                taken_by=holder.kind,
                taken_file=holder.file,
                taken_line=holder.line,
            )
        )
        return
    target.indexes.append(index)
    target.index_sites[index] = (parsed.label, line)


@dataclass(frozen=True)
class _Holder:
    """What holds a name in a schema, and where it was written."""

    kind: str
    namespace_kind: str
    file: str | None
    line: int


def _holders(
    inventory: Inventory, folded_schema: str | None, folded: str, before: int
) -> list[_Holder]:
    """Everything that holds the name *folded* in a schema before offset *before*.

    Objects the tree has declared and not dropped, then indexes and the indexes
    of ``PRIMARY KEY``/``UNIQUE``/``EXCLUDE`` keys. Several can stand at once (an
    enum beside a sequence of its name), so each is returned.
    """
    holders = [
        _Holder(obj.kind, namespace_kind(obj), obj.file, obj.line)
        for obj in inventory.find_all(_NAMED_KINDS, folded_schema, folded)
        if obj.offset < before
    ]
    for obj in inventory.objects:
        if (
            obj.kind not in _INDEXED_KINDS
            or obj.offset >= before
            or not _same_schema(obj.folded_schema, folded_schema)
        ):
            continue
        held = [
            (index.name, "index", obj.index_sites.get(index, (obj.file, obj.line)))
            for index in obj.indexes
        ] + [
            (key.name, "constraint", (obj.file, obj.line))
            for key in obj.constraints
            if key.kind in _INDEXED_CONSTRAINTS
        ]
        holders.extend(
            _Holder(kind, "index", *site)
            for written, kind, site in held
            if written is not None and identifier_identity(written) == folded
        )
    return holders


def _same_schema(left: str | None, right: str | None) -> bool:
    """Two folded schemas name one schema; a missing one matches any, as ``find_all`` reads it."""
    return left is None or right is None or left == right


def _drop_index(inventory: Inventory, edit: ObjectEdit) -> None:
    """``DROP INDEX``: an index name is unique per schema, and the statement names no table."""
    for target in inventory.objects:
        if target.kind not in _INDEXED_KINDS:
            continue
        if edit.schema is None or target.folded_schema in (None, edit.schema):
            target.indexes = [ix for ix in target.indexes if ix.name != edit.name]
    inventory.unattached_indexes = [
        ix
        for ix in inventory.unattached_indexes
        if ix.name != edit.name or edit.schema not in (None, ix.table.identity[0])
    ]


def _apply_object_edit(inventory: Inventory, edit: ObjectEdit, offset: int) -> None:
    """Fold one statement's edit into the objects the tree has declared so far.

    A statement naming something the tree never created changes nothing — the
    rule ``_apply_alter`` follows for the same reason: it belongs to a schema
    built elsewhere.
    """
    if edit.object_kind == "index":
        if edit.kind == "drop":
            _drop_index(inventory, edit)
        return
    targets = _targets(inventory, edit, offset)
    if not targets:
        return
    if edit.kind == "drop":
        dropped = {id(obj) for obj in targets}
        inventory.objects = [obj for obj in inventory.objects if id(obj) not in dropped]
        inventory.schemas = [obj for obj in inventory.schemas if id(obj) not in dropped]
        return
    apply = _OBJECT_APPLIERS.get(edit.kind)
    if apply is None:
        return
    for obj in targets:
        apply(obj, edit)


def _comment_target(
    stmt: Any,
) -> tuple[str | None, str, tuple[tuple[str | None, str], ...] | None] | None:
    """``(schema, name, signature key)`` the comment names; key ``None`` = any overload."""
    obj = stmt.object
    node_kind = type(obj).__name__
    if node_kind == "ObjectWithArgs":
        schema, name = split_names(obj.objname)
        if getattr(obj, "args_unspecified", False) or obj.objargs is None:
            return schema, name, None
        return schema, name, tuple(type_key(t) for t in obj.objargs)
    if node_kind == "TypeName":
        schema, name = split_names(obj.names)
        return schema, name, None
    names = [getattr(o, "sval", None) for o in (obj or [])]
    names = [n for n in names if n is not None]
    if not names:
        return None
    return (names[-2] if len(names) >= 2 else None), names[-1], None


def _apply_comment(stmt: Any, inventory: Inventory) -> None:
    """Record what a ``COMMENT ON`` leaves on the objects it names.

    The last statement wins, as it does in PostgreSQL, so a later
    ``IS NULL`` really does undocument the object.
    """
    kinds = _COMMENT_TARGETS.get(_enum_value(stmt.objtype))
    if kinds is None:
        return
    target = _comment_target(stmt)
    if target is None:
        return
    schema, name, signature_key = target
    for obj in inventory.find_all(kinds, schema, name, signature_key):
        obj.comment = getattr(stmt, "comment", None)


def build_inventory(files: Sequence[ParsedFile]) -> Inventory:
    """Collect the objects a tree declares, from each of its files parsed once.

    Every object and column is placed where it is written: in the file whose
    statement wrote it (:attr:`ParsedFile.label`), at the line in that file. A
    column an ``ALTER … ADD COLUMN`` in a later file adds is that file's, not its
    table's. Offsets are the tree's (``base`` plus the offset in the file), so a
    fold that asks what was declared *before* a statement asks it across files.
    """
    inventory = Inventory()
    created: dict[int, SchemaObject] = {}
    named: dict[int, list[SchemaObject]] = {}
    for parsed in files:
        for raw in parsed.statements:
            obj = object_from_statement(parsed.text, raw) or _schema_declaration(parsed.text, raw)
            if obj is not None:
                _place(obj, parsed)
                (inventory.schemas if obj.kind == "schema" else inventory.objects).append(obj)
                created[id(raw)] = obj
                named[id(raw)] = [obj]
            for tview in tviews_from_calls(parsed.text, raw):
                _place(tview, parsed)
                inventory.objects.append(tview)
                named.setdefault(id(raw), []).append(tview)
    for parsed in files:
        for raw in parsed.statements:
            # In statement order, beside the drops and renames: a name a DROP freed is free.
            for obj in named.get(id(raw), ()):
                if not _takes_name(obj, inventory):
                    created.pop(id(raw), None)
            _fold(parsed, raw, created, inventory)
    return inventory


def _place(obj: SchemaObject, parsed: ParsedFile) -> None:
    """Put an object its file's statement created where the tree has it: that file, in order."""
    obj.offset += parsed.base
    obj.file = parsed.label
    obj.columns = [replace(column, file=parsed.label) for column in obj.columns]


def _fold(
    parsed: ParsedFile, raw: Any, created: dict[int, SchemaObject], inventory: Inventory
) -> None:
    """Fold one statement's edit into what the tree has declared."""
    stmt = raw.stmt
    kind = type(stmt).__name__
    if kind == "AlterTableStmt":
        _apply_alter(parsed, stmt, inventory)
    elif kind == "CreateStmt":
        _apply_like(stmt, created.get(id(raw)), inventory)
    elif kind == "IndexStmt":
        _apply_index(parsed, raw, inventory)
    elif kind == "CommentStmt":
        _apply_comment(stmt, inventory)
    else:
        # A drop, a rename or a schema move: not `ALTER TABLE` at all, yet
        # each changes what the tree declares (#301).
        edits = object_edits(stmt)
        offset = parsed.base + statement_offset(parsed.text, raw) if edits else 0
        for edit in edits:
            _apply_object_edit(inventory, edit, offset)


def files_alone(files: Sequence[ParsedFile]) -> tuple[list[SchemaObject], list[SchemaObject]]:
    """Each file's objects and ``CREATE SCHEMA`` declarations, folded within that file alone.

    What a statement wrote before another file edited it — the question
    ``build_001`` (two definitions of one object), ``qual_001`` (a ``CREATE`` that
    names no schema) and ``build_003``/``build_004`` (what a body names, and
    whether it was created first) ask. Read from the statements already parsed:
    nothing is parsed again.
    """
    objects: list[SchemaObject] = []
    schemas: list[SchemaObject] = []
    for parsed in files:
        # Alone, a file starts at its own first character: an offset is the file's.
        alone = build_inventory([replace(parsed, base=0)])
        objects.extend(alone.objects)
        schemas.extend(alone.schemas)
    return objects, schemas


def inherit_columns(inventory: Inventory) -> Inventory:
    """*inventory* with each child table holding the columns PostgreSQL gives it.

    An ``INHERITS`` child and a ``PARTITION OF`` child hold their parents' columns
    for as long as they are children: a column the parent gains later reaches
    them, so they are read from the tree's final state, parents' columns first
    and in order, a column the child writes again merged into the one it
    inherits. An inheritance child gets each column's type, ``NOT NULL`` and
    default — no key, no identity, and none of the parent's constraints (#467);
    a partition is its parent's rows, and gets every column fact.

    The model the differ reads keeps a child's own columns: a migration adds a
    column to the parent and PostgreSQL passes it down, so writing it to the
    child as well would add it twice. This is for the readers that compare with
    what PostgreSQL holds — drift, and the ``tenant`` rules. *inventory* is left
    as it was: a child is replaced by a copy.
    """
    resolved: dict[int, list[SchemaColumn]] = {}

    def columns_of(table: SchemaObject, seen: frozenset[int]) -> list[SchemaColumn]:
        parents = (table.parent,) if table.parent else table.inherits
        if not parents or id(table) in seen:
            return table.columns
        if id(table) not in resolved:
            inherited: dict[str, SchemaColumn] = {}
            for held in parents:
                parent = _held_table(inventory, held)
                for column in columns_of(parent, seen | {id(table)}) if parent else ():
                    inherited.setdefault(column.folded, _inherited(table, column))
            resolved[id(table)] = _merged(table, inherited)
        return resolved[id(table)]

    return Inventory(
        objects=[
            replace(obj, columns=columns_of(obj, frozenset())) if obj.kind == "table" else obj
            for obj in inventory.objects
        ],
        schemas=inventory.schemas,
    )


def _inherited(child: SchemaObject, column: SchemaColumn) -> SchemaColumn:
    """*column* of a parent, as *child* holds it; written where the child's name is."""
    if child.is_partition:
        return replace(column, line=child.line, file=child.file)
    return replace(column, line=child.line, file=child.file, primary_key=False, identity=None)


def _merged(child: SchemaObject, inherited: dict[str, SchemaColumn]) -> list[SchemaColumn]:
    """The inherited columns, each merged with the child's own of that name, then the rest.

    PostgreSQL merges a column the child declares again into the inherited one:
    it keeps the inherited type, is ``NOT NULL`` if either says so, and takes the
    child's default over the parent's.
    """
    own = {column.folded: column for column in child.columns}
    merged = [_merge(column, own.pop(name, None)) for name, column in inherited.items()]
    return [*merged, *own.values()]


def _merge(inherited: SchemaColumn, written: SchemaColumn | None) -> SchemaColumn:
    if written is None:
        return inherited
    return replace(
        inherited,
        name=written.name,
        line=written.line,
        not_null=inherited.not_null or written.not_null,
        default=written.default if written.default is not None else inherited.default,
    )


def _model_ref(obj: SchemaObject) -> Any:
    return ref_for(obj.kind, obj.folded_schema, obj.folded_name)


def _model_table(obj: SchemaObject) -> Table:
    relation = RelationName(obj.folded_schema, obj.folded_name)
    return Table(
        name=obj.folded_name,
        schema=obj.folded_schema,
        columns=tuple(obj.columns),
        constraints=tuple(obj.constraints),
        indexes=tuple(replace(ix, table=relation) for ix in obj.indexes),
        row_security=obj.row_security,
        force_row_security=obj.force_row_security,
    )


def _model_sequence(obj: SchemaObject) -> SequenceModel:
    """Increment defaults to 1, and start to the end the sequence runs from, as PostgreSQL's do.

    Ascending, that is its MINVALUE (1 unless written); descending, its MAXVALUE
    (-1 unless written).
    """
    options = obj.sequence_options
    start, increment = options.get("start"), options.get("increment")
    minimum, maximum = options.get("minvalue"), options.get("maxvalue")
    increment = 1 if increment is None else increment
    if start is None:
        ascending = increment > 0
        end = minimum if ascending else maximum
        start = end if end is not None else (1 if ascending else -1)
    return SequenceModel(
        name=obj.folded_name,
        schema=obj.folded_schema,
        start=start,
        increment=increment,
        min_value=minimum,
        max_value=maximum,
    )


def _model_routine(obj: SchemaObject, routine: Routine) -> Routine:
    return replace(
        routine,
        name=obj.folded_name,
        schema=obj.folded_schema,
        signature=obj.signature or "",
        signature_key=obj.signature_key or (),
    )


def _model_view(obj: SchemaObject, view: View) -> View:
    relation = RelationName(obj.folded_schema, obj.folded_name)
    return replace(
        view,
        name=obj.folded_name,
        schema=obj.folded_schema,
        indexes=tuple(replace(ix, table=relation) for ix in obj.indexes),
    )


def _model_tview(obj: SchemaObject, tview: TView) -> TView:
    """A TVIEW with every index the tree writes on it, as a matview holds its own."""
    relation = RelationName(obj.folded_schema, obj.folded_name)
    return replace(
        tview,
        name=obj.folded_name,
        schema=obj.folded_schema,
        indexes=tuple(replace(ix, table=relation) for ix in obj.indexes),
    )


def kept(group: list[SchemaObject]) -> SchemaObject:
    """The definition of one object a build keeps (``duplicates.wins``)."""
    # Reason: import cycle (duplicates reads SchemaObject from this module)
    from confiture.core.linting.duplicates import wins

    return group[-1] if len(group) > 1 and wins(group) == "last" else group[0]


def schema_model(inventory: Inventory) -> SchemaModel:
    """The schema *inventory* declares, each object under its identity.

    The definition a build keeps is the one the model holds: the last when every
    later one is ``CREATE OR REPLACE``, and otherwise the first — a later
    ``IF NOT EXISTS`` is a no-op and a later plain ``CREATE`` fails the build at
    that statement. ``build_001`` reports the rest.
    """
    tables: dict[Any, Table] = {}
    enum_types: dict[Any, EnumType] = {}
    sequences: dict[Any, SequenceModel] = {}
    routines: dict[ObjectRef, list[Routine]] = {}
    views: dict[ObjectRef, View] = {}
    tviews: dict[ObjectRef, TView] = {}
    for obj in (kept(group) for group in group_definitions(inventory.objects)):
        if obj.kind == "table":
            tables[_model_ref(obj)] = _model_table(obj)
        elif obj.kind == "type" and obj.enum_values is not None:
            enum_types[_model_ref(obj)] = EnumType(
                name=obj.folded_name, schema=obj.folded_schema, values=obj.enum_values
            )
        elif obj.kind == "sequence":
            sequences[_model_ref(obj)] = _model_sequence(obj)
        elif obj.routine is not None:
            routine = _model_routine(obj, obj.routine)
            routines.setdefault(routine_ref(routine), []).append(routine)
        elif obj.view is not None:
            view = _model_view(obj, obj.view)
            views[view_ref(view)] = view
        elif obj.tview is not None:
            tview = _model_tview(obj, obj.tview)
            tviews[tview_ref(tview)] = tview
    return SchemaModel(
        tables=tables,
        enum_types=enum_types,
        sequences=sequences,
        routines={ref: tuple(found) for ref, found in routines.items()},
        views=views,
        tviews=tviews,
    )


def label_for(path: Path, root: Path | None) -> str:
    """How a finding names a file: relative to the project root when it is under it.

    An absolute path in a report is noise a reader has to strip and a diff has
    to ignore, and it differs between the machine that ran the lint and the one
    reading it. A path outside the root keeps its own spelling — being wrong
    about where a file is would be worse than being verbose.
    """
    if root is not None:
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return path.as_posix()


#: What identifies one object: kind, schema, name, and — for a routine — the
#: canonical *names* of its input parameter types. A dict key cannot express a
#: wildcard, so the types' own schemas are left out of it and
#: :func:`group_definitions` decides which entries in a bucket really are one
#: object; see :func:`~confiture.core.type_lattice.types_match`.
ObjectKey = tuple[str, str | None, str, tuple[str, ...] | None]


def signature_bucket(signature: Signature | None) -> tuple[str, ...] | None:
    """The part of a signature every spelling of one routine shares."""
    return None if signature is None else tuple(name for _schema, name in signature)


def object_key(obj: SchemaObject) -> ObjectKey:
    """What makes two ``CREATE`` statements candidates for the same object.

    The folded spelling, so ``app."TbWidget"`` and ``app.tbwidget`` are one
    object; the name *and* the input parameter types for a routine, so two
    overloads are two; and :data:`DEFAULT_SCHEMA` for a statement that names
    none, so ``f()`` and ``public.f()`` are one and ``tenant.f()`` is another.

    Candidates, not certainties: an argument type's schema is not in the key,
    so ``app.f(app.custom_t)`` and ``app.f(other.custom_t)`` share a bucket and
    are separated by :func:`group_definitions`. Group through that function
    rather than through this key.
    """
    return (
        obj.kind,
        (obj.folded_schema or DEFAULT_SCHEMA).lower(),
        obj.folded_name,
        signature_bucket(obj.signature_key),
    )


def group_by_signature[T](
    items: Iterable[T],
    key: Callable[[T], Hashable],
    signature: Callable[[T], Signature | None],
) -> list[list[T]]:
    """Group ``items`` that define one routine, in first-seen order.

    ``key`` buckets what could be the same — it cannot be the whole answer,
    because a dict key cannot express "a missing schema matches any schema" —
    and ``signature`` is then compared within a bucket.

    A definition joins a group only when it matches *every* member. The
    relation is not an equivalence: ``app.f(custom_t)`` matches both
    ``app.f(app.custom_t)`` and ``app.f(other.custom_t)``, which do not match
    each other, so matching one member is not enough. Requiring all of them
    stops the bare spelling chaining the two qualified ones together and
    reporting three definitions of one routine where PostgreSQL has two of one
    and one of another.
    """
    buckets: dict[Hashable, list[list[T]]] = defaultdict(list)
    order: list[list[T]] = []
    for item in items:
        groups = buckets[key(item)]
        item_signature = signature(item)
        for group in groups:
            if all(signatures_match(item_signature, signature(member)) for member in group):
                group.append(item)
                break
        else:
            new_group = [item]
            groups.append(new_group)
            order.append(new_group)
    return order


def group_definitions(objects: Iterable[SchemaObject]) -> list[list[SchemaObject]]:
    """Every definition of one object, grouped, in source order.

    The one answer to "are these the same object": ``build_001`` reports a group
    of more than one, and the rules that report a property of an object once
    keep the first of each group. They must agree, or a duplicate
    would silence a documentation finding it did not cover.
    """
    return group_by_signature(objects, object_key, lambda obj: obj.signature_key)


def distinct(objects: Iterable[SchemaObject]) -> list[SchemaObject]:
    """The first definition of each object, in source order.

    A rule that reports a property of the *object* — it has no primary key, it
    carries no ``COMMENT``, its name is not snake_case — reports it once
    however many times the object is defined. The second definition is
    ``build_001``'s finding and nobody else's: repeating every other rule
    against it would turn one mistake into N identical findings, and put
    identities in a baseline that exist only because of the duplication.

    A rule whose subject is the *statement* rather than the object — which
    schema does this ``CREATE`` land in — reads the objects directly, because
    for it a second definition really is a second thing to answer for.
    """
    return [group[0] for group in group_definitions(objects)]
