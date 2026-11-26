"""Helpers shared by the AST walkers that read DDL, and what a statement means for a schema.

The replica classifier (``core/replica/classifier.py``) and the change-set
walker (``core/change_set/walker.py``) feed two verdicts — replica
forward-compatibility and risk tier — from the same pglast nodes. What
"nullable", "has a default" and "the type as written" mean must be one
definition, so it lives here.

So does the other half: what a statement *does to the schema a DDL tree
declares*. A build-from-DDL tree is folded by more than one reader — the lint
inventory, whose schema model the differ reads, and ``core/ddl_objects.py`` —
and none of them decides for itself which statements change what a tree
declares. :func:`column_edit` answers for the ``ALTER TABLE`` subcommands and
:func:`object_edits` for the statement kinds that are not ``ALTER TABLE`` at
all, both in no reader's vocabulary. The tables beside them say which of
pglast's members are answered for and, for the rest, why not — because a member
nobody considered looks exactly like one that was decided (#288, #301).
"""

import copy
import json
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypedDict

import pglast
import pglast.parser
from pglast import ast as _pg_ast
from pglast.stream import RawStream
from pglast.visitors import Visitor

from confiture.core._pglast_enums import member as _pg_member
from confiture.core.schema_identity import DEFAULT_SCHEMA, identifier_identity, quote_identifier
from confiture.core.schema_model import (
    TVIEW_PREFIX,
    TVIEWS_SCHEMA,
    Column,
    Constraint,
    DefaultKind,
    Deferral,
    FunctionRead,
    GeneratedKind,
    IdentityKind,
    Index,
    RelationName,
    TView,
    UncascadedTable,
    Volatility,
)
from confiture.core.sql_lexer import name_parts as written_name_parts
from confiture.core.type_lattice import canonical_type, parse_type, signature_from_type_names

_CONSTR_NOTNULL = _pg_member("ConstrType", "CONSTR_NOTNULL")
_CONSTR_DEFAULT = _pg_member("ConstrType", "CONSTR_DEFAULT")

_AT_ADD_CONSTRAINT = _pg_member("AlterTableType", "AT_AddConstraint")
_AT_DROP_CONSTRAINT = _pg_member("AlterTableType", "AT_DropConstraint")
_AT_VALIDATE_CONSTRAINT = _pg_member("AlterTableType", "AT_ValidateConstraint")
_CONSTR_PRIMARY = _pg_member("ConstrType", "CONSTR_PRIMARY")

_LIKE_DEFAULTS = _pg_member("TableLikeOption", "CREATE_TABLE_LIKE_DEFAULTS")
_LIKE_IDENTITY = _pg_member("TableLikeOption", "CREATE_TABLE_LIKE_IDENTITY")
_LIKE_GENERATED = _pg_member("TableLikeOption", "CREATE_TABLE_LIKE_GENERATED")

#: The two ``SET search_path`` forms that pin it: ``= value`` and ``FROM CURRENT``.
#: ``TO DEFAULT`` and ``RESET`` leave the caller's path in force.
_SEARCH_PATH_PINS = frozenset(
    {
        _pg_member("VariableSetKind", "VAR_SET_VALUE"),
        _pg_member("VariableSetKind", "VAR_SET_CURRENT"),
    }
)


def walk_nodes(node: Any) -> Iterator[Any]:
    """Every parse node under ``node``, itself included, in source order.

    pglast nodes carry their children in ``__slots__``, singly or in a tuple,
    so "walk the tree" is the same three lines wherever it is needed. It lives
    here so the DDL walkers do not each write it for themselves.
    """
    if isinstance(node, list | tuple):
        for item in node:
            yield from walk_nodes(item)
        return
    if not isinstance(node, _pg_ast.Node):
        return
    yield node
    for slot in node.__slots__:
        child = getattr(node, slot, None)
        if child is not None and not isinstance(child, str | int | float | bool | bytes):
            yield from walk_nodes(child)


@dataclass(frozen=True)
class ColumnEdit:
    """What one ``AlterTableCmd`` does to a table's columns, in no reader's vocabulary.

    A build-from-DDL tree may append an ``ALTER TABLE`` rather than edit the
    ``CREATE TABLE``, so what a database ends up with is the two together — and
    every reader of the tree has to see it. What they share is this *decision*,
    in no reader's vocabulary: the lint inventory (``core/linting/inventory.py``)
    applies it to its own types, and the differ (``core/differ.py``) reads the
    model the inventory builds.

    ``kind`` is the decision. ``column`` names the target for every kind but
    ``add``, where the name is inside ``coldef`` — ``AT_AlterColumnType`` puts it
    on ``cmd.name`` and leaves the ``ColumnDef`` anonymous, and
    ``AT_AddColumn`` does the opposite. ``default`` carries the expression of a
    ``SET DEFAULT``.

    ``ADD COLUMN IF NOT EXISTS`` is the same edit as ``ADD COLUMN``:
    ``cmd.missing_ok`` is deliberately not carried, because an expected schema
    records what a column *is*, not whether the tree guarded its creation. The
    day something needs to tell them apart, this is the docstring that was
    wrong.

    A cmd this module does not model yields ``None`` — never a silently-empty
    edit, which is how a renumbered enum member would disappear (#192).
    """

    kind: Literal[
        "add",
        "drop",
        "retype",
        "set_not_null",
        "drop_not_null",
        "set_default",
        "drop_default",
    ]
    column: str | None = None
    coldef: Any | None = None
    default: Any | None = None


def _is_column_def(definition: Any) -> bool:
    return definition is not None and type(definition).__name__ == "ColumnDef"


def _added_column(cmd: Any) -> ColumnEdit | None:
    definition = getattr(cmd, "def_", None)
    return ColumnEdit("add", coldef=definition) if _is_column_def(definition) else None


def _dropped_column(cmd: Any) -> ColumnEdit | None:
    name = getattr(cmd, "name", None)
    return ColumnEdit("drop", column=str(name)) if name else None


def _retyped_column(cmd: Any) -> ColumnEdit | None:
    definition = getattr(cmd, "def_", None)
    name = getattr(cmd, "name", None)
    if not name or not _is_column_def(definition):
        return None
    return ColumnEdit("retype", column=str(name), coldef=definition)


def _set_not_null(cmd: Any) -> ColumnEdit | None:
    name = getattr(cmd, "name", None)
    return ColumnEdit("set_not_null", column=str(name)) if name else None


def _drop_not_null(cmd: Any) -> ColumnEdit | None:
    name = getattr(cmd, "name", None)
    return ColumnEdit("drop_not_null", column=str(name)) if name else None


def _column_default(cmd: Any) -> ColumnEdit | None:
    """``SET DEFAULT`` and ``DROP DEFAULT``, which are one ``AlterTableType`` member.

    They are told apart by ``cmd.def_``, not by a second member. Reading the
    member alone turns a ``DROP DEFAULT`` into a ``SET DEFAULT None`` — right by
    accident today, and wrong the moment anything distinguishes "no default"
    from "default removed".
    """
    name = getattr(cmd, "name", None)
    if not name:
        return None
    expression = getattr(cmd, "def_", None)
    if expression is None:
        return ColumnEdit("drop_default", column=str(name))
    return ColumnEdit("set_default", column=str(name), default=expression)


#: ``AlterTableType`` member name -> how to read one cmd of that subtype. A table
#: rather than an ``elif`` chain so that adding a subtype is a row, and keyed by
#: *name* so that :data:`FOLDED` and the ordinal dispatch cannot disagree about
#: which subtypes are folded.
_COLUMN_EDITS_BY_NAME: dict[str, Callable[[Any], ColumnEdit | None]] = {
    "AT_AddColumn": _added_column,
    "AT_DropColumn": _dropped_column,
    "AT_AlterColumnType": _retyped_column,
    "AT_SetNotNull": _set_not_null,
    "AT_DropNotNull": _drop_not_null,
    "AT_ColumnDefault": _column_default,
}

#: The subtypes an expected schema is built from. Read by
#: ``tests/unit/test_alter_subtypes_are_exhaustive.py``, which requires every
#: member of pglast's own enum to be here, in :data:`MODELLED_ELSEWHERE`, or in
#: :data:`NOT_AN_EXPECTED_SCHEMA_FACT` with a reason.
FOLDED: frozenset[str] = frozenset(_COLUMN_EDITS_BY_NAME)

_COLUMN_EDITS: dict[int, Callable[[Any], ColumnEdit | None]] = {
    _pg_member("AlterTableType", name): build for name, build in _COLUMN_EDITS_BY_NAME.items()
}


def column_edit(cmd: Any) -> ColumnEdit | None:
    """What ``cmd`` does to a table's columns, or ``None`` for a subtype not modelled.

    Which subtypes those are, and why each of the other ~60 is not one, is
    :data:`FOLDED` / :data:`MODELLED_ELSEWHERE` / :data:`NOT_AN_EXPECTED_SCHEMA_FACT`
    below — enumerated against pglast's own enum by
    ``tests/unit/test_alter_subtypes_are_exhaustive.py``.
    """
    build = _COLUMN_EDITS.get(enum_int(getattr(cmd, "subtype", None)))
    return build(cmd) if build is not None else None


class TViewOptions(TypedDict, total=False):
    """pg_tviews' ``options`` keys a tree can pin; a key it does not pin is absent.

    ``other_options`` holds every other key the call passes, as written: the keys
    the model does not compare, and a modelled key whose value it could not read.
    """

    logged: bool
    fillfactor: int
    uncascaded_policy: str
    time_refresh: str
    function_reads: tuple[FunctionRead, ...]
    uncascaded_tables: tuple[UncascadedTable, ...]
    other_options: dict[str, Any]


def tview_of(name: str, definition: str | None, options: TViewOptions) -> TView:
    """The TVIEW *name* whose query is *definition*, pinning what *options* pins."""
    return TView(
        name=name,
        definition=definition,
        logged=options.get("logged"),
        fillfactor=options.get("fillfactor"),
        uncascaded_policy=options.get("uncascaded_policy"),
        time_refresh=options.get("time_refresh"),
        function_reads=options.get("function_reads"),
        uncascaded_tables=options.get("uncascaded_tables"),
        other_options=options.get("other_options", {}),
    )


def tview_options(stmt: Any) -> TViewOptions:
    """The storage a TVIEW's ``CREATE TABLE … AS`` pins, as pg_tviews' ``options`` keys.

    ``UNLOGGED`` is ``logged: false`` and ``WITH (fillfactor = n)`` is ``fillfactor``,
    as pg_tviews reads the statement. A key the statement does not say is absent:
    pg_tviews then applies its own default on create and keeps the current value
    on replace, which is what the author who wrote nothing asked for.
    """
    into = getattr(stmt, "into", None)
    rel = getattr(into, "rel", None)
    options: TViewOptions = {}
    if getattr(rel, "relpersistence", "p") == "u":
        options["logged"] = False
    options.update(_fillfactor_set(getattr(into, "options", None)))
    return options


#: PostgreSQL's fillfactor for a table whose ``reloptions`` set none, which is what
#: pg_tviews' registry reports after ``RESET (fillfactor)``.
_RESET_FILLFACTOR = 100


def storage_pinned(cmd: Any) -> TViewOptions:
    """The storage an ``ALTER TABLE`` subcommand pins, as pg_tviews' ``options`` keys.

    ``SET LOGGED`` / ``SET UNLOGGED`` pin ``logged``, ``SET (fillfactor = n)`` pins
    ``fillfactor`` and ``RESET (fillfactor)`` pins PostgreSQL's 100, as pg_tviews'
    registry reads the table back. On a TVIEW this is the pin the ``CREATE`` writes
    (:func:`tview_options`); a plain table's storage is no fact an expected schema
    holds. A subcommand that pins neither is ``{}``.
    """
    subtype = enum_int(getattr(cmd, "subtype", None))
    if subtype == enum_int(_pg_member("AlterTableType", "AT_SetLogged")):
        return {"logged": True}
    if subtype == enum_int(_pg_member("AlterTableType", "AT_SetUnLogged")):
        return {"logged": False}
    if subtype == enum_int(_pg_member("AlterTableType", "AT_SetRelOptions")):
        return _fillfactor_set(getattr(cmd, "def_", None))
    if subtype == enum_int(_pg_member("AlterTableType", "AT_ResetRelOptions")) and any(
        option.defname == "fillfactor" for option in getattr(cmd, "def_", None) or ()
    ):
        return {"fillfactor": _RESET_FILLFACTOR}
    return {}


def _fillfactor_set(options: Any) -> TViewOptions:
    """``fillfactor`` from a ``WITH (…)`` or ``SET (…)`` list, written ``70`` or ``'70'``."""
    pinned: TViewOptions = {}
    for option in options or ():
        arg = getattr(option, "arg", None)
        value = getattr(arg, "ival", None)
        text = getattr(arg, "sval", None)
        if isinstance(text, str) and text.isdigit():
            value = int(text)
        if option.defname == "fillfactor" and isinstance(value, int):
            pinned["fillfactor"] = value
    return pinned


#: pg_tviews' functions that register or drop a TVIEW, each naming it by its first
#: argument, and what each does: ``create_or_replace`` may create, replace or rebuild.
#: An aggregate TVIEW is a create whose options hold ``group_keys`` (read contract 2).
TVIEW_FUNCTIONS: dict[str, Literal["create", "create_or_replace", "drop"]] = {
    "pg_tviews_create_or_replace": "create_or_replace",
    "pg_tviews_create": "create",
    "pg_tviews_drop": "drop",
}


@dataclass(frozen=True)
class TViewCall:
    """One call to a :data:`TVIEW_FUNCTIONS` function, and the TVIEW it names.

    ``name`` is the ``tv_*`` relation, from ``tv_post``, ``post`` or ``app.tv_post``
    alike; ``None`` when the argument is not a constant this reader can name.
    ``query`` is the definition a create passes, rendered as :func:`rendered_query`
    renders it, and ``options`` the keys it pins; ``None`` and ``{}`` when it passes
    no constant, and for a drop. ``written`` is the query as the constant writes it
    and ``written_at`` where that constant starts in the statement's text, so a
    reader of :func:`tview_query_tree` can place a node on its line.
    """

    action: Literal["create", "create_or_replace", "drop"]
    schema: str | None
    name: str | None
    query: str | None = None
    options: TViewOptions = field(default_factory=TViewOptions)
    written: str | None = None
    written_at: int | None = None


#: Each argument a call's reader reads: its parameter names, and its position.
#: A create takes ``options`` third; a drop takes none.
_TVIEW_ARGUMENTS: dict[str, tuple[frozenset[str], int | None]] = {
    "name": (frozenset({"tview"}), 0),
    "query": (frozenset({"query"}), 1),
    "options": (frozenset({"options"}), None),
}


def tview_calls(stmt: Any) -> list[TViewCall]:
    """The pg_tviews calls a ``SELECT`` makes, in source order; ``[]`` for any other statement.

    A call is pg_tviews' when its function is in :data:`TVIEW_FUNCTIONS` and is
    qualified by ``tviews`` or not at all (``tviews`` on ``search_path``).
    """
    if type(stmt).__name__ != "SelectStmt":
        return []
    calls = []
    for node in walk_nodes(stmt):
        if type(node).__name__ != "FuncCall":
            continue
        function = [getattr(part, "sval", None) for part in node.funcname]
        action = TVIEW_FUNCTIONS.get(str(function[-1]))
        if action is None or function[:-1] not in ([], [TVIEWS_SCHEMA]):
            continue
        arguments = _tview_arguments(node, action)
        schema, name = _tview_named(arguments.get("name"))
        if action == "drop":
            calls.append(TViewCall(action, schema, name))
            continue
        query = _constant_text(arguments.get("query"))
        calls.append(
            TViewCall(
                action,
                schema,
                name,
                None if query is None else rendered_query(query),
                _options_passed(arguments.get("options")),
                query,
                getattr(arguments.get("query"), "location", None),
            )
        )
    return calls


def _tview_arguments(node: Any, action: str) -> dict[str, Any]:
    """The call's arguments by the role :data:`_TVIEW_ARGUMENTS` gives them."""
    positions = {role: at for role, (_names, at) in _TVIEW_ARGUMENTS.items() if at is not None}
    if action != "drop":
        positions["options"] = 2
    found: dict[str, Any] = {}
    for at, arg in enumerate(node.args or ()):
        if type(arg).__name__ == "NamedArgExpr":
            role = next(
                (r for r, (names, _) in _TVIEW_ARGUMENTS.items() if arg.name in names), None
            )
            if role is not None:
                found[role] = arg.arg
            continue
        role = next((r for r, position in positions.items() if position == at), None)
        if role is not None:
            found[role] = arg
    return found


def constant_text(arg: Any) -> str | None:
    """The text of a string constant, cast or not; ``None`` for anything else."""
    return _constant_text(arg)


def _constant_text(arg: Any) -> str | None:
    """The text of a string constant, cast or not; ``None`` for anything else."""
    while type(arg).__name__ == "TypeCast":
        arg = arg.arg
    value = getattr(getattr(arg, "val", None), "sval", None)
    return value if isinstance(value, str) else None


def _passed(arg: Any) -> dict[str, Any]:
    """A constant ``options`` argument as the object it writes; ``{}`` for anything else."""
    text = _constant_text(arg)
    try:
        passed = json.loads(text) if text is not None else None
    except json.JSONDecodeError:
        passed = None
    return passed if isinstance(passed, dict) else {}


def _options_passed(arg: Any) -> TViewOptions:
    """The keys a constant ``options`` object pins, as :func:`tview_options` reads a CTAS."""
    passed = _passed(arg)
    options = TViewOptions()
    if not passed:
        return options
    if isinstance(logged := passed.get("logged"), bool):
        options["logged"] = logged
    fillfactor = passed.get("fillfactor")
    if isinstance(fillfactor, int) and not isinstance(fillfactor, bool):
        options["fillfactor"] = fillfactor
    # Kept as written, a value pg_tviews refuses included: the generated call then
    # fails where pg_tviews names the values it accepts.
    if isinstance(policy := passed.get("uncascaded_policy"), str):
        options["uncascaded_policy"] = policy
    if isinstance(time_refresh := passed.get("time_refresh"), str):
        options["time_refresh"] = time_refresh
    reads = passed.get("function_reads")
    if isinstance(reads, dict) and all(
        isinstance(tables, list) and all(isinstance(t, str) for t in tables)
        for tables in reads.values()
    ):
        options["function_reads"] = function_reads(reads)
    tables = passed.get("uncascaded_tables")
    if isinstance(tables, dict) and all(isinstance(p, str) for p in tables.values()):
        options["uncascaded_tables"] = uncascaded_tables(tables)
    if other := {key: value for key, value in passed.items() if key not in options}:
        options["other_options"] = other
    return options


def uncascaded_tables(declared: dict[str, str]) -> tuple[UncascadedTable, ...]:
    """An ``uncascaded_tables`` object as :class:`TView` holds it: sorted by table."""
    return tuple(UncascadedTable(table, policy) for table, policy in sorted(declared.items()))


def function_reads(declared: dict[str, list[str]]) -> tuple[FunctionRead, ...]:
    """A ``function_reads`` object as :class:`TView` holds it: functions and tables sorted.

    pg_tviews keeps each function once and each of its tables once, in an order
    of its own; the model's is the spelling's.
    """
    return tuple(
        FunctionRead(function, tuple(sorted(set(tables))))
        for function, tables in sorted(declared.items())
    )


def tview_read_identities(tview: TView) -> TView:
    """*tview* with each ``function_reads`` entry spelled as its identity.

    The tree spells a function and a table as its author wrote them; the registry
    qualifies the function, writes its argument types as ``format_type`` does, and
    leaves a table on the read path bare. A function is folded as PostgreSQL's
    parser reads ``DROP FUNCTION <key>`` (its argument types canonical, its schema
    :data:`DEFAULT_SCHEMA` where none is written) and a table as a qualified name,
    so the two compare as the same declaration. A key or table that is no name is
    kept as written: pg_tviews refuses it, and its spelling is all there is. Each
    ``uncascaded_tables`` entry's table is folded the same way.
    """
    if tview.function_reads:
        folded: dict[str, list[str]] = {}
        for read in tview.function_reads:
            tables = folded.setdefault(_function_identity(read.function), [])
            tables.extend(_table_identity(table) for table in read.tables)
        tview = replace(tview, function_reads=function_reads(folded))
    if tview.uncascaded_tables:
        tview = replace(
            tview,
            uncascaded_tables=uncascaded_tables(
                {_table_identity(e.table): e.policy for e in tview.uncascaded_tables}
            ),
        )
    return tview


def uncascaded_policy_for(tview: TView, table: RelationName) -> str | None:
    """The ``uncascaded_policy`` a write to *table* meets: its own entry's, else the TVIEW's.

    An entry names its table as written, so it is compared by identity, a bare
    name being on the read path; ``None`` where neither is pinned (pg_tviews'
    default, ``error``).
    """
    for entry in tview.uncascaded_tables or ():
        if _table_parts(entry.table) == table.identity:
            return entry.policy
    return tview.uncascaded_policy


def _function_identity(key: str) -> str:
    try:
        parsed = pglast.parse_sql(f"DROP FUNCTION {key}")
    except pglast.parser.ParseError:
        return key  # not a signature: compared as written, as pg_tviews refuses it
    objects = getattr(parsed[0].stmt, "objects", None) if len(parsed) == 1 else None
    if objects is None or len(objects) != 1:
        return key
    (routine,) = objects
    if routine.args_unspecified:
        return key
    *schema, name = (str(part.sval) for part in routine.objname)  # folded by the parser
    arguments = signature_from_type_names(type_name(arg) or "" for arg in routine.objargs or ())
    spelled = ", ".join(f"{s}.{t}" if s else t for s, t in arguments)
    return f"{(schema or [DEFAULT_SCHEMA])[-1]}.{name}({spelled})"


def _table_identity(written: str) -> str:
    found = _table_parts(written)
    return written if found is None else f"{found[0]}.{found[1]}"


def _table_parts(written: str) -> tuple[str, str] | None:
    """A table name as written, as ``(schema, name)``; a bare one is on the read path."""
    parts = written_name_parts(written)
    if not parts:
        return None
    *schema, name = (identifier_identity(part) for part in parts[-2:])
    return (schema or [DEFAULT_SCHEMA])[0], name


def tview_query_tree(text: str) -> Any:
    """A TVIEW's query as written, parsed: the one parse of it, for every reader of its tree.

    Locations index into *text*. Raises ``pglast.parser.ParseError`` for text the
    parser refuses (or ``IndexError`` for text holding no statement): the caller
    says what an unread query means to it.
    """
    return pglast.parse_sql(text)[0].stmt


def query_outputs(query: Any, aliases: list[str] | None = None) -> tuple[str, ...] | None:
    """The names of the columns *query* (a parsed ``SELECT``) outputs, in order.

    The names PostgreSQL gives them: *aliases* (a view's column list) first, then
    each target's alias, or :func:`figure_colname`'s name for it. ``None`` where one
    cannot be read: a ``*``, an expression PostgreSQL would call ``?column?``, a
    ``VALUES`` list.
    """
    while query.larg is not None:
        query = query.larg
    if not query.targetList:
        return None
    names = [_output_name(target) for target in query.targetList]
    names[: len(aliases or ())] = aliases or []
    named = tuple(name for name in names if name is not None)
    return named if len(named) == len(names) else None


def _output_name(target: Any) -> str | None:
    """A target's output column name; ``None`` for a ``*`` or a ``?column?``."""
    if target.name:
        return target.name
    if _is_star(target.val):
        return None
    name = figure_colname(target.val)
    return None if name == UNNAMED_COLUMN else name


def named_query(query: Any, names: Sequence[str], alias: str) -> str:
    """*query* (a parsed ``SELECT``) rendered with a view's column list written into it.

    ``CREATE VIEW v (x, y) AS SELECT id, label …`` outputs ``x`` and ``y``, and
    ``pg_get_viewdef`` writes the list into the query (``SELECT id AS x, label AS y``),
    so a tree's definition holds it the same way. Where a renamed position is a
    ``*`` — or the query is a ``VALUES`` list — the names go on the query as a whole
    instead: ``SELECT * FROM (…) AS alias (x, y)``. *query* is not changed.
    """
    if not names:
        return RawStream()(query)
    renamed = copy.deepcopy(query)
    first = renamed
    while first.larg is not None:
        first = first.larg
    targets = list(first.targetList or ())[: len(names)]
    if len(targets) == len(names) and not any(_is_star(target.val) for target in targets):
        for target, name in zip(targets, names, strict=True):
            target.name = name
        return RawStream()(renamed)
    columns = ", ".join(quote_identifier(name) for name in names)
    return f"SELECT * FROM ({RawStream()(query)}) AS {quote_identifier(alias)} ({columns})"


def _is_star(node: Any) -> bool:
    return type(node).__name__ == "ColumnRef" and type(node.fields[-1]).__name__ == "A_Star"


#: The name PostgreSQL gives an output column no rule names.
UNNAMED_COLUMN = "?column?"

#: How a sub-select's first output is named, for a scalar sub-select in a target list.
SubqueryName = Callable[[Any], str | None]

#: Expressions PostgreSQL names by their kind alone, a name a cast around them keeps.
_NAMED_BY_KIND: dict[str, str] = {
    "GroupingFunc": "grouping",
    "MergeSupportFunc": "merge_action",
    "A_ArrayExpr": "array",
    "RowExpr": "row",
    "CoalesceExpr": "coalesce",
    "XmlSerialize": "xmlserialize",
    "JsonParseExpr": "json",
    "JsonScalarExpr": "json_scalar",
    "JsonSerializeExpr": "json_serialize",
    "JsonObjectConstructor": "json_object",
    "JsonArrayConstructor": "json_array",
    "JsonArrayQueryConstructor": "json_array",
    "JsonObjectAgg": "json_objectagg",
    "JsonArrayAgg": "json_arrayagg",
}


def _operator_names(enum: str, prefix: str, members: tuple[str, ...]) -> dict[int, str]:
    """Each member of *enum*, resolved by name, to its name as a column: ``SVFOP_USER`` → ``user``."""
    return {
        _pg_member(enum, member): member.removeprefix(prefix).removesuffix("_N").lower()
        for member in members
    }


#: Expressions PostgreSQL names by an operator they carry: the field, and each name.
_NAMED_BY_OPERATOR: dict[str, tuple[str, dict[int, str]]] = {
    "A_Expr": ("kind", _operator_names("A_Expr_Kind", "AEXPR_", ("AEXPR_NULLIF",))),
    "MinMaxExpr": ("op", _operator_names("MinMaxOp", "IS_", ("IS_GREATEST", "IS_LEAST"))),
    "SubLink": (
        "subLinkType",
        {
            _pg_member("SubLinkType", "EXISTS_SUBLINK"): "exists",
            _pg_member("SubLinkType", "ARRAY_SUBLINK"): "array",
        },
    ),
    "SQLValueFunction": (
        "op",
        _operator_names(
            "SQLValueFunctionOp",
            "SVFOP_",
            (
                "SVFOP_CURRENT_DATE",
                "SVFOP_CURRENT_TIME",
                "SVFOP_CURRENT_TIME_N",
                "SVFOP_CURRENT_TIMESTAMP",
                "SVFOP_CURRENT_TIMESTAMP_N",
                "SVFOP_LOCALTIME",
                "SVFOP_LOCALTIME_N",
                "SVFOP_LOCALTIMESTAMP",
                "SVFOP_LOCALTIMESTAMP_N",
                "SVFOP_CURRENT_ROLE",
                "SVFOP_CURRENT_USER",
                "SVFOP_USER",
                "SVFOP_SESSION_USER",
                "SVFOP_CURRENT_CATALOG",
                "SVFOP_CURRENT_SCHEMA",
            ),
        ),
    ),
    "XmlExpr": (
        "op",
        _operator_names(
            "XmlExprOp",
            "IS_",
            (
                "IS_XMLCONCAT",
                "IS_XMLELEMENT",
                "IS_XMLFOREST",
                "IS_XMLPARSE",
                "IS_XMLPI",
                "IS_XMLROOT",
                "IS_XMLSERIALIZE",
            ),
        ),
    ),
    "JsonFuncExpr": (
        "op",
        {
            _pg_member("JsonExprOp", "JSON_EXISTS_OP"): "json_exists",
            _pg_member("JsonExprOp", "JSON_QUERY_OP"): "json_query",
            _pg_member("JsonExprOp", "JSON_VALUE_OP"): "json_value",
        },
    ),
}

_EXPR_SUBLINK = _pg_member("SubLinkType", "EXPR_SUBLINK")


def figure_colname(node: Any, subquery_name: SubqueryName | None = None) -> str | None:
    """The name PostgreSQL gives an unaliased output expression: its ``FigureColname``.

    A column reference's last field, a call's function name, a cast's inner name —
    or, when that is weak, the type it casts to — a ``CASE``'s ``ELSE``, else
    ``case`` (weak: a cast's type replaces it); ``ARRAY``, ``ROW``, ``COALESCE``,
    ``GREATEST``/``LEAST``, ``NULLIF``, ``EXISTS``, the SQL value functions, the
    XML and JSON constructors by name; a scalar sub-select its first output's name,
    which *subquery_name* answers (without it, or when it answers ``None``, that
    name is unknown: ``None``).
    Anything else is :data:`UNNAMED_COLUMN`.
    """
    name, strength = _figured(node, subquery_name)
    return name if strength else UNNAMED_COLUMN


def _figured(node: Any, subquery_name: SubqueryName | None) -> tuple[str | None, int]:
    """PostgreSQL's ``FigureColnameInternal``: a name and its strength, 0 for none."""
    kind = type(node).__name__
    if kind in _NAMED_BY_KIND:
        return _NAMED_BY_KIND[kind], 2
    if kind in _NAMED_BY_OPERATOR:
        return _named_by_operator(node, kind, subquery_name)
    figure = _FIGURED_BY_NODE.get(kind)
    return figure(node, subquery_name) if figure is not None else (None, 0)


def _named_by_operator(
    node: Any, kind: str, subquery_name: SubqueryName | None
) -> tuple[str | None, int]:
    field_name, names = _NAMED_BY_OPERATOR[kind]
    operator = int(getattr(node, field_name))
    if operator in names:
        return names[operator], 2
    if kind == "SubLink" and operator == _EXPR_SUBLINK:
        return (subquery_name(node.subselect) if subquery_name else None), 2
    return None, 0


def _field_named(node: Any, subquery_name: SubqueryName | None) -> tuple[str | None, int]:
    """A column reference or a field selection: its last named field."""
    indirection = type(node).__name__ == "A_Indirection"
    fields = node.indirection if indirection else node.fields
    strings = [f.sval for f in fields if type(f).__name__ == "String"]
    if strings:
        return strings[-1], 2
    return _figured(node.arg, subquery_name) if indirection else (None, 0)


def _cast_named(node: Any, subquery_name: SubqueryName | None) -> tuple[str | None, int]:
    """A cast keeps a firm inner name, and names a weak one by its type."""
    name, strength = _figured(node.arg, subquery_name)
    return (node.typeName.names[-1].sval, 1) if strength <= 1 else (name, strength)


def _case_named(node: Any, subquery_name: SubqueryName | None) -> tuple[str | None, int]:
    """A ``CASE`` keeps its ``ELSE``'s firm name; else it is ``case``."""
    name, strength = _figured(node.defresult, subquery_name)
    return (name, strength) if strength > 1 else ("case", 1)


_FIGURED_BY_NODE: dict[str, Callable[[Any, SubqueryName | None], tuple[str | None, int]]] = {
    "ColumnRef": _field_named,
    "A_Indirection": _field_named,
    "FuncCall": lambda node, _: (node.funcname[-1].sval, 2),
    "CollateClause": lambda node, subquery_name: _figured(node.arg, subquery_name),
    "TypeCast": _cast_named,
    "CaseExpr": _case_named,
}


def rendered_query(text: str) -> str:
    """A TVIEW's query as confiture holds it: *text* parsed and rendered.

    The one rendering for the tree's ``CREATE TABLE … AS``, a ``pg_tviews_create_or_replace()``
    call's query and the registry's ``query``, so two spellings of one query are one
    definition. Text the parser refuses is kept as written.
    """
    try:
        return RawStream()(tview_query_tree(text))
    except pglast.parser.ParseError, IndexError:
        return text


def _tview_named(arg: Any) -> tuple[str | None, str | None]:
    written = _constant_text(arg)
    parts = None if written is None else written_name_parts(written)
    if not parts or len(parts) > 2:  # noqa: PLR2004 — schema and name
        return None, None
    *schema, name = [identifier_identity(part) for part in parts]
    if not name.startswith(TVIEW_PREFIX):
        name = TVIEW_PREFIX + name
    return (schema[0] if schema else None), name


#: ``AlterTableType`` members an expected schema is built from some *other* way,
#: with where.
MODELLED_ELSEWHERE: dict[str, str] = {
    "AT_AddConstraint": (
        "`added_constraint` hands the node to `read_constraint`, and the inventory "
        "records it on the table the model is built from. A table-level constraint is "
        "the table's fact, not a column's"
    ),
    "AT_DropConstraint": (
        "`dropped_constraint` names the constraint, and the inventory removes the one "
        "the tree named so, in statement order (#624). A constraint the tree left "
        "unnamed is identified by what it says, so no name drops it"
    ),
    "AT_SetLogged": (
        "`storage_pinned` reads it into a TVIEW's pinned `logged` option, which drift, "
        "generation and the lint's `tview_002` read; a plain table's persistence is not modelled"
    ),
    "AT_SetUnLogged": (
        "`storage_pinned` reads it into a TVIEW's pinned `logged` option, which drift, "
        "generation and the lint's `tview_002` read; a plain table's persistence is not modelled"
    ),
    "AT_SetRelOptions": (
        "`storage_pinned` reads `fillfactor` into a TVIEW's pinned option, which drift and "
        "generation read; a plain table's storage options are not modelled"
    ),
    "AT_ResetRelOptions": (
        "`storage_pinned` reads `RESET (fillfactor)` into a TVIEW's pinned option (100, as "
        "pg_tviews' registry reads it back); a plain table's storage options are not modelled"
    ),
    "AT_ValidateConstraint": (
        "`validated_constraint` names the constraint, and the inventory validates a "
        "NOT NULL the tree added `NOT VALID` under that name (PostgreSQL 18); a CHECK's "
        "or a foreign key's validity is not modelled, so validating one changes nothing"
    ),
    "AT_ChangeOwner": (
        "ownership is its own expectation and its own drift type (`wrong_owner`), "
        "read from the live catalogue rather than folded out of DDL"
    ),
    "AT_EnableRowSecurity": (
        "`row_security_edit` reads it, and the inventory sets the table's "
        "`row_security` / `force_row_security`, in statement order"
    ),
    "AT_DisableRowSecurity": (
        "`row_security_edit` reads it, and the inventory sets the table's "
        "`row_security` / `force_row_security`, in statement order"
    ),
    "AT_ForceRowSecurity": (
        "`row_security_edit` reads it, and the inventory sets the table's "
        "`row_security` / `force_row_security`, in statement order"
    ),
    "AT_NoForceRowSecurity": (
        "`row_security_edit` reads it, and the inventory sets the table's "
        "`row_security` / `force_row_security`, in statement order"
    ),
}

#: Every other member, grouped by the reason an expected schema does not model
#: the fact it changes. Each reason is written once; every member name appears.
_NOT_A_FACT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "the parser produces it only for its own rewriting and for `pg_dump` output; "
        "no authored `ALTER TABLE` yields one — `ADD CONSTRAINT … UNIQUE USING INDEX` "
        "is an `AT_AddConstraint`, measured — so a DDL tree never carries it",
        (
            "AT_AddColumnToView",
            "AT_CookedColumnDefault",
            "AT_AddIndex",
            "AT_ReAddIndex",
            "AT_AddIndexConstraint",
            "AT_ReAddConstraint",
            "AT_ReAddDomainConstraint",
            "AT_ReAddComment",
            "AT_ReAddStatistics",
        ),
    ),
    (
        "`ALTER CONSTRAINT` changes a foreign key's deferrability, which the model holds "
        "(`Constraint.deferrable`) but this fold does not yet read: a tree that writes it "
        "compares with the deferrability its `ADD` gave the key",
        ("AT_AlterConstraint",),
    ),
    (
        "the model reads a generated column's expression where `CREATE TABLE` or "
        "`ADD COLUMN` declares it, but nothing compares it against a live database "
        "yet — PostgreSQL keeps it in `attgenerated`, not as a *default* — so an "
        "`ALTER` that sets or drops it changes nothing anything asks for",
        ("AT_SetExpression", "AT_DropExpression"),
    ),
    (
        "an identity is not a default: measured on PostgreSQL 18.4, an identity column "
        "has `attidentity` set, **no** `pg_attrdef` row and a NULL "
        "`information_schema.column_default`, where a `serial` has `nextval(…)`. The "
        "model reads an identity where `CREATE TABLE` or `ADD COLUMN` declares it; "
        "nothing compares it against a live database yet, so the `ALTER` forms wait",
        ("AT_AddIdentity", "AT_SetIdentity", "AT_DropIdentity"),
    ),
    (
        "a per-column storage or planner attribute: it changes how PostgreSQL keeps or "
        "estimates the column, never what type it is, whether it accepts NULL, or "
        "whether it exists",
        (
            "AT_SetStatistics",
            "AT_SetOptions",
            "AT_ResetOptions",
            "AT_SetStorage",
            "AT_SetCompression",
            "AT_AlterColumnGenericOptions",
        ),
    ),
    (
        "a table-level storage or physical property — where the heap lives, how it is "
        "clustered, whether it is logged, what access method or options it uses. None "
        "of it is a schema shape a deploy can drift on in the sense this compares",
        (
            "AT_ClusterOn",
            "AT_DropCluster",
            "AT_DropOids",
            "AT_SetAccessMethod",
            "AT_SetTableSpace",
            "AT_ReplaceRelOptions",
            "AT_GenericOptions",
        ),
    ),
    (
        "trigger and rule *enablement*, which is a state a trigger or rule is in and "
        "not whether it exists; existence is compared from the live catalogue",
        (
            "AT_EnableTrig",
            "AT_EnableAlwaysTrig",
            "AT_EnableReplicaTrig",
            "AT_DisableTrig",
            "AT_EnableTrigAll",
            "AT_DisableTrigAll",
            "AT_EnableTrigUser",
            "AT_DisableTrigUser",
            "AT_EnableRule",
            "AT_EnableAlwaysRule",
            "AT_EnableReplicaRule",
            "AT_DisableRule",
        ),
    ),
    (
        "inheritance and typed tables add no column: PostgreSQL requires the child to "
        "hold every parent column *already* — `ALTER TABLE t INHERIT p` on a table "
        'missing one is `child table is missing column "b"`, measured — so there is '
        "nothing for a column fold to do",
        ("AT_AddInherit", "AT_DropInherit", "AT_AddOf", "AT_DropOf"),
    ),
    (
        "partition membership, which the columns must already match; the inventory "
        "records `is_partition` from a `CREATE TABLE … PARTITION OF` and drift compares "
        "a partition like any other table",
        ("AT_AttachPartition", "AT_DetachPartition", "AT_DetachPartitionFinalize"),
    ),
    (
        "replica identity decides what a replica sees of an UPDATE, which is the "
        "replica classifier's question about an operation, not a shape to compare",
        ("AT_ReplicaIdentity",),
    ),
)

#: Member -> why an expected schema does not model what it changes.
NOT_AN_EXPECTED_SCHEMA_FACT: dict[str, str] = {
    member: reason for reason, members in _NOT_A_FACT_GROUPS for member in members
}


@dataclass(frozen=True)
class ObjectEdit:
    """What one statement that is not ``ALTER TABLE`` does to an object a tree declares.

    ``DROP TABLE``, ``ALTER TABLE … RENAME COLUMN``, ``ALTER TABLE … RENAME TO``
    and ``ALTER TABLE … SET SCHEMA`` are a ``DropStmt``, two ``RenameStmt`` and
    an ``AlterObjectSchemaStmt`` — not ``AlterTableStmt``, so folding the
    subcommands reaches none of them. Unfolded, a tree that creates and then
    drops a table would still expect it: one critical ``missing_table`` on a
    database that matches the tree exactly (#301).

    ``object_kind`` is the vocabulary the lint inventory and ``ddl_objects``
    share (``table``, ``view``, ``function``, …). ``name`` is the object's own
    name, except for the kinds PostgreSQL names *per table* — a trigger, a
    policy, a rule — where it is ``table.name``, because two tables may each
    have a ``trg_touch`` and they are two objects. ``arg_types`` carries a
    routine's argument types as written, since a routine's identity is its
    arguments; ``None`` means the statement named no argument list
    (``DROP FUNCTION f``), which matches any overload.

    A ``DROP … CASCADE`` takes dependents with it, and this does not model them:
    the tree's author knows what they are and PostgreSQL's dependency graph is
    not something to reimplement in a parser. A dependent view left in the
    expected set reports as missing — a false positive that names a real
    ambiguity, and better than a guess.
    """

    kind: Literal["drop", "rename", "rename_column", "set_schema"]
    object_kind: str
    schema: str | None
    name: str
    column: str | None = None
    new_name: str | None = None
    new_schema: str | None = None
    arg_types: tuple[str, ...] | None = None


#: ``ObjectType`` member -> the kind vocabulary the inventory and ``ddl_objects``
#: use. A member absent here yields no edit, which keeps the object in the
#: expected schema: an unfolded drop reports a *false* missing object, which is
#: loud, where an over-eager fold silently stops expecting something real.
_OBJECT_KINDS_BY_NAME: dict[str, str] = {
    "OBJECT_TABLE": "table",
    "OBJECT_VIEW": "view",
    "OBJECT_MATVIEW": "matview",
    "OBJECT_FOREIGN_TABLE": "foreign_table",
    "OBJECT_SEQUENCE": "sequence",
    "OBJECT_INDEX": "index",
    "OBJECT_TYPE": "type",
    "OBJECT_DOMAIN": "domain",
    "OBJECT_SCHEMA": "schema",
    "OBJECT_EXTENSION": "extension",
    "OBJECT_FUNCTION": "function",
    "OBJECT_PROCEDURE": "procedure",
    "OBJECT_ROUTINE": "routine",
    "OBJECT_AGGREGATE": "aggregate",
    "OBJECT_TRIGGER": "trigger",
    "OBJECT_POLICY": "policy",
    "OBJECT_RULE": "rule",
}

_OBJECT_KINDS: dict[int, str] = {
    _pg_member("ObjectType", name): kind for name, kind in _OBJECT_KINDS_BY_NAME.items()
}

_OBJECT_COLUMN = _pg_member("ObjectType", "OBJECT_COLUMN")

#: One statement kind names several object kinds: ``DROP ROUTINE f(int)`` drops a
#: function, a procedure or an aggregate, whichever ``f`` turns out to be, and a
#: reader of a tree does not know which until it looks. ``DROP TABLE tv_post``
#: drops a pg_tviews TVIEW, which is a table to PostgreSQL (#504).
_KIND_ALIASES: dict[str, tuple[str, ...]] = {
    "routine": ("function", "procedure", "aggregate"),
    "table": ("table", "tview"),
}


def object_kinds(kind: str) -> tuple[str, ...]:
    """The kinds an :attr:`ObjectEdit.object_kind` may name — usually just itself."""
    return _KIND_ALIASES.get(kind, (kind,))


#: Kinds PostgreSQL names per table, whose ``name`` is therefore ``table.name``.
_PER_TABLE_KINDS: frozenset[str] = frozenset({"trigger", "policy", "rule"})

#: ``DROP TRIGGER trg ON t`` names two parts (table, trigger) and three when the
#: table is schema-qualified.
_PER_TABLE_PARTS = 2
_PER_TABLE_PARTS_QUALIFIED = 3


def _string_parts(entry: Any) -> list[str]:
    """The ``String`` parts of a name, however pglast wrapped it.

    ``DROP TABLE core.t`` gives a tuple of two ``String``; ``DROP SCHEMA s``
    gives a bare one; ``DROP TYPE core.e`` gives a ``TypeName``. All three are
    the same question.
    """
    if isinstance(entry, list | tuple):
        return [str(part.sval) for part in entry if getattr(part, "sval", None)]
    names = getattr(entry, "names", None)
    if names is not None:
        return [str(part.sval) for part in names if getattr(part, "sval", None)]
    sval = getattr(entry, "sval", None)
    return [str(sval)] if sval else []


def _dropped_object(kind: str, entry: Any) -> ObjectEdit | None:
    """One entry of ``DropStmt.objects`` as an edit, or ``None`` when unreadable."""
    objname = getattr(entry, "objname", None)
    if objname is not None:
        # A routine: `ObjectWithArgs`, whose identity includes its arguments.
        parts = _string_parts(objname)
        args = (
            None
            if getattr(entry, "args_unspecified", False)
            else tuple(type_name(arg) or "" for arg in getattr(entry, "objargs", None) or ())
        )
        schema, name = _split_last(parts)
        return None if name is None else ObjectEdit("drop", kind, schema, name, arg_types=args)
    parts = _string_parts(entry)
    if kind in _PER_TABLE_KINDS:
        # `DROP TRIGGER trg ON core.t` -> ('core', 't', 'trg'); the object is
        # `t.trg` in schema `core`, which is how `ddl_objects` keys it.
        if len(parts) < _PER_TABLE_PARTS:
            return None
        schema = parts[0] if len(parts) >= _PER_TABLE_PARTS_QUALIFIED else None
        return ObjectEdit("drop", kind, schema, f"{parts[-2]}.{parts[-1]}")
    schema, name = _split_last(parts)
    return None if name is None else ObjectEdit("drop", kind, schema, name)


def _split_last(parts: list[str]) -> tuple[str | None, str | None]:
    """``(schema, name)`` of a dotted name; a single part has no schema."""
    if not parts:
        return (None, None)
    if len(parts) == 1:
        return (None, parts[0])
    return (parts[-2], parts[-1])


def _drop_edits(stmt: Any) -> list[ObjectEdit]:
    kind = _OBJECT_KINDS.get(enum_int(getattr(stmt, "removeType", None)))
    if kind is None:
        return []
    found = [_dropped_object(kind, entry) for entry in getattr(stmt, "objects", None) or ()]
    return [edit for edit in found if edit is not None]


def _renamed(stmt: Any) -> list[ObjectEdit]:
    rename_type = enum_int(getattr(stmt, "renameType", None))
    new_name = getattr(stmt, "newname", None)
    subname = getattr(stmt, "subname", None)
    schema, relname = relation_parts(getattr(stmt, "relation", None))
    if rename_type == _OBJECT_COLUMN:
        if not (relname and subname and new_name):
            return []
        return [
            ObjectEdit(
                "rename_column",
                "table",
                schema,
                str(relname),
                column=str(subname),
                new_name=str(new_name),
            )
        ]
    kind = _OBJECT_KINDS.get(rename_type)
    if kind is None or not new_name:
        return []
    if kind in _PER_TABLE_KINDS:
        if not (relname and subname):
            return []
        return [
            ObjectEdit(
                "rename",
                kind,
                schema,
                f"{relname}.{subname}",
                new_name=f"{relname}.{new_name}",
            )
        ]
    name_schema, name = _relation_or_object(stmt)
    if name is None:
        return []
    return [ObjectEdit("rename", kind, name_schema, name, new_name=str(new_name))]


def _relation_or_object(stmt: Any) -> tuple[str | None, str | None]:
    """``(schema, name)`` of the thing a ``RenameStmt`` / ``AlterObjectSchemaStmt`` names.

    A relation sits on ``relation`` as a ``RangeVar``; everything else sits on
    ``object``, as a name list or a ``TypeName``.
    """
    schema, relname = relation_parts(getattr(stmt, "relation", None))
    if relname:
        return (schema, str(relname))
    return _split_last(_string_parts(getattr(stmt, "object", None)))


def _moved(stmt: Any) -> list[ObjectEdit]:
    kind = _OBJECT_KINDS.get(enum_int(getattr(stmt, "objectType", None)))
    new_schema = getattr(stmt, "newschema", None)
    if kind is None or not new_schema:
        return []
    schema, name = _relation_or_object(stmt)
    if name is None:
        return []
    return [ObjectEdit("set_schema", kind, schema, name, new_schema=str(new_schema))]


#: Statement node -> how to read what it does to the objects a tree declares.
_OBJECT_EDITS_BY_NODE: dict[str, Callable[[Any], list[ObjectEdit]]] = {
    "DropStmt": _drop_edits,
    "RenameStmt": _renamed,
    "AlterObjectSchemaStmt": _moved,
}

#: The statement kinds an expected schema is built from besides ``AlterTableStmt``.
#: Read by ``tests/unit/test_ddl_statement_kinds_are_exhaustive.py``.
FOLDED_STATEMENTS: frozenset[str] = frozenset(_OBJECT_EDITS_BY_NODE)


def object_edits(stmt: Any) -> list[ObjectEdit]:
    """What ``stmt`` does to the objects a DDL tree declares; ``[]`` when nothing.

    A list because one statement may carry several edits (``DROP TABLE a, b``).
    An unmodelled statement, or one naming a kind no expected schema models,
    yields no edit at all rather than a partial one. A ``SELECT`` calling
    ``pg_tviews_drop()`` drops the TVIEW it names (:func:`tview_calls`).
    """
    read = _OBJECT_EDITS_BY_NODE.get(type(stmt).__name__)
    edits = read(stmt) if read is not None else []
    return edits + [
        ObjectEdit("drop", "tview", call.schema, call.name)
        for call in tview_calls(stmt)
        if call.action == "drop" and call.name is not None
    ]


#: Statement kinds an expected schema reaches some other way, with where.
MODELLED_STATEMENTS: dict[str, str] = {
    "AlterTableStmt": (
        "its subcommands are `column_edit` and `adds_primary_key` above, each "
        "member of `AlterTableType` accounted for in FOLDED / MODELLED_ELSEWHERE / "
        "NOT_AN_EXPECTED_SCHEMA_FACT"
    ),
    "AlterOwnerStmt": (
        "ownership is its own expectation and its own drift type (`wrong_owner`), "
        "read from the live catalogue rather than folded out of DDL"
    ),
    "AlterDefaultPrivilegesStmt": (
        "default privileges are grants, which `AclDriftDetector` compares against "
        "the `acls:` config rather than against a DDL tree"
    ),
}

#: Every other ``Alter…`` / ``Drop…`` / ``Rename…`` statement, grouped by the
#: reason an expected schema does not model what it changes.
_NOT_A_STATEMENT_FACT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "cluster-scoped: a role, a database, a tablespace or a subscription is not "
        "in a schema, and `confiture build` never creates one either — the same "
        "reason `ddl_objects.NOT_A_SCHEMA_OBJECT` declines their `CREATE`",
        (
            "AlterRoleStmt",
            "AlterRoleSetStmt",
            "DropRoleStmt",
            "DropOwnedStmt",
            "AlterDatabaseStmt",
            "AlterDatabaseSetStmt",
            "AlterDatabaseRefreshCollStmt",
            "DropdbStmt",
            "AlterTableSpaceOptionsStmt",
            "DropTableSpaceStmt",
            "AlterTableMoveAllStmt",
            "AlterSystemStmt",
            "AlterSubscriptionStmt",
            "DropSubscriptionStmt",
            "AlterPublicationStmt",
        ),
    ),
    (
        "it changes an object's *contents* or options rather than which objects "
        "exist and what shape they are: an added enum label, a sequence's "
        "increment, a domain's constraint, a routine's volatility. A comparison of "
        "those is a comparison this reader does not make",
        (
            "AlterEnumStmt",
            "AlterSeqStmt",
            "AlterDomainStmt",
            "AlterFunctionStmt",
            "AlterTypeStmt",
            "AlterOperatorStmt",
            "AlterOpFamilyStmt",
            "AlterStatsStmt",
            "AlterCollationStmt",
            "AlterTSDictionaryStmt",
            "AlterTSConfigurationStmt",
            "AlterPolicyStmt",
            "AlterEventTrigStmt",
        ),
    ),
    (
        "foreign-data plumbing: a wrapper, a server or a user mapping is a "
        "connection, and a connection has no business in a schema tree — the "
        "reason `CreateSubscriptionStmt` is declined next door",
        (
            "AlterFdwStmt",
            "AlterForeignServerStmt",
            "AlterUserMappingStmt",
            "DropUserMappingStmt",
        ),
    ),
    (
        "extension membership, not schema shape: `ALTER EXTENSION … ADD/DROP` moves "
        "an object in or out of an extension's ownership, and an extension arrives "
        "as `CREATE EXTENSION`, which is tracked",
        ("AlterExtensionStmt", "AlterExtensionContentsStmt"),
    ),
    (
        "it changes what an object *depends on* rather than what it is: "
        "`ALTER … DEPENDS ON EXTENSION` only says what a drop cascades to",
        ("AlterObjectDependsStmt",),
    ),
)

#: Statement kind -> why an expected schema does not model what it changes.
NOT_AN_EXPECTED_SCHEMA_STATEMENT: dict[str, str] = {
    kind: reason for reason, kinds in _NOT_A_STATEMENT_FACT_GROUPS for kind in kinds
}


def adds_primary_key(cmd: Any) -> bool:
    """Whether ``cmd`` is an ``ADD CONSTRAINT … PRIMARY KEY``.

    Not a :class:`ColumnEdit`: a table-level constraint is the table's fact, not
    a column's, and folding it into the column vocabulary would make every
    reader unpack something it did not ask for. It lives here for the same
    reason ``column_edit`` does — one module knows what an ``AlterTableType``
    member means, because a literal ordinal stops matching silently when pglast
    renumbers the enum (#192).
    """
    if enum_int(getattr(cmd, "subtype", None)) != _AT_ADD_CONSTRAINT:
        return False
    definition = getattr(cmd, "def_", None)
    return enum_int(getattr(definition, "contype", None)) == _CONSTR_PRIMARY


@dataclass(frozen=True)
class LikeClause:
    """``LIKE source [INCLUDING … | EXCLUDING …]`` in a ``CREATE TABLE`` (#467).

    PostgreSQL copies every column of the source into the new table, with its type
    and its ``NOT NULL``, whatever the options say; a default, an identity and a
    generation expression only when the clause includes them. The copies are the
    new table's own columns from then on. A foreign key is never copied, and no
    constraint or index is read here: ``INCLUDING CONSTRAINTS`` and ``INDEXES``
    add table facts, not column ones.
    """

    #: The source relation, as pglast holds it.
    source: RelationName
    defaults: bool
    identity: bool
    generated: bool

    def copy(self, column: Column) -> Column:
        """*column* as the new table holds it: no key of its own, options applied."""
        return replace(
            column,
            primary_key=False,
            default=column.default if self.defaults else None,
            identity=column.identity if self.identity else None,
            generated=column.generated if self.generated else None,
            generated_kind=column.generated_kind if self.generated else None,
        )


def read_like(node: Any) -> LikeClause | None:
    """The ``LIKE`` clause *node* is, or ``None`` for any other table element."""
    if type(node).__name__ != "TableLikeClause":
        return None
    source = relation_name(getattr(node, "relation", None))
    if source is None:
        return None
    options = enum_int(getattr(node, "options", None)) or 0
    return LikeClause(
        source,
        defaults=bool(options & _LIKE_DEFAULTS),
        identity=bool(options & _LIKE_IDENTITY),
        generated=bool(options & _LIKE_GENERATED),
    )


def routine_body(stmt: Any) -> tuple[str | None, str | None]:
    """``(language, body text)`` of a ``CreateFunctionStmt``, both as written.

    The body of a ``LANGUAGE c`` routine is a shared-object symbol rather than
    SQL, which is why the language comes back with it: every caller has to
    decide what the text it is holding actually is.
    """
    language: str | None = None
    body: str | None = None
    for opt in getattr(stmt, "options", None) or ():
        args = opt.arg if isinstance(opt.arg, tuple | list) else [opt.arg]
        values = [getattr(a, "sval", None) for a in args]
        if opt.defname == "language":
            language = values[0].lower() if values and values[0] else None
        elif opt.defname == "as":
            body = values[0] if values else None
    return language, body


def standard_body(stmt: Any) -> str | None:
    """A ``CreateFunctionStmt``'s SQL-standard body as pglast prints it, or ``None``.

    ``RETURN expr`` is one ``ReturnStmt``; ``BEGIN ATOMIC … END`` a list of
    statements (pglast nests it one level). A routine with an ``AS`` body has none.
    """
    body = getattr(stmt, "sql_body", None)
    if body is None:
        return None
    if not isinstance(body, tuple | list):
        return RawStream()(body)
    statements = [s for part in body for s in (part if isinstance(part, tuple | list) else (part,))]
    return " ".join(["BEGIN ATOMIC", *(f"{RawStream()(s)};" for s in statements), "END"])


#: ``IMMUTABLE`` / ``STABLE`` / ``VOLATILE`` as the parser spells the option.
_VOLATILITIES: dict[str, Volatility] = {
    "immutable": "immutable",
    "stable": "stable",
    "volatile": "volatile",
}


@dataclass(frozen=True)
class RoutineOptions:
    """What a ``CREATE FUNCTION`` / ``PROCEDURE`` says about how the routine runs.

    Each field is what PostgreSQL records when the statement writes nothing:
    ``SECURITY INVOKER``, no pinned ``search_path``, ``VOLATILE``.
    """

    security_definer: bool = False
    search_path_pinned: bool = False
    volatility: Volatility = "volatile"


def routine_options(stmt: Any) -> RoutineOptions:
    """The ``SECURITY``, ``SET search_path`` and volatility clauses of a ``CreateFunctionStmt``."""
    security_definer = False
    pinned = False
    volatility: Volatility = "volatile"
    for opt in getattr(stmt, "options", None) or ():
        arg = opt.arg
        if opt.defname == "security":
            security_definer = bool(getattr(arg, "boolval", False))
        elif opt.defname == "volatility":
            volatility = _VOLATILITIES.get(str(getattr(arg, "sval", "")).lower(), volatility)
        elif opt.defname == "set" and getattr(arg, "name", None) == "search_path":
            pinned = pinned or enum_int(getattr(arg, "kind", None)) in _SEARCH_PATH_PINS
    return RoutineOptions(
        security_definer=security_definer, search_path_pinned=pinned, volatility=volatility
    )


def enum_int(value: object) -> int | None:
    """The ordinal of a pglast enum value (or ``None`` when it is not one)."""
    if value is None:
        return None
    inner = getattr(value, "value", value)
    try:
        return int(inner)
    except TypeError, ValueError:
        return None


def relation_parts(relation: object) -> tuple[str | None, str | None]:
    """``(schemaname, relname)`` of a pglast ``RangeVar``, as pglast spells them."""
    if relation is None:
        return (None, None)
    return (getattr(relation, "schemaname", None), getattr(relation, "relname", None))


def relation_name(relation: object) -> RelationName | None:
    """A ``RangeVar``'s schema and name, kept apart (#478); ``None`` for no relation."""
    relname = getattr(relation, "relname", None) if relation is not None else None
    if not relname:
        return None
    return RelationName(getattr(relation, "schemaname", None), str(relname))


def qualified_relname(relation: object) -> str | None:
    """``schema.name`` (schema only when present) of a ``RangeVar``, as pglast spells it."""
    if relation is None:
        return None
    relname = getattr(relation, "relname", None)
    if not relname:
        return None
    # pglast has already folded unquoted identifiers; a quoted "MyTable" keeps its case.
    schema = getattr(relation, "schemaname", None)
    return f"{schema}.{relname}" if schema else str(relname)


def name_parts(raw: Any) -> str | None:
    """Join a pglast list of ``String`` name parts into a dotted identifier."""
    parts = [str(getattr(part, "sval", part)) for part in raw or ()]
    return ".".join(part.lower() for part in parts if part) or None


def column_is_not_null(coldef: object) -> bool:
    if bool(getattr(coldef, "is_not_null", False)):
        return True
    for c in getattr(coldef, "constraints", None) or ():
        if enum_int(getattr(c, "contype", None)) == _CONSTR_NOTNULL:
            return True
    return False


def column_default(coldef: object) -> Any:
    """A column definition's ``DEFAULT`` expression node, or ``None``."""
    if (raw := getattr(coldef, "raw_default", None)) is not None:
        return raw
    for c in getattr(coldef, "constraints", None) or ():
        if enum_int(getattr(c, "contype", None)) == _CONSTR_DEFAULT:
            return getattr(c, "raw_expr", None)
    return None


def column_has_default(coldef: object) -> bool:
    if getattr(coldef, "raw_default", None) is not None:
        return True
    for c in getattr(coldef, "constraints", None) or ():
        if enum_int(getattr(c, "contype", None)) == _CONSTR_DEFAULT:
            return True
    return False


# ---------------------------------------------------------------------------
# The one constraint reader (#315, #316)
# ---------------------------------------------------------------------------
#
# PostgreSQL's grammar puts a ``Constraint`` node in three places: on a column,
# at table level inside ``CREATE TABLE``, and in ``ALTER TABLE … ADD CONSTRAINT``.
# Three pieces of code reading them diverge, and every divergence reaches an
# artefact: a column-level ``REFERENCES`` that parses to nothing (#315), a CHECK
# rendered by one reader and stored as its AST class name by another (#316).
#
# One node, one reader, and it *returns* what the node declares — a
# :class:`~confiture.core.schema_model.Constraint` for what the table enforces, a
# :class:`ColumnFact` for what the column is. Where the node was written decides
# only which columns it covers: a constraint on a column covers that column, and
# one written at table level names its own. The caller applies a primary key to
# the columns it covers, because that is a fact about those columns wherever it
# was written.


@dataclass(frozen=True)
class ColumnFact:
    """What a column-level clause says about the column itself.

    ``not_null`` is set by ``NOT NULL`` and by an identity column, which
    PostgreSQL makes ``NOT NULL`` whatever the DDL says. ``default`` is the
    default expression's text; ``identity`` the kind of ``AS IDENTITY``;
    ``generated`` the expression of a ``GENERATED ALWAYS AS (…)`` column and
    ``generated_kind`` whether it is stored or, from PostgreSQL 18, virtual.

    PostgreSQL 18 also writes a ``NOT NULL`` at table level, naming its column —
    ``CONSTRAINT nn_a NOT NULL a``, or ``ALTER TABLE … ADD NOT NULL a NOT VALID``.
    Such a fact names that ``column`` and the ``constraint`` (empty when unnamed),
    and ``not_null_validated`` is false when it was written ``NOT VALID``; whether
    PostgreSQL keeps it unvalidated depends on where it was written, which the
    caller knows (a new table is empty, so ``CREATE TABLE`` validates it).
    """

    not_null: bool = False
    default: str | None = None
    identity: IdentityKind | None = None
    generated: str | None = None
    generated_kind: GeneratedKind | None = None
    default_kind: DefaultKind | None = None
    not_null_validated: bool = True
    column: str | None = None
    constraint: str = ""

    def merged(self, other: ColumnFact) -> ColumnFact:
        """This fact with *other*'s clauses applied after it, as the grammar reads them."""
        later = other.default is not None
        return ColumnFact(
            not_null=self.not_null or other.not_null,
            not_null_validated=self.not_null_validated and other.not_null_validated,
            column=other.column or self.column,
            constraint=other.constraint or self.constraint,
            default=other.default if later else self.default,
            default_kind=other.default_kind if later else self.default_kind,
            identity=other.identity or self.identity,
            generated=other.generated if other.generated is not None else self.generated,
            generated_kind=other.generated_kind or self.generated_kind,
        )


@dataclass(frozen=True)
class _Attribute:
    """A sibling attribute node, for the constraint before it.

    ``DEFERRABLE`` / ``INITIALLY …`` set the deferral, ``[NOT] ENFORCED`` the
    enforcement; ``None`` is a node that says nothing of it.
    """

    deferrable: bool | None = None
    initially_deferred: bool | None = None
    enforced: bool | None = None


#: PostgreSQL's referential-action codes. ``ON DELETE`` and ``ON UPDATE`` are
#: spelled with the same letters, so one map answers for both.
_FK_ACTIONS: dict[str, str | None] = {
    "a": None,  # NO ACTION — PostgreSQL's default, reported as no clause
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
    "": None,
    "\x00": None,
}

#: ``Constraint.generated_when`` for ``GENERATED ALWAYS``; ``BY DEFAULT`` is ``d``.
_GENERATED_ALWAYS = "a"
#: ``Constraint.generated_kind`` for ``VIRTUAL``. pglast 8 only: PostgreSQL 18
#: added virtual generated columns, and before it every one is stored.
_GENERATED_VIRTUAL = "v"


#: Functions that return a value no other call returns: a default calling one
#: makes every row's value its own (``ValueSource.GENERATOR``). Keyed by name; a
#: qualifier other than ``pg_catalog`` or ``public`` names someone else's function.
VALUE_GENERATORS = frozenset(
    {
        "gen_random_uuid",
        "uuidv4",
        "uuidv7",
        "uuid_generate_v1",
        "uuid_generate_v4",
        "uuid_generate_v7",
    }
)
_GENERATOR_SCHEMAS = frozenset({None, "pg_catalog", "public"})


def default_kind(raw_expr: Any) -> DefaultKind | None:
    """What a default expression is, read from its tree (``None`` for none, or ``NULL``).

    A cast is looked through: ``'{}'::jsonb`` is a constant, ``nextval('s')::bigint``
    a sequence.
    """
    node = raw_expr
    while type(node).__name__ == "TypeCast":
        node = node.arg
    kind = type(node).__name__
    if kind == "A_Const":
        return None if getattr(node, "isnull", False) else "constant"
    if kind == "FuncCall":
        names = [n.sval for n in node.funcname]
        schema, name = (names[-2] if len(names) > 1 else None), names[-1]
        if name == "nextval" and schema in _GENERATOR_SCHEMAS:
            return "sequence"
        if name in VALUE_GENERATORS and schema in _GENERATOR_SCHEMAS and not node.args:
            return "generator"
    return None if node is None else "expression"


#: Functions PostgreSQL marks stable or immutable that a default commonly calls: an
#: ``ADD COLUMN`` default calling one is evaluated once and stored in the catalog.
_ONCE_EVALUATED = frozenset({"now", "transaction_timestamp", "statement_timestamp"})


def default_rewrites(raw_expr: Any) -> bool:
    """Whether ``ADD COLUMN … DEFAULT <raw_expr>`` rewrites a table that has rows.

    PostgreSQL 11+ stores a non-volatile default in the catalog and rewrites
    nothing; a volatile one (``gen_random_uuid()``, ``nextval``, ``random()``,
    ``clock_timestamp()``) is computed for every row. Without the catalog a
    function's volatility is unknown, so only what is known evaluated once is
    trusted: a constant (cast or not), an SQL value function (``CURRENT_TIMESTAMP``,
    ``CURRENT_USER``, …) and :data:`_ONCE_EVALUATED`. Anything else rewrites.
    """
    node = raw_expr
    while type(node).__name__ == "TypeCast":
        node = node.arg
    kind = type(node).__name__
    if kind in ("A_Const", "SQLValueFunction"):
        return False
    if kind == "FuncCall":
        names = [n.sval for n in node.funcname]
        schema, name = (names[-2] if len(names) > 1 else None), names[-1]
        return not (name in _ONCE_EVALUATED and schema in _GENERATOR_SCHEMAS and not node.args)
    return node is not None


def default_text_rewrites(expression: str) -> bool:
    """:func:`default_rewrites` of a default as the model holds it: rendered text."""
    select: Any = pglast.parse_sql(f"SELECT {expression}")[0].stmt
    return default_rewrites(select.targetList[0].val)


def render_default(raw_expr: Any) -> str | None:
    """A default expression as comparable text: a literal as SQL, anything else as printed."""
    if raw_expr is None:
        return None
    if type(raw_expr).__name__ == "A_Const":
        if getattr(raw_expr, "isnull", False):
            return "NULL"
        val = getattr(raw_expr, "val", None)
        if val is None:
            return None
        vtype = type(val).__name__
        if vtype == "Integer":
            return str(val.ival)
        if vtype == "Float":
            return str(val.fval)
        if vtype == "String":
            # Written back as a literal, so its quotes are doubled again: the
            # parser hands over `it's` for `'it''s'`, and `'it's'` is not SQL.
            return "'" + val.sval.replace("'", "''") + "'"
        if vtype == "Boolean":
            return "true" if val.boolval else "false"
    # A call, a cast, a column reference: the expression as PostgreSQL would
    # print it, arguments included, so a down file can write the default back.
    return RawStream()(raw_expr)


def expression_columns(expression: str) -> frozenset[str]:
    """The columns a rendered expression — a CHECK's, a default's — names, as the parser folds them.

    A CHECK written on a column covers no column of its own (``Constraint.columns``
    is empty): what it constrains is whatever its expression reads, which is also
    true of one written at table level.
    """
    select: Any = pglast.parse_sql(f"SELECT {expression}")[0].stmt
    return frozenset(
        node.fields[-1].sval
        for node in walk_nodes(select.targetList)
        if isinstance(node, _pg_ast.ColumnRef) and isinstance(node.fields[-1], _pg_ast.String)
    )


def _fk_action(code: Any) -> str | None:
    return _FK_ACTIONS.get(str(code or ""))


def _deferral(node: Any) -> Deferral | None:
    """What a table-level node or an ``ALTER … ADD CONSTRAINT`` says about deferral."""
    if not getattr(node, "deferrable", False):
        return None
    return "deferred" if getattr(node, "initdeferred", False) else "immediate"


def _enforced(node: Any) -> bool:
    """Whether a CHECK or foreign key node is enforced: only ``NOT ENFORCED`` says no.

    pglast fills ``is_enforced`` on these two kinds alone, and a node built by hand
    may leave it unset, which is PostgreSQL's default.
    """
    return getattr(node, "is_enforced", None) is not False


def _covered(nodes: Any, column: str | None) -> tuple[str, ...]:
    """The columns a constraint covers: the ones it names, or the one it sits on."""
    if column is not None:
        return (column,)
    return tuple(node.sval for node in nodes or ())


def _read_foreign_key(node: Any, column: str | None) -> Constraint:
    pktable = node.pktable
    return Constraint(
        kind="foreign_key",
        name=node.conname or "",
        columns=_covered(node.fk_attrs, column),
        ref_table=(
            RelationName(getattr(pktable, "schemaname", None), pktable.relname)
            if pktable is not None
            else None
        ),
        # ``REFERENCES b.parent`` names no column: it means the parent's primary
        # key, and generated DDL has to write it that way.
        ref_columns=tuple(n.sval for n in node.pk_attrs or ()),
        on_delete=_fk_action(node.fk_del_action),
        on_update=_fk_action(node.fk_upd_action),
        deferrable=_deferral(node),
        temporal=bool(node.fk_with_period),
        enforced=_enforced(node),
    )


def _read_check(node: Any, _column: str | None) -> Constraint | None:
    """The expression, rendered — never ``type(raw_expr).__name__`` (#316)."""
    if node.raw_expr is None:
        return None
    return Constraint(
        kind="check",
        name=node.conname or "",
        expression=RawStream()(node.raw_expr),
        deferrable=_deferral(node),
        enforced=_enforced(node),
    )


def _operator(names: Any) -> str:
    """``&&``, or ``OPERATOR(pg_catalog.=)`` for an operator written with its schema."""
    parts = [name.sval for name in names]
    return parts[0] if len(parts) == 1 else f"OPERATOR({'.'.join(parts)})"


def _read_exclusion(node: Any, _column: str | None) -> Constraint:
    """``EXCLUDE USING <method> (<element> WITH <operator>, …) [WHERE (…)]``.

    Each element is an index element — a column or an expression, with its own
    collation, operator class and ordering — read as :func:`read_index` reads a key.
    """
    elements = [element for element, _ in node.exclusions]
    options = tuple(_key_options(element) for element in elements)
    return Constraint(
        kind="exclusion",
        name=node.conname or "",
        columns=tuple(e.name if e.name else RawStream()(e.expr) for e in elements),
        operators=tuple(_operator(operator) for _, operator in node.exclusions),
        method=node.access_method,
        where=RawStream()(node.where_clause) if node.where_clause is not None else None,
        key_options=options if any(options) else (),
        deferrable=_deferral(node),
    )


def _read_unique(node: Any, column: str | None) -> Constraint:
    return Constraint(
        kind="unique",
        name=node.conname or "",
        columns=_covered(node.keys, column),
        deferrable=_deferral(node),
        nulls_not_distinct=bool(node.nulls_not_distinct),
        temporal=bool(node.without_overlaps),
    )


def _read_primary_key(node: Any, column: str | None) -> Constraint:
    return Constraint(
        kind="primary_key",
        name=node.conname or "",
        columns=_covered(node.keys, column),
        deferrable=_deferral(node),
        temporal=bool(node.without_overlaps),
    )


def _read_not_null(node: Any, column: str | None) -> ColumnFact:
    """``NOT NULL``, on its column or naming it at table level, validated unless ``NOT VALID``."""
    if column is not None:
        return ColumnFact(not_null=True)
    named = _covered(getattr(node, "keys", None), None)
    return ColumnFact(
        not_null=True,
        not_null_validated=not getattr(node, "skip_validation", False),
        column=named[0] if named else None,
        constraint=getattr(node, "conname", None) or "",
    )


def _read_default(node: Any, _column: str | None) -> ColumnFact:
    return ColumnFact(
        default=render_default(node.raw_expr), default_kind=default_kind(node.raw_expr)
    )


def _read_identity(node: Any, _column: str | None) -> ColumnFact:
    """``GENERATED … AS IDENTITY``, which PostgreSQL makes ``NOT NULL``."""
    always = getattr(node, "generated_when", None) == _GENERATED_ALWAYS
    return ColumnFact(not_null=True, identity="always" if always else "by default")


def _read_generated(node: Any, _column: str | None) -> ColumnFact:
    """``GENERATED ALWAYS AS (…)`` — an expression, and never a CHECK."""
    virtual = getattr(node, "generated_kind", None) == _GENERATED_VIRTUAL
    return ColumnFact(
        generated=RawStream()(node.raw_expr),
        generated_kind="virtual" if virtual else "stored",
    )


def _read_deferrable(_node: Any, _column: str | None) -> _Attribute:
    return _Attribute(deferrable=True)


def _read_not_deferrable(_node: Any, _column: str | None) -> _Attribute:
    return _Attribute(deferrable=False)


def _read_initially_deferred(_node: Any, _column: str | None) -> _Attribute:
    return _Attribute(initially_deferred=True)


def _read_initially_immediate(_node: Any, _column: str | None) -> _Attribute:
    return _Attribute(initially_deferred=False)


def _read_enforced(_node: Any, _column: str | None) -> _Attribute:
    return _Attribute(enforced=True)


def _read_not_enforced(_node: Any, _column: str | None) -> _Attribute:
    return _Attribute(enforced=False)


_Read = Constraint | ColumnFact | _Attribute | None

#: What each ``ConstrType`` member becomes in the schema model, by member name so
#: nothing here compares against a literal ordinal (#192). Every name is also in
#: ``_pglast_enums.REQUIRED_MEMBERS["ConstrType"]``, which is version-fatal: only
#: members every supported pglast defines belong here.
MODELLED_CONSTRAINTS: dict[str, Callable[[Any, str | None], _Read]] = {
    "CONSTR_FOREIGN": _read_foreign_key,
    "CONSTR_CHECK": _read_check,
    "CONSTR_UNIQUE": _read_unique,
    "CONSTR_PRIMARY": _read_primary_key,
    "CONSTR_EXCLUSION": _read_exclusion,
    "CONSTR_NOTNULL": _read_not_null,
    "CONSTR_DEFAULT": _read_default,
    "CONSTR_IDENTITY": _read_identity,
    "CONSTR_GENERATED": _read_generated,
    # On a column, deferrability and enforcement arrive as sibling nodes after the
    # constraint they qualify (`DEFERRABLE INITIALLY DEFERRED` is two of them); at
    # table level the grammar folds them into the constraint's own fields instead.
    "CONSTR_ATTR_DEFERRABLE": _read_deferrable,
    "CONSTR_ATTR_NOT_DEFERRABLE": _read_not_deferrable,
    "CONSTR_ATTR_DEFERRED": _read_initially_deferred,
    "CONSTR_ATTR_IMMEDIATE": _read_initially_immediate,
    "CONSTR_ATTR_ENFORCED": _read_enforced,
    "CONSTR_ATTR_NOT_ENFORCED": _read_not_enforced,
}

#: The kinds the model does not carry, and why — a table of **reasons**, so a
#: kind nobody considered cannot look like a kind deliberately skipped.
#: ``tests/unit/test_constraint_reader_is_exhaustive.py`` fails on a member in
#: neither table or in both.
NOT_MODELLED_CONSTRAINTS: dict[str, str] = {
    "CONSTR_NULL": (
        "an explicit NULL restates the default; a column is nullable already, and "
        "recording it would make `c INT NULL` and `c INT` compare unequal"
    ),
}

#: The dispatch table, resolved once against the installed pglast.
CONSTRAINT_READERS: dict[int, Callable[[Any, str | None], _Read]] = {
    _pg_member("ConstrType", name): read for name, read in MODELLED_CONSTRAINTS.items()
}


def _read(node: Any, column: str | None) -> _Read:
    read = CONSTRAINT_READERS.get(enum_int(getattr(node, "contype", None)))
    return read(node, column) if read is not None else None


def read_constraint(node: Any, *, column: str | None = None) -> Constraint | ColumnFact | None:
    """What one ``Constraint`` node declares, wherever the grammar put it.

    *column* is the column the node was written on, and supplies the covered
    columns for a form that names none; ``None`` for a constraint written at
    table level or added by ``ALTER TABLE``. ``None`` comes back for a kind the
    model declines (see :data:`NOT_MODELLED_CONSTRAINTS`) and for a lone
    attribute node (deferrability, enforcement), which qualifies a sibling — read a column's clauses
    together with :func:`read_column_constraints`.
    """
    read = _read(node, column)
    return None if isinstance(read, _Attribute) else read


def model_holds(node: Any) -> bool:
    """Whether what :func:`read_constraint` reads from *node* is all the node says.

    The model carries a foreign key's columns, target, actions, deferral and
    ``PERIOD`` and enforcement. It does not carry a ``MATCH`` other than ``SIMPLE``
    (the default) or the column list of ``ON DELETE SET NULL (…)``: a key rewritten
    from the model would silently lose them.
    """
    if getattr(node, "pktable", None) is None:
        return True
    return node.fk_matchtype in ("s", "", None) and not node.fk_del_set_cols


def _qualified(constraint: Constraint, attribute: _Attribute) -> Constraint:
    """*constraint* as a sibling attribute node leaves it."""
    if attribute.enforced is not None:
        constraint = replace(constraint, enforced=attribute.enforced)
    deferrable = constraint.deferrable is not None
    initially = constraint.deferrable == "deferred"
    if attribute.deferrable is not None:
        deferrable = attribute.deferrable
    if attribute.initially_deferred is not None:
        initially = attribute.initially_deferred
        # `INITIALLY DEFERRED` alone implies DEFERRABLE, as PostgreSQL reads it.
        deferrable = deferrable or initially
    if not deferrable:
        return replace(constraint, deferrable=None)
    return replace(constraint, deferrable="deferred" if initially else "immediate")


def read_column_constraints(coldef: Any) -> tuple[ColumnFact, tuple[Constraint, ...]]:
    """Every clause written on one column: what it says of the column, and of the table.

    The clauses are read in order, because an attribute node qualifies the
    constraint written before it. ``is_not_null`` and ``raw_default`` — the
    fields a ``ColumnDef`` built by hand may carry instead of clause nodes — are
    read too.
    """
    column = coldef.colname
    raw_default = getattr(coldef, "raw_default", None)
    fact = ColumnFact(
        not_null=bool(getattr(coldef, "is_not_null", False)),
        default=render_default(raw_default),
        default_kind=default_kind(raw_default),
    )
    constraints: list[Constraint] = []
    for node in getattr(coldef, "constraints", None) or ():
        read = _read(node, column)
        if isinstance(read, ColumnFact):
            fact = fact.merged(read)
        elif isinstance(read, Constraint):
            constraints.append(read)
        elif isinstance(read, _Attribute) and constraints:
            constraints[-1] = _qualified(constraints[-1], read)
    return fact, tuple(constraints)


def read_index(stmt: Any, *, table: RelationName) -> Index:
    """What one ``CREATE INDEX`` declares, on the relation *table*.

    The one reader of an ``IndexStmt``: the lint inventory reads a tree's
    statements with it, and ``live_catalog`` reads ``pg_get_indexdef``'s output
    with it, so the two sides of a comparison cannot disagree about what an index
    is. Each key is its column name or its expression as ``RawStream`` renders it.
    ``accessMethod`` is always set: the grammar fills in ``btree`` when the
    statement writes no ``USING``, which is also what the catalog reports.
    """
    elements = stmt.indexParams or ()
    options = tuple(_key_options(elem) for elem in elements)
    return Index(
        name=stmt.idxname,
        table=table,
        columns=tuple(elem.name if elem.name else RawStream()(elem.expr) for elem in elements),
        unique=bool(stmt.unique),
        where=RawStream()(stmt.whereClause) if stmt.whereClause is not None else None,
        method=stmt.accessMethod,
        key_options=options if any(options) else (),
        expressions=tuple(not elem.name for elem in elements),
        nulls_not_distinct=bool(stmt.nulls_not_distinct),
    )


#: What an ``IndexElem`` writes after its key, each cleared to its default to
#: print the key alone.
_KEY_OPTION_DEFAULTS = {
    "collation": None,
    "opclass": None,
    "opclassopts": None,
    "ordering": _pg_member("SortByDir", "SORTBY_DEFAULT"),
    "nulls_ordering": _pg_member("SortByNulls", "SORTBY_NULLS_DEFAULT"),
}


def _key_options(elem: Any) -> str:
    """The text an index element writes after its key: ``COLLATE "C" text_pattern_ops DESC``.

    ``RawStream`` prints the element twice — whole, then with those parts at their
    defaults — and the difference is the options, spelled and quoted as the
    printer spells them.
    """
    whole = RawStream()(elem)
    saved = {attr: getattr(elem, attr, None) for attr in _KEY_OPTION_DEFAULTS}
    try:
        for attr, default in _KEY_OPTION_DEFAULTS.items():
            if hasattr(elem, attr):
                setattr(elem, attr, default)
        bare = RawStream()(elem)
    finally:
        for attr, value in saved.items():
            if hasattr(elem, attr):
                setattr(elem, attr, value)
    return whole[len(bare) :].strip()


def added_constraint(cmd: Any) -> Any | None:
    """The ``Constraint`` node of an ``ALTER TABLE … ADD CONSTRAINT``, else ``None``."""
    if enum_int(getattr(cmd, "subtype", None)) != _AT_ADD_CONSTRAINT:
        return None
    definition = getattr(cmd, "def_", None)
    return definition if type(definition).__name__ == "Constraint" else None


def dropped_constraint(cmd: Any) -> str | None:
    """The name an ``ALTER TABLE … DROP CONSTRAINT`` drops, else ``None``.

    ``IF EXISTS`` and ``CASCADE`` are not carried: the first only says the
    author guarded the drop, and what a cascade takes with it is PostgreSQL's
    dependency graph, which :class:`ObjectEdit` does not model either.
    """
    if enum_int(getattr(cmd, "subtype", None)) != _AT_DROP_CONSTRAINT:
        return None
    name = getattr(cmd, "name", None)
    return str(name) if name else None


#: Each ``ALTER TABLE`` row-security subcommand: the table field it sets, and to what.
_ROW_SECURITY_EDITS: dict[int, tuple[str, bool]] = {
    _pg_member("AlterTableType", name): edit
    for name, edit in (
        ("AT_EnableRowSecurity", ("row_security", True)),
        ("AT_DisableRowSecurity", ("row_security", False)),
        ("AT_ForceRowSecurity", ("force_row_security", True)),
        ("AT_NoForceRowSecurity", ("force_row_security", False)),
    )
}


def row_security_edit(cmd: Any) -> tuple[str, bool] | None:
    """What an ``ALTER TABLE … ENABLE | DISABLE | [NO] FORCE ROW LEVEL SECURITY`` sets.

    The :class:`~confiture.core.schema_model.Table` field (``row_security`` or
    ``force_row_security``) and its new value, else ``None``.
    """
    return _ROW_SECURITY_EDITS.get(enum_int(getattr(cmd, "subtype", None)))


_AT_CHANGE_OWNER = _pg_member("AlterTableType", "AT_ChangeOwner")
_ACL_TARGET_OBJECT = _pg_member("GrantTargetType", "ACL_TARGET_OBJECT")
_OBJECT_TABLE = _pg_member("ObjectType", "OBJECT_TABLE")
#: What ``COMMENT ON`` names a relation a view-like object is: a TVIEW is a table.
_COMMENTED_RELATIONS = frozenset(
    _pg_member("ObjectType", name) for name in ("OBJECT_VIEW", "OBJECT_MATVIEW", "OBJECT_TABLE")
)


def attached_relations(stmt: Any) -> list[RelationName]:
    """The relations a ``GRANT``/``REVOKE``, ``COMMENT ON`` or ``OWNER TO`` writes on.

    What a ``DROP`` of the relation takes with it, and a migration that drops it
    to create it again has to write again (#765): its privileges, its comment and
    its columns', and its owner. Any other statement attaches to nothing.
    """
    kind = type(stmt).__name__
    if kind == "GrantStmt":
        if enum_int(stmt.targtype) != _ACL_TARGET_OBJECT or enum_int(stmt.objtype) != (
            _OBJECT_TABLE
        ):
            return []
        return [RelationName(r.schemaname, r.relname) for r in stmt.objects or ()]
    if kind == "CommentStmt":
        parts = [str(getattr(p, "sval", p)) for p in getattr(stmt.object, "items", stmt.object)]
        objtype = enum_int(stmt.objtype)
        if objtype == _OBJECT_COLUMN:
            parts = parts[:-1]
        elif objtype not in _COMMENTED_RELATIONS:
            return []
        return [RelationName(parts[-2] if len(parts) > 1 else None, parts[-1])] if parts else []
    if kind == "AlterTableStmt" and all(
        enum_int(getattr(c, "subtype", None)) == _AT_CHANGE_OWNER for c in stmt.cmds or ()
    ):
        relation = stmt.relation
        return [RelationName(relation.schemaname, relation.relname)]
    return []


def validated_constraint(cmd: Any) -> str | None:
    """The constraint an ``ALTER TABLE … VALIDATE CONSTRAINT`` names, else ``None``."""
    if enum_int(getattr(cmd, "subtype", None)) != _AT_VALIDATE_CONSTRAINT:
        return None
    name = getattr(cmd, "name", None)
    return str(name) if name else None


def declared_constraints(stmt: Any) -> tuple[Constraint, ...]:
    """Every constraint a ``CREATE TABLE`` or an ``ALTER TABLE`` declares, in order.

    On a column, at table level, or added by ``ALTER TABLE … ADD CONSTRAINT``;
    any other statement declares none.
    """
    kind = type(stmt).__name__
    found: list[Constraint | ColumnFact | None] = []
    if kind == "CreateStmt":
        for element in stmt.tableElts or ():
            if type(element).__name__ == "ColumnDef":
                found.extend(read_column_constraints(element)[1])
            elif type(element).__name__ == "Constraint":
                found.append(read_constraint(element))
    elif kind == "AlterTableStmt":
        for cmd in stmt.cmds or ():
            node = added_constraint(cmd)
            if node is not None:
                found.append(read_constraint(node))
    return tuple(c for c in found if isinstance(c, Constraint))


def type_name(type_node: Any) -> str | None:
    """Render a pglast ``TypeName`` back to ``varchar(50)`` / ``numeric(10,2)[]``.

    The ``pg_catalog`` qualifier the parser adds is dropped; the internal spelling
    (``int8``) is left alone, since :mod:`confiture.core.type_lattice` aliases it.

    The array bounds are **not** dropped. They live on ``arrayBounds`` rather
    than in ``names``, and reading only ``names`` would render ``int[]`` as
    ``int4`` — the same string as ``int``. Both callers compose this with
    ``canonical_type`` over an ``ALTER COLUMN … TYPE``, so without the bounds a
    column going ``varchar(50)`` to ``text[]`` would be captured as ``text`` and
    compared as a free, rewrite-less widening (#275).
    """
    if type_node is None:
        return None
    parts = [str(getattr(part, "sval", part)) for part in getattr(type_node, "names", None) or ()]
    names = [part for part in parts if part and part != "pg_catalog"]
    if not names:
        return None
    name = ".".join(names)
    mods = [
        str(ival)
        for ival in (
            getattr(getattr(mod, "val", None), "ival", None)
            for mod in getattr(type_node, "typmods", None) or ()
        )
        if ival is not None
    ]
    bounds = "[]" * len(getattr(type_node, "arrayBounds", None) or ())
    return (f"{name}({', '.join(mods)})" if mods else name) + bounds


# ---------------------------------------------------------------------------
# How generated DDL spells a column's type
# ---------------------------------------------------------------------------
#
# Not the type's identity — that is ``type_lattice.canonical_type`` — but the
# readable upper-case keyword ``migrate diff`` prints and writes into a
# migration. pglast has already folded the author's keywords into PostgreSQL's
# internal names (``INT`` arrives as ``int4``), and writing those back is valid
# DDL nobody wants to read. One rule, read by every model of a column.

#: The readable keyword for each name pglast may report, upper-cased.
READABLE_TYPES: dict[str, str] = {
    "SMALLINT": "SMALLINT",
    "INT2": "SMALLINT",
    "INT": "INTEGER",
    "INTEGER": "INTEGER",
    "INT4": "INTEGER",
    "BIGINT": "BIGINT",
    "INT8": "BIGINT",
    "SERIAL": "SERIAL",
    "BIGSERIAL": "BIGSERIAL",
    "NUMERIC": "NUMERIC",
    "DECIMAL": "DECIMAL",
    "REAL": "REAL",
    "FLOAT4": "REAL",
    "DOUBLE": "DOUBLE PRECISION",
    "FLOAT8": "DOUBLE PRECISION",
    "DOUBLE PRECISION": "DOUBLE PRECISION",
    "VARCHAR": "VARCHAR",
    "CHARACTER VARYING": "VARCHAR",
    "CHAR": "CHAR",
    "CHARACTER": "CHAR",
    "TEXT": "TEXT",
    "BOOLEAN": "BOOLEAN",
    "BOOL": "BOOLEAN",
    "DATE": "DATE",
    "TIME": "TIME",
    "TIMETZ": "TIME",
    "TIMESTAMP": "TIMESTAMP",
    "TIMESTAMP WITHOUT TIME ZONE": "TIMESTAMP",
    "TIMESTAMPTZ": "TIMESTAMPTZ",
    "TIMESTAMP WITH TIME ZONE": "TIMESTAMPTZ",
    "UUID": "UUID",
    "JSON": "JSON",
    "JSONB": "JSONB",
    "BYTEA": "BYTEA",
    # Network types
    "CIDR": "CIDR",
    "INET": "INET",
    "MACADDR": "MACADDR",
    "MACADDR8": "MACADDR8",
    # Money
    "MONEY": "MONEY",
    # Bit strings
    "BIT": "BIT",
    "VARBIT": "VARBIT",
    "BIT VARYING": "VARBIT",
    # Text search
    "TSVECTOR": "TSVECTOR",
    "TSQUERY": "TSQUERY",
    # XML
    "XML": "XML",
    # Range types
    "INT4RANGE": "INT4RANGE",
    "INT8RANGE": "INT8RANGE",
    "NUMRANGE": "NUMRANGE",
    "TSRANGE": "TSRANGE",
    "TSTZRANGE": "TSTZRANGE",
    "DATERANGE": "DATERANGE",
}

# pglast reports internal type aliases rather than the SQL keyword the user wrote.
# Map them back to the keys of READABLE_TYPES.
_PGLAST_TYPE_ALIASES: dict[str, str] = {
    "INT4": "INTEGER",
    "INT8": "BIGINT",
    "INT2": "SMALLINT",
    "FLOAT4": "REAL",
    "FLOAT8": "DOUBLE PRECISION",
    "BOOL": "BOOLEAN",
}


def readable_type(type_node: Any) -> str | None:
    """The keyword generated DDL writes for this type, or ``None`` when it has none.

    ``None`` for a type :data:`READABLE_TYPES` does not know and for an array:
    both are written the way the parser holds them.
    """
    names = [str(getattr(part, "sval", part)) for part in getattr(type_node, "names", None) or ()]
    if not names or getattr(type_node, "arrayBounds", None):
        return None
    written = names[-1].upper()
    return READABLE_TYPES.get(_PGLAST_TYPE_ALIASES.get(written, written))


def written_type(type_node: Any) -> str | None:
    """The column's type as generated DDL writes it — **with its typmod**.

    The typmod and the array bounds come from :func:`type_name`, the one reader
    of a pglast ``TypeName``; the name from :func:`readable_type`. A type with no
    readable keyword is left exactly as the parser holds it, case included,
    because ``"MyType"`` is not ``mytype``. A length lives in the spelling, so the
    spelling is recorded for every column: were it recorded only for the types
    the table misses, a schema saying ``VARCHAR(50)`` would generate an unbounded
    ``VARCHAR``.
    """
    written = type_name(type_node)
    readable = readable_type(type_node)
    if written is None or readable is None:
        return written
    parsed = parse_type(written)
    if parsed is None:
        return written
    suffix = "[]" * parsed.dimensions
    if parsed.precision is None:
        return readable + suffix
    if parsed.scale is None:
        return f"{readable}({parsed.precision}){suffix}"
    return f"{readable}({parsed.precision},{parsed.scale}){suffix}"


# ---------------------------------------------------------------------------
# Whether two expressions are one value
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConstantSpellings:
    """How one server spells constants: ``(as written, type) -> its output text``.

    PostgreSQL stores a constant in its type's output spelling — a ``jsonb``
    object with its keys sorted, ``'2024-1-1'`` as ``2024-01-01``, ``'t'`` as
    ``true`` — and a parse tree holds a constant as opaque text, so two spellings
    of one value are two strings until the server that stored one spells the
    other. ``server_constants`` asks it; a constant it was not asked about, or
    could not spell, is spelled as written. The type is :func:`constant_type`'s.
    """

    spelled: dict[tuple[str, str], str] = field(default_factory=dict)

    def spell(self, literal: str, type_: str) -> str:
        """*literal* of *type_* as the server spells it, or as written."""
        return self.spelled.get((literal, type_), literal)

    def __or__(self, other: ConstantSpellings) -> ConstantSpellings:
        return ConstantSpellings({**self.spelled, **other.spelled})


#: No server: every constant compared as written.
AS_WRITTEN = ConstantSpellings()

#: The expression slots a comparison holds: a column's default.
Slot = Literal["default"]

#: The types whose constant is a number, printed unquoted.
_NUMBER_TYPES = frozenset({"smallint", "integer", "bigint", "numeric", "real", "double precision"})


#: A boolean as PostgreSQL itself writes one: its output function's ``t``/``f``,
#: and the deparser's ``true``/``false``.
_BOOLEAN_SPELLINGS = {"t": True, "true": True, "f": False, "false": False}


def constant_type(written: str | None) -> str | None:
    """The type a constant of *written* is spelled in: canonical, its typmod dropped.

    A typmod does not change a constant's spelling — PostgreSQL stores ``1.5`` in
    a ``numeric(10,2)`` column's default as ``1.5`` — and an array keeps its
    dimensions, since ``'{1, 2}'`` is spelled by ``integer[]``, not ``integer``.
    """
    canonical = canonical_type(written)
    parsed = parse_type(canonical)
    if parsed is None:
        return canonical
    return parsed.name + "[]" * parsed.dimensions


def _literal(node: Any) -> str | None:
    """The text of the constant *node* holds; ``None`` for ``NULL`` or a bit string."""
    value = getattr(node, "val", None)
    if isinstance(value, _pg_ast.String):
        return value.sval
    if isinstance(value, _pg_ast.Integer):
        return str(value.ival)
    if isinstance(value, _pg_ast.Float):
        return value.fval
    if isinstance(value, _pg_ast.Boolean):
        return "true" if value.boolval else "false"
    return None


def _typed(literal: str, type_: str, constants: ConstantSpellings) -> Any:
    """The constant *literal* of *type_*, as *constants* spell it and its type reads it.

    A number type's constant is a number and a boolean's is ``true``/``false``,
    whichever way it was written; every other type's is a string. Only the type
    makes ``'123'`` a number: in a ``text`` column it is text.
    """
    spelled = constants.spell(literal, type_)
    if type_ in _NUMBER_TYPES and re.fullmatch(r"-?\d+(\.\d+)?", spelled):
        return _pg_ast.A_Const(isnull=False, val=_pg_ast.Float(fval=spelled))
    if type_ == "boolean" and spelled in _BOOLEAN_SPELLINGS:
        return _pg_ast.A_Const(
            isnull=False, val=_pg_ast.Boolean(boolval=_BOOLEAN_SPELLINGS[spelled])
        )
    return _pg_ast.A_Const(isnull=False, val=_pg_ast.String(sval=spelled))


class _TypedConstants(Visitor):
    """Replace every cast of a constant with the constant, spelled in the cast's type.

    PostgreSQL casts a literal wherever its type is not yet known — ``'x'`` in a
    ``text`` default is stored ``'x'::text``, and ``lower('ABC')`` is stored
    ``lower('ABC'::text)`` — so the cast is what the analyser added, not what the
    author wrote; what it says is the constant's type.
    """

    def __init__(self, constants: ConstantSpellings) -> None:
        self.constants = constants
        self.seen: set[tuple[str, str]] = set()

    def visit_TypeCast(self, _ancestors: Any, node: Any) -> Any:
        if not isinstance(node.arg, _pg_ast.A_Const):
            return None
        literal, type_ = _literal(node.arg), constant_type(type_name(node.typeName))
        if literal is None or type_ is None:
            return node.arg
        self.seen.add((literal, type_))
        return _typed(literal, type_, self.constants)


def _same_type(cast: Any, own: str | None) -> bool:
    return own is not None and constant_type(type_name(cast.typeName)) == own


def _comparable(
    text: str, column_type: str | None, constants: ConstantSpellings
) -> tuple[str | None, set[tuple[str, str]]]:
    """*text* as a comparable string, and the typed constants it holds.

    Read as a parse tree, never as text: every cast of a constant becomes the
    constant spelled in its type, an outer cast to the column's own type goes, a
    constant left at the top takes the column's type, and ``NULL`` is no default,
    because PostgreSQL stores none.
    """
    select: Any = pglast.parse_sql(f"SELECT {text}")[0].stmt
    own = constant_type(column_type)
    node = select.targetList[0].val
    while isinstance(node, _pg_ast.TypeCast) and _same_type(node, own):
        node = node.arg
    select.targetList[0].val = node
    typed = _TypedConstants(constants)
    typed(select)
    node = select.targetList[0].val
    if isinstance(node, _pg_ast.A_Const) and getattr(node, "isnull", False):
        return None, typed.seen
    literal = _literal(node) if isinstance(node, _pg_ast.A_Const) else None
    if literal is not None and own is not None:
        typed.seen.add((literal, own))
        node = _typed(literal, own, constants)
    return RawStream()(node), typed.seen


def typed_constants(text: str | None, column_type: str | None) -> set[tuple[str, str]]:
    """Each constant in *text* whose type is known, as ``(as written, type)``.

    A cast's constant is of the cast's type, and a constant at the top of a
    column's default of the column's. These are what ``server_constants`` asks a
    server to spell; text the parser rejects holds none it can name.
    """
    if text is None:
        return set()
    try:
        return _comparable(text, column_type, AS_WRITTEN)[1]
    except pglast.parser.ParseError:
        return set()


def same_value(
    old: str | None,
    new: str | None,
    *,
    slot: Slot,
    types: tuple[str | None, str | None],
    constants: ConstantSpellings | None = AS_WRITTEN,
) -> bool:
    """Whether two expressions in one *slot* are one value: the one comparison of two.

    With no *constants* both sides are one writer's spelling — two trees, or two
    databases — and are compared as written. Otherwise each side is read as a
    parse tree in its own column's type (*types*), its constants spelled by
    *constants*, so ``'x'`` and ``'x'::text`` are one value, ``'123'::text`` and
    ``123`` are one only while both columns are text, and ``'{"b": 1, "a":
    2}'::jsonb`` is the object PostgreSQL stored once the server spells it. Over
    24 defaults on PostgreSQL 18.4, comparing text agrees on 10 and this on all
    24, and on 20 more whose constants PostgreSQL re-spells once the server spells
    them; a side the parser rejects is compared as written.
    """
    del slot  # a default is the one slot compared by value so far
    if constants is None:
        return old == new
    return _comparable_or_text(old, types[0], constants) == _comparable_or_text(
        new, types[1], constants
    )


def _comparable_or_text(
    text: str | None, column_type: str | None, constants: ConstantSpellings
) -> tuple[str, str | None]:
    if text is None:
        return ("value", None)
    try:
        return ("value", _comparable(text, column_type, constants)[0])
    except pglast.parser.ParseError:
        return ("text", text)
