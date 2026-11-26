"""Schema differ for detecting database schema changes.

This module provides functionality to:
- Parse SQL DDL statements into structured schema models
- Compare two schemas and detect differences
- Generate migrations from schema diffs
"""

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Literal, NoReturn

from confiture.core.ddl_objects import DDLObject, pair_definitions, shape
from confiture.core.ddl_walk import (
    AS_WRITTEN,
    ConstantSpellings,
    same_value,
    tview_read_identities,
)
from confiture.core.linting.inventory import signatures_match
from confiture.core.linting.quoted_names import QuotedName
from confiture.core.relation_exclusion import Exclusion, leave_out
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
    DefinitionChange,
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
    SchemaDiff,
    SequenceAdded,
    SequenceDropped,
    TableAdded,
    TableDropped,
    TableRenamed,
    UniqueConstraintAdded,
    UniqueConstraintDropped,
)
from confiture.core.schema_identity import DEFAULT_SCHEMA, identifier_words
from confiture.core.schema_model import (
    ALL_PARITY_RULES,
    TVIEW_OPTIONS,
    Column,
    Constraint,
    Coverage,
    EnumType,
    Index,
    ObjectRef,
    OtherObject,
    Provenance,
    RelationKind,
    RelationName,
    Routine,
    SchemaModel,
    Sequence,
    Table,
    TView,
    parity_column,
    parity_constraint,
    parity_indexes,
    parity_routine,
    parity_tview,
    parity_view,
    ref_for,
)
from confiture.core.schema_read import SchemaRead, read_text
from confiture.core.sql_utils import comment_text
from confiture.core.type_lattice import same_type
from confiture.core.view_dependents import dependents, in_dependency_order
from confiture.exceptions import DifferError
from confiture.models.warnings import BuildWarning

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ComparisonPolicy:
    """How two schemas are compared, which follows from who wrote each side.

    Two trees are an author's twice: a table that vanished while a similar one
    appeared was renamed, an unnamed constraint is what it says, an expression is
    compared as written. A tree and a database are not: PostgreSQL rewrites what
    it stores (:data:`~confiture.core.schema_model.PARITY_NORMALISATIONS`), so
    every one of those rewrites is a rule of the comparison, and a database
    renames nothing by similarity. Two databases are both PostgreSQL's spelling,
    compared exactly.

    Attributes:
        name: Which of the four it is.
        renames: Whether a vanished and an appeared table or column are paired
            by similarity as one renamed.
        rules: The parity normalisations applied to both sides before an object
            is compared, each a key of ``PARITY_NORMALISATIONS``.
        author: The side an author wrote when the other is a database's. Its
            unnamed constraints and indexes are paired by what they say, whatever
            name PostgreSQL gave each — a name of PostgreSQL's own shape is not the
            only one it leaves: a renamed table keeps ``old_name_pkey``.
        constants: How the database side's server spells the tree's constants
            (:func:`~confiture.core.server_constants.server_constants`), which a
            comparison under ``analysed_expressions`` reads both sides' through.
        requires: The extensions each extension requires, as the database side's
            server knows them (:func:`~confiture.core.live_catalog.extension_requirements`).
            A tree that creates an extension holds what it requires once applied
            (``CREATE EXTENSION … CASCADE``), so a tree and a database compare it
            as held by both (:func:`held_by_requirement`).
    """

    name: Literal["author", "catalogued", "materialised", "exact"]
    renames: bool
    rules: frozenset[str]
    author: Literal["old", "new"] | None = None
    constants: ConstantSpellings = field(default=AS_WRITTEN, compare=False)
    requires: Mapping[str, frozenset[str]] = field(default_factory=dict, compare=False)

    @property
    def fidelity(self) -> Fidelity:
        """How closely an expression is compared under this policy (:data:`Fidelity`)."""
        return _FIDELITY[self.name]


#: How closely a comparison reads an expression — a default, a CHECK, an index key or
#: predicate, a view's query. ``as_written``: two trees, each as its author wrote it.
#: ``structural``: a tree and a database; a default compares as a value, its constants
#: spelled by the database's server, and every other expression only as existing.
#: ``materialised``: both sides as PostgreSQL stores them — the tree built into a
#: scratch database and read back — so every expression compares exactly.
Fidelity = Literal["as_written", "structural", "materialised"]

_FIDELITY: dict[str, Fidelity] = {
    "author": "as_written",
    "catalogued": "structural",
    "materialised": "materialised",
    "exact": "materialised",
}


#: Two trees: today's differ, renames detected, everything as written.
AUTHOR = ComparisonPolicy("author", renames=True, rules=frozenset())
#: A tree and a database, either way round: every parity rule, no fuzzy renames.
CATALOGUED = ComparisonPolicy("catalogued", renames=False, rules=ALL_PARITY_RULES)
#: A database and a tree built into a scratch database and read back
#: (``schema_sources.materialised_side``): both PostgreSQL's spelling, so what it
#: analyses — an expression, a view's query — is compared as stored. What the tree
#: decides and the catalog cannot say is still a rule: the names PostgreSQL gave
#: what the tree left unnamed, and a TVIEW option the tree does not pin.
MATERIALISED = ComparisonPolicy(
    "materialised",
    renames=False,
    rules=ALL_PARITY_RULES - {"analysed_expressions", "view_definitions", "standard_bodies"},
)
#: Two databases: both in PostgreSQL's spelling, nothing to normalise.
EXACT = ComparisonPolicy("exact", renames=False, rules=frozenset())


def policy_between(old: Provenance, new: Provenance) -> ComparisonPolicy:
    """The policy two sides are compared under, from who wrote each."""
    if old == new:
        return AUTHOR if old == "author" else EXACT
    return CATALOGUED


@dataclass(frozen=True)
class Side:
    """One side of a comparison: its model, its objects compared by definition, and its notes.

    ``model`` is what is compared structurally — tables, enum types, sequences —
    and says who wrote it (``model.source``), which decides the policy.
    ``objects`` are the ones compared by definition (#288) — views, routines,
    triggers and the rest — keyed by ``ObjectRef``, each with the definition and
    the ``CREATE`` a migration writes. ``warnings`` is what the read has to say
    that is not a change: two definitions of one object, resolved the way
    ``confiture build`` resolves them (#313). ``quoted`` lists every name that
    needs quotes, which :meth:`SchemaDiffer.compare_sides` refuses. ``dangling``
    holds each index written on a relation the tree had not declared when it ran
    (``SchemaRead.dangling_indexes``, #679); a database holds none. ``attached``
    is what each view, materialized view and TVIEW carries besides its definition —
    grants, comments, owner — as the statements that set it, keyed by identity: a
    tree's as it writes them (``SchemaRead.attached``, #765), a database's as its
    catalog holds them (``live_catalog.attached``, #787). ``requires`` is what each
    extension requires, from a database's server
    (:func:`~confiture.core.live_catalog.extension_requirements`).
    """

    model: SchemaModel = field(default_factory=SchemaModel)
    objects: Mapping[ObjectRef, list[DDLObject]] = field(default_factory=dict)
    warnings: list[BuildWarning] = field(default_factory=list)
    quoted: list[QuotedName] = field(default_factory=list)
    constants: ConstantSpellings = AS_WRITTEN
    dangling: Mapping[ObjectRef, tuple[Index, ...]] = field(default_factory=dict)
    attached: Mapping[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)
    requires: Mapping[str, frozenset[str]] = field(default_factory=dict)

    @classmethod
    def of(cls, read: SchemaRead, *, held: bool = False) -> Side:
        """The side a tree is: what it writes, its objects, and what its read had to say.

        *held* reads the tree as PostgreSQL holds it once applied
        (``SchemaRead.catalogued``: a partition with its parent's columns), the
        side a database is compared with.
        """
        model = read.catalogued if held else read.model
        return cls(
            model,
            read.declared.objects,
            read.warnings,
            read.quoted,
            dangling=read.dangling_indexes,
            attached=read.attached,
        )

    @property
    def tables(self) -> list[Table]:
        """The model's tables, in the order the tree declared them."""
        return list(self.model.tables.values())

    @property
    def enum_types(self) -> list[EnumType]:
        """The model's enum types, in the order the tree declared them."""
        return list(self.model.enum_types.values())

    @property
    def sequences(self) -> list[Sequence]:
        """The model's sequences, in the order the tree declared them."""
        return list(self.model.sequences.values())


def without(side: Side, exclusion: Exclusion) -> Side:
    """*side* without the relations *exclusion* names, and what it has to say about it (#767)."""
    kept = leave_out(exclusion, side.model, side.objects, side.dangling)
    return replace(
        side,
        model=kept.model,
        objects=kept.objects,
        dangling=kept.dangling,
        warnings=[*side.warnings, *kept.notes],
        quoted=[q for q in side.quoted if exclusion.keeps_name(q)],
    )


def held_by_requirement(
    old: Side, new: Side, requires: Mapping[str, frozenset[str]]
) -> tuple[Side, Side]:
    """*old* and *new*, each without an extension the other holds by requirement.

    ``CREATE EXTENSION pg_tviews CASCADE`` creates ``jsonb_delta`` too, and without
    ``CASCADE`` it refuses unless ``jsonb_delta`` is there: either way a tree that
    creates pg_tviews holds ``jsonb_delta`` once applied, whether it writes it or
    not. An extension one side holds and the other does not is the other's too when
    an extension the other holds requires it, directly or through another
    (*requires*); it is left out of the side that holds it, so neither is a change.
    An extension whose requirer is gone is no one's but its own, and compared.
    """
    if not requires:
        return old, new
    old_held, new_held = _extensions(old), _extensions(new)
    return (
        _without_extensions(old, (old_held - new_held) & _required_by(new_held, requires)),
        _without_extensions(new, (new_held - old_held) & _required_by(old_held, requires)),
    )


def in_requirement_order(
    changes: list[DefinitionChange], requires: Mapping[str, frozenset[str]]
) -> list[DefinitionChange]:
    """*changes*, each extension created after what it requires and dropped before it.

    ``change_order`` ranks every extension's creation alike, and every drop, so the
    order kept here is the order they run in: ``DROP EXTENSION`` of a required
    extension fails while its requirer is installed. Every other change keeps its place.
    """
    slots = [i for i, change in enumerate(changes) if change.ref.kind == "extension"]
    if not requires or len(slots) <= 1:
        return changes
    depths: dict[str, int] = {}

    def depth(name: str) -> int:
        """How many requirements deep *name* stands: 0 for one that requires none."""
        if name not in depths:
            depths[name] = 0  # PostgreSQL refuses a requirement cycle; this ends one.
            depths[name] = 1 + max((depth(r) for r in requires.get(name, ())), default=-1)
        return depths[name]

    def key(change: DefinitionChange) -> int:
        found = depth(change.ref.name)
        return -found if isinstance(change, ObjectDropped) else found

    ordered = list(changes)
    for slot, change in zip(slots, sorted((changes[i] for i in slots), key=key), strict=True):
        ordered[slot] = change
    return ordered


def _extensions(side: Side) -> set[str]:
    """The extensions *side* holds, by name: a statement or a model entry."""
    return {
        ref.name for ref in (*side.objects, *side.model.other_objects) if ref.kind == "extension"
    }


def _required_by(held: set[str], requires: Mapping[str, frozenset[str]]) -> set[str]:
    """Every extension one of *held* requires, directly or through another."""
    found: set[str] = set()
    pending = [name for held_name in held for name in requires.get(held_name, ())]
    while pending:
        name = pending.pop()
        if name not in found:
            found.add(name)
            pending.extend(requires.get(name, ()))
    return found


def _without_extensions(side: Side, names: set[str]) -> Side:
    if not names:
        return side

    def kept(ref: ObjectRef) -> bool:
        return not (ref.kind == "extension" and ref.name in names)

    others = {ref: obj for ref, obj in side.model.other_objects.items() if kept(ref)}
    return replace(
        side,
        model=replace(side.model, other_objects=others),
        objects={ref: objs for ref, objs in side.objects.items() if kept(ref)},
    )


def stated_side(model: SchemaModel, constants: ConstantSpellings = AS_WRITTEN) -> Side:
    """*model* as a side of the comparison: each object it holds stands for its own statement.

    For a reader asking what the model says — whether an object exists, what a TVIEW
    pins, what a routine's model holds — never a statement's text: each object is
    given a statement that carries nothing but its key, so the side is compared and
    never generated from. *constants* are how this side's server spells the other's
    (``server_constants``), when it is a database.
    """
    objects: dict[ObjectRef, list[DDLObject]] = defaultdict(list)
    for ref, overloads in model.routines.items():
        objects[ref] += [DDLObject(ref, "", "", r.signature_key) for r in overloads]
    for ref in (*model.views, *model.triggers, *model.tviews, *model.other_objects):
        objects[ref].append(DDLObject(ref, "", ""))
    return Side(model, objects, constants=constants)


def slot_side(section: str, statements: Mapping[ObjectRef, list[DDLObject]]) -> Side:
    """A side holding one slot of *section*'s objects, for a comparison of that slot alone.

    Each statement's ``definition`` is the slot's text — a view's deparsed query, a
    routine's normalised body — so two sides compared ``EXACT`` pair the objects
    the engine's way (a routine's overloads by signature, within its bucket) and
    call one *replaced* exactly when that text differs. What a body check asks is
    this comparison, restricted to its slot.
    """
    return Side(
        SchemaModel(coverage=Coverage.of({section: "definition"}), source="catalog"), statements
    )


def refuse_quoted_names(side: str, quoted: list[QuotedName]) -> None:
    """Refuse a side that gives a name that needs quotes (``DIFFER_403``, #487).

    confiture supports a name only as PostgreSQL writes it bare (#484), and the
    lint that reports one (``naming_003``, ``naming_004``) is not what
    generation runs. Refused here, such a name never reaches a generated
    statement, where a crafted one (``"v; DROP TABLE t; --"``) would be SQL.

    Raises:
        DifferError: ``DIFFER_403``, naming the first such name and how many there are.
    """
    if not quoted:
        return
    first = quoted[0]
    more = len(quoted) - 1
    others = f" (and {more} more)" if more else ""
    where = f" at {comment_text(first.file)}:{first.line}" if first.file else ""
    raise DifferError(
        f"The {side} schema names {first.kind} {comment_text(first.spelled)}{where}{others}, "
        "which needs quotes: confiture supports a name only as PostgreSQL writes it bare",
        error_code="DIFFER_403",
        resolution_hint=(
            f"Rename it so it needs no quotes, e.g. {comment_text(first.suggested)}; "
            "`confiture lint` lists every such name (naming_003, naming_004)"
        ),
    )


def _identity(schema: str | None, name: str) -> tuple[str, str]:
    """What makes two statements the same relation, by the inventory's rule.

    :data:`~confiture.core.schema_identity.DEFAULT_SCHEMA` for a statement that
    names none, so ``CREATE TABLE t`` and ``CREATE TABLE public.t`` are one table
    and ``tenant.t`` another — the same fold ``inventory.object_key`` and
    ``ddl_objects.ObjectRef`` apply. The default is imported rather than spelled
    ``"public"`` here: one default, one module.

    The identity is not the spelling. ``Table.qualified`` prints what the author
    wrote and never invents a qualifier; this decides only whether two
    statements are about one relation.
    """
    return schema or DEFAULT_SCHEMA, name


def _declares(model: SchemaModel, ref: ObjectRef) -> bool:
    """Whether *model* declares the relation *ref* keys: a table, a materialized view or a TVIEW."""
    return (
        ref in model.tables
        or ref_for("matview", ref.schema, ref.name) in model.views
        or ref_for("tview", ref.schema, ref.name) in model.tviews
    )


def undeclared(side: Side) -> dict[ObjectRef, tuple[Index, ...]]:
    """The indexes *side* writes on a relation it never declares: someone else's table (#679)."""
    return {ref: found for ref, found in side.dangling.items() if not _declares(side.model, ref)}


def misordered(side: Side) -> dict[ObjectRef, tuple[Index, ...]]:
    """The indexes *side* writes before the relation it declares them on: the build fails at each."""
    return {ref: found for ref, found in side.dangling.items() if _declares(side.model, ref)}


def refuse_undeclared_relations(old: Side, new: Side) -> None:
    """Refuse a desired state that indexes a relation it cannot have (``DIFFER_406``, #679).

    A desired state is whole: a relation it does not declare is one the
    migration drops. An index it writes on a relation the current side
    declares therefore contradicts it — the migration would drop the table and
    index it. Against a database, an index on a relation the database does
    not hold could not be created either. Only between two trees, neither of
    which declares the relation, is the index carried (``DIFFER_405``). An
    index written before the relation the desired state declares is one its
    build fails at.

    Raises:
        DifferError: ``DIFFER_406``, naming the first such index and its relation.
    """
    for ref in sorted(misordered(new), key=_object_sort_key):
        _refuse(
            new.dangling[ref][0],
            "the desired schema declares it only after the index, so its build fails there",
        )
    for ref, found in sorted(undeclared(new).items(), key=lambda item: _object_sort_key(item[0])):
        if _declares(old.model, ref):
            reason = "the current schema declares it, so the migration would drop it"
        elif old.model.source != "author":
            reason = "the database does not hold it, so the migration could not create the index"
        else:
            continue
        _refuse(found[0], f"the desired schema does not declare it, and {reason}")


def _refuse(index: Index, reason: str) -> NoReturn:
    raise DifferError(
        f"Index {comment_text(index.name or ', '.join(index.columns))} is on "
        f"{comment_text(index.table.qualified)}: {reason}",
        error_code="DIFFER_406",
        resolution_hint=(
            "Declare the relation in the desired schema, before the index — give the "
            "fragment's include_dirs entry a higher `order` than the entry that creates the "
            "relation (entries build by `order`, then by path; where an entry is listed "
            "sequences nothing) — or remove the index"
        ),
    )


def _misordered_warnings(side: Side) -> list[BuildWarning]:
    """``DIFFER_408``: an index the current tree writes before its relation, not compared.

    A committed ref cannot be reordered, so it is said rather than refused.
    """
    return [
        BuildWarning.of(
            "DIFFER_408",
            index=index.name or ", ".join(index.columns),
            table=index.table.qualified,
        )
        for ref in sorted(misordered(side), key=_object_sort_key)
        for index in side.dangling[ref]
    ]


def _assumed(change: SchemaChange) -> BuildWarning:
    """``DIFFER_405``: an index the migration carries onto a table neither tree declares."""
    assert isinstance(change, IndexAdded | IndexDropped)
    return BuildWarning.of(
        "DIFFER_405",
        index=change.index.name or ", ".join(change.index.columns),
        table=change.table.qualified,
        action="creates" if isinstance(change, IndexAdded) else "drops",
    )


def _merged_warnings(old_schema: Side, new_schema: Side) -> list[BuildWarning]:
    """Both sides' parse warnings, each said once.

    A duplicate present on both sides of a diff is one duplicate, not two: it is
    not a change, but it is a reason the comparison may be reading a tree the
    build does not produce, and saying so twice helps nobody.
    """
    merged: list[BuildWarning] = []
    for warning in (*old_schema.warnings, *new_schema.warnings):
        if warning not in merged:
            merged.append(warning)
    return merged


# ---------------------------------------------------------------------------
# When two of a table's own objects, or two column types, are one
# ---------------------------------------------------------------------------


def _object_identity(obj: Any, fields: tuple[str, ...]) -> tuple[Any, ...]:
    """What makes two of a table's own objects the same object.

    Its name, when the schema wrote one. PostgreSQL lets a constraint and an
    index go unnamed — ``pid INT REFERENCES b.parent(id)``, ``CREATE INDEX ON t
    (x)`` — and generates the name at apply time; two unnamed ones on a table are
    two objects, and a map keyed on ``""`` keeps one of them — #313's collapse,
    one field along. Unnamed is the common case: a column-level ``REFERENCES``
    is a foreign key (#315) and almost never carries a name.

    An unnamed object is therefore identified by what it *says*. Nothing here
    invents a name: the identity is internal to the comparison, and the DDL
    generated from it still writes no ``CONSTRAINT`` clause — PostgreSQL names it
    the same way it would have.
    """
    if obj.name:
        return (obj.name,)
    return _content_identity(obj, fields)


def _content_identity(obj: Any, fields: tuple[str, ...]) -> tuple[Any, ...]:
    """What *obj* says, as :func:`_object_identity` identifies an unnamed one."""
    return (
        "",
        *(
            tuple(value) if isinstance(value, list) else value
            for value in (getattr(obj, field) for field in fields)
        ),
    )


def _named_as(after: Any, before: Any) -> Any:
    """*after*, rebuilt in *before*'s place: an unnamed index takes the name it replaces.

    An index the tree leaves unnamed is paired by what it says with the one the
    database named; rebuilt, it must be created again, and an unnamed index
    cannot be written (``differ_sql._unnamed``) — dropped and never re-created
    would be worse than left as it was. A constraint keeps no name it was not
    given: PostgreSQL names it as it would the author's own.
    """
    if isinstance(after, Index) and after.name is None and before.name:
        return replace(after, name=before.name)
    return after


def _pair_by_content(
    unnamed: dict[tuple[Any, ...], list[tuple[Any, Any]]],
    named: dict[tuple[Any, ...], list[tuple[Any, Any]]],
    fields: tuple[str, ...],
) -> None:
    """Re-key each of *named*'s objects under what it says, where *unnamed* has one more saying it.

    *unnamed* is an author's side, whose unnamed objects PostgreSQL names at apply
    time; a name only *named* holds is that name, so the two are one object.
    """
    for key in [key for key in named if key[0] and key not in unnamed]:
        for entry in list(named[key]):
            content = _content_identity(entry[1], fields)
            if len(unnamed.get(content, [])) > len(named.get(content, [])):
                named[key].remove(entry)
                named[content].append(entry)
        if not named[key]:
            del named[key]


def _types_differ(old: Column, new: Column) -> bool:
    """Whether two columns declare different types, typmod included.

    By identity (``type_key``), through ``type_lattice.same_type`` — the one
    canonicaliser, whose own docstring states this case: *a column type must keep
    [typmods] or ``varchar(50)`` and ``varchar(100)`` compare equal*. Never by the
    spellings: ``int4`` and ``integer`` are one type whichever side wrote which.
    """
    return not same_type(old.type_key, new.type_key)


def _fields_differ(fields: tuple[str, ...]) -> Callable[[Any, Any], bool]:
    """Whether two objects paired by identity differ in any of *fields*."""
    return lambda old, new: any(getattr(old, f) != getattr(new, f) for f in fields)


def _built_otherwise(old: Index, new: Index) -> bool:
    """Whether one index under one name is built with another access method.

    A side that does not say how an index is built says nothing about it.
    """
    return None not in (old.method, new.method) and old.method != new.method


def _rebuilt(old: Index, new: Index) -> bool:
    """Whether one index under one name indexes something else, or is built otherwise.

    Its keys, uniqueness, ``NULLS NOT DISTINCT`` and predicate, each as the policy's
    rules leave it: under the structural tier an expression key or a predicate is
    only *one exists*. No statement changes ``NULLS NOT DISTINCT`` in place. An index
    a failed concurrent build left INVALID on one side only is rebuilt too.
    """
    rebuilt = _fields_differ(("columns", "unique", "nulls_not_distinct", "where"))
    # An INVALID index enforces and serves nothing, and `CREATE … IF NOT EXISTS`
    # skips it: the one remedy is to drop it and build it again (#689).
    return old.valid != new.valid or _built_otherwise(old, new) or rebuilt(old, new)


def _names(indexes: Iterable[Index]) -> frozenset[str]:
    """The names *indexes* were declared with."""
    return frozenset(index.name for index in indexes if index.name)


#: What tells two unnamed keys apart: their columns, and whether the key is
#: temporal — ``UNIQUE (id, valid)`` and ``UNIQUE (id, valid WITHOUT OVERLAPS)``
#: may sit side by side, and each pairs with its own (#604).
_KEY_IDENTITY = ("columns", "temporal")


def _says_otherwise(old: Constraint, new: Constraint) -> bool:
    """Whether one key-like constraint, paired by name, says something else (#501).

    Its columns; for a foreign key, the table it references, its referential
    actions, and the referenced columns when both sides list them — ``REFERENCES
    p`` with no list means the referenced key, which a database always spells
    out and a tree need not; when it is checked; whether ``NULL`` is a value of a
    unique key (``NULLS NOT DISTINCT``, which no ``ALTER`` changes in place);
    whether it is temporal (#604), which makes it an exclusion over a period; and
    whether it is enforced. A dropped, re-pointed or unenforced key lets rows exist
    that could not before.
    """
    return (
        old.columns != new.columns
        or old.nulls_not_distinct != new.nulls_not_distinct
        or _referenced(old.ref_table) != _referenced(new.ref_table)
        or bool(old.ref_columns and new.ref_columns and old.ref_columns != new.ref_columns)
        or (old.on_delete, old.on_update) != (new.on_delete, new.on_update)
        or old.deferrable != new.deferrable
        or old.temporal != new.temporal
        or old.enforced != new.enforced
    )


def _referenced(relation: RelationName | None) -> tuple[str, str] | None:
    return None if relation is None else relation.identity


def _same_default(old: Column, new: Column, policy: ComparisonPolicy) -> bool:
    """Whether *old* and *new* hold one default, as *policy* compares them.

    PostgreSQL stores a default analysed (``'x'`` as ``'x'::text``) and spells its
    constants its own way, so under the ``analysed_expressions`` rule a default is
    compared as a value (``ddl_walk.same_value``), its constants spelled by the
    database's server. A default the rules already set aside (a ``serial``'s own
    ``nextval``) stays set aside.
    """
    old_seen = parity_column(old, policy.rules).default
    new_seen = parity_column(new, policy.rules).default
    analysed = "analysed_expressions" in policy.rules
    return same_value(
        old.default if analysed and old_seen is not None else old_seen,
        new.default if analysed and new_seen is not None else new_seen,
        slot="default",
        types=(old.type_text or old.type_key, new.type_text or new.type_key),
        constants=policy.constants if analysed else None,
    )


def _object_sort_key(ref: Any) -> tuple[str, str, str, str]:
    """A stable order for object changes: kind, then schema, then name."""
    return (ref.kind, ref.schema, ref.name, str(ref.signature))


#: The section of the model each object kind is held in; every other kind is an
#: ``OtherObject``.
_SECTIONS: dict[str, str] = {
    "function": "routines",
    "procedure": "routines",
    "aggregate": "routines",
    "view": "views",
    "matview": "views",
    "trigger": "triggers",
    "tview": "tviews",
}


def _section(kind: str) -> str:
    return _SECTIONS.get(kind, "other_objects")


def held_by_definition(model: SchemaModel) -> set[ObjectRef]:
    """Every object *model* holds that is compared by definition, by its bucket."""
    return {*model.routines, *model.views, *model.triggers, *model.tviews, *model.other_objects}


def _routine(model: SchemaModel, ref: ObjectRef, obj: DDLObject) -> Routine | None:
    return next(
        (
            r
            for r in model.routines.get(ref, ())
            if signatures_match(obj.signature, r.signature_key)
        ),
        None,
    )


def _redefined(
    ref: ObjectRef,
    before: DDLObject,
    after: DDLObject,
    old: SchemaModel,
    new: SchemaModel,
    policy: ComparisonPolicy,
) -> bool:
    """Whether one object, paired on both sides, is defined differently.

    Two sides in one spelling compare the statements that create it. A tree and
    a database do not: PostgreSQL writes a routine's types, a view's query and a
    TVIEW's options its own way, so each side's model of the object is compared
    through the policy's rules — a routine by its body, language, volatility and
    security, never its spelling; a view by what the rules leave of it; a TVIEW by
    the options it pins. A kind the model holds by existence alone is the same
    object whenever both sides hold it.
    """
    section = _section(ref.kind)
    if section == "other_objects":
        return _other_redefined(old.other_objects.get(ref), new.other_objects.get(ref), policy)
    if not policy.rules:
        return before.definition != after.definition
    rules = policy.rules
    if section == "routines":
        old_routine, new_routine = _routine(old, ref, before), _routine(new, ref, after)
        if old_routine is None or new_routine is None:
            return False
        return parity_routine(old_routine, rules) != parity_routine(new_routine, rules)
    if section == "views":
        # A matview's indexes are compared as a table's are, not as its definition.
        old_view, new_view = (
            replace(old.views[ref], indexes=()),
            replace(new.views[ref], indexes=()),
        )
        return parity_view(old_view, rules) != parity_view(new_view, rules)
    if section == "tviews":
        return _tview_redefined(old.tviews[ref], new.tviews[ref], policy)
    return False


def _other_redefined(
    before: OtherObject | None, after: OtherObject | None, policy: ComparisonPolicy
) -> bool:
    """Whether an object no typed section holds is defined differently on the two sides.

    Only when both sides read what it is (``OtherObject.definition``): a database
    reads a schema or an extension by existence alone, and a domain, a type, a policy
    or a rule whole (#708). Under ``analysed_expressions`` the two are compared by
    shape — an analysed expression is present or not, as a table's CHECK is — and
    otherwise as written, which at the materialised tier is PostgreSQL's reading twice.
    """
    if before is None or after is None or before.definition is None or after.definition is None:
        return False
    if "analysed_expressions" in policy.rules:
        return shape(before.definition) != shape(after.definition)
    return before.definition != after.definition


def _compare_row_security(old: Table, new: Table) -> list[SchemaChange]:
    """One ``RowSecurityChanged`` when either row-level security switch differs."""
    before = (old.row_security, old.force_row_security)
    after = (new.row_security, new.force_row_security)
    if before == after:
        return []
    return [RowSecurityChanged(new.relation, *after, *before)]


def _carried_indexes(model: SchemaModel, ref: ObjectRef) -> tuple[Index, ...]:
    """The indexes a materialized view or a TVIEW is created with: none backs a constraint.

    A side may hold the relation's statement and no model entry for it (a slot side
    compares one slot of a view alone), or a TVIEW whose indexes were not read, and
    then it carries none.
    """
    held = model.tviews.get(ref) if ref.kind == "tview" else model.views.get(ref)
    found = getattr(held, "indexes", None) or ()
    return tuple(index for index in found if not index.backs_constraint)


def _dependents_rebuilt(changes: list[SchemaChange], old: Side, new: Side) -> list[SchemaChange]:
    """The views a column change is refused under, dropped and created again (#765).

    A column retyped or dropped while a view reads it is refused by PostgreSQL;
    each such view, and each view reading one of them, is dropped before any
    table is edited and created again from the new tree after. A view only the
    old tree defines is dropped by its own change, before these. The diff keeps
    each one's redefinition and index changes, which drift reports; a migration
    writes the recreate in their place (``change_order.apply_order``).
    """
    held = [(c.table.identity, c.column.folded) for c in changes if isinstance(c, ColumnDropped)]
    held += [
        (c.table.identity, column.folded)
        for c in changes
        if isinstance(c, ColumnTypeChanged)
        for column in (c.old, c.new)
    ]
    refs = [ref for ref in dependents(old.objects, held) if new.objects.get(ref)]
    if not refs:
        return []

    def carried(side: Side, other: Side, ref: ObjectRef) -> Dependent:
        """*ref* as *side* creates it, with what a drop of *other*'s takes and what *side* writes.

        Grants, comments and owner are not compared: a view created again keeps
        those the database held, then takes the ones *side* writes (#787).
        """
        identity = (ref.schema or DEFAULT_SCHEMA, ref.name)
        taken = (*other.attached.get(identity, ()), *side.attached.get(identity, ()))
        attached = tuple(dict.fromkeys(taken))
        return Dependent(side.objects[ref][-1], _carried_indexes(side.model, ref), attached)

    return [
        DependentsDropped(tuple(carried(old, new, ref) for ref in refs)),
        DependentsRecreated(
            tuple(carried(new, old, ref) for ref in in_dependency_order(new.objects, refs))
        ),
    ]


def _with_indexes(change: SchemaChange, old: SchemaModel, new: SchemaModel) -> SchemaChange:
    """*change*, carrying the indexes of the relation it creates or drops whole.

    A materialized view added, dropped or redefined, and a TVIEW added or dropped.
    A TVIEW redefined carries none: ``pg_tviews_create_or_replace()`` keeps a
    user's indexes, so their differences are index changes of their own.
    """
    if not isinstance(change, ObjectAdded | ObjectDropped | ObjectReplaced):
        return change
    ref = change.ref
    if ref.kind not in ("matview", "tview"):
        return change
    if isinstance(change, ObjectAdded):
        return replace(change, indexes=_carried_indexes(new, ref))
    if isinstance(change, ObjectDropped):
        return replace(change, indexes=_carried_indexes(old, ref))
    if ref.kind == "tview":
        return change
    return replace(
        change, old_indexes=_carried_indexes(old, ref), new_indexes=_carried_indexes(new, ref)
    )


#: How two indexes are one index: what pg_tviews compares before it adopts a
#: user's ``CREATE INDEX`` as its own.
_INDEX_SHAPE = ("columns", "unique", "method", "nulls_not_distinct", "where", "key_options")


def adopted_by_pg_tviews(
    author: TView, catalog: TView, rules: frozenset[str]
) -> tuple[tuple[Index, ...], tuple[Index, ...]]:
    """The *author*'s indexes on a TVIEW that are its own, and those pg_tviews skipped.

    pg_tviews reserves the names of the indexes it creates
    (``tviews.registry.managed_indexes``, read into *catalog*'s
    ``managed_indexes``). An index the author writes under one of those names and
    that is that index, as *rules* compare it, is adopted by pg_tviews: it leaves
    the comparison. One that is another index under that name was skipped — its
    ``CREATE INDEX IF NOT EXISTS`` met a name already taken — and is returned
    second. Every other index of the author's is returned first.
    """
    managed = {index.name: seen for index, seen in parity_indexes(catalog.managed_indexes, rules)}
    kept: list[Index] = []
    skipped: list[Index] = []
    for index, seen in parity_indexes(author.indexes or (), rules):
        own = managed.get(index.name)
        if own is None:
            kept.append(index)
        elif _fields_differ(_INDEX_SHAPE)(seen, own):
            skipped.append(index)
    return tuple(kept), tuple(skipped)


def _refuse_skipped(index: Index) -> NoReturn:
    raise DifferError(
        f"Index '{comment_text(index.name or '')}' on TVIEW {comment_text(index.table.qualified)} "
        "has the name of an index pg_tviews created on it, and is another index: pg_tviews "
        "skipped its CREATE INDEX, so the database does not hold it",
        error_code="DIFFER_410",
        resolution_hint=(
            "Rename the index in the schema: pg_tviews reserves the names of its own indexes "
            "on a TVIEW (tviews.registry.managed_indexes)"
        ),
    )


def _tview_redefined(old: TView, new: TView, policy: ComparisonPolicy) -> bool:
    """Whether one TVIEW, on both sides, is defined differently.

    Against an author's side, an option that side does not pin is pg_tviews' to
    choose, whatever the database holds (``tview_defaults``), and one it pins is
    compared as pinned, ``function_reads`` by identity, since the registry spells
    them its own way. With no author side, the rule's own reading decides. Its
    indexes are none of this: they are compared as a table's are.
    """
    # A TVIEW's indexes are compared as a table's are, not as its definition.
    old, new = replace(old, indexes=()), replace(new, indexes=())
    if policy.author is None:
        return parity_tview(old, policy.rules) != parity_tview(new, policy.rules)
    pins = old if policy.author == "old" else new
    unpinned = {key: None for key in TVIEW_OPTIONS if getattr(pins, key) is None}
    rules = policy.rules - {"tview_defaults"}
    return parity_tview(tview_read_identities(replace(old, **unpinned)), rules) != parity_tview(
        tview_read_identities(replace(new, **unpinned)), rules
    )


class SchemaDiffer:
    """Compares two schemas and says what changed.

    Example:
        >>> differ = SchemaDiffer()
        >>> diff = differ.compare("CREATE TABLE users (id INT);", "CREATE TABLE users (id INT, n TEXT);")
        >>> print(len(diff.changes))
        1
    """

    def parse_sql(self, sql: str) -> list[Table]:
        """The tables *sql* declares, in declaration order.

        Example:
            >>> differ = SchemaDiffer()
            >>> tables = differ.parse_sql("CREATE TABLE users (id INT PRIMARY KEY, name TEXT)")
            >>> print(len(tables))
            1
        """
        return self.parse_schema(sql).tables

    def parse_schema(self, sql: str) -> Side:
        """The side *sql* is: one read (``schema_read.read_text``), nothing parsed here.

        Non-DDL statements (INSERT, COPY, GRANT, …) declare nothing and are ignored.

        Raises:
            SchemaError: ``DIFFER_400`` when PostgreSQL rejects a statement: what it
                rejects is not a schema to diff.
        """
        if not sql or not sql.strip():
            return Side()
        return Side.of(read_text(sql))

    def compare(self, old_sql: str, new_sql: str) -> SchemaDiff:
        """Compare two trees given as text.

        Example:
            >>> differ = SchemaDiffer()
            >>> diff = differ.compare("CREATE TABLE users (id INT);", "CREATE TABLE users (id INT, name TEXT);")
            >>> print(len(diff.changes))
            1
        """
        return self.compare_reads(read_text(old_sql), read_text(new_sql))

    def compare_reads(self, old: SchemaRead, new: SchemaRead) -> SchemaDiff:
        """:meth:`compare`, over two trees already read — each read once, by file."""
        return self.compare_sides(Side.of(old), Side.of(new))

    def compare_sides(
        self,
        old: Side,
        new: Side,
        policy: ComparisonPolicy | None = None,
        *,
        exclude: Exclusion | None = None,
    ) -> SchemaDiff:
        """What changed from *old* to *new*: the one comparison of two schemas.

        Args:
            old: The schema before.
            new: The schema after.
            policy: How to compare them; by default the one their models'
                sources call for (:func:`policy_between`).
            exclude: The relations another tool owns (``diff.exclude``, #767),
                left out of both sides before anything is compared; what still
                depends on one is said (``DIFFER_411``).

        Raises:
            DifferError: ``DIFFER_403`` when either side names an object that needs quotes;
                ``DIFFER_406`` when *new* indexes a relation it does not declare and
                *old* declares, or, as a database, does not hold.
        """
        if exclude:
            old, new = without(old, exclude), without(new, exclude)
        refuse_quoted_names("old", old.quoted)
        refuse_quoted_names("new", new.quoted)
        refuse_undeclared_relations(old, new)
        if policy is None:
            policy = policy_between(old.model.source, new.model.source)
        if policy.rules and old.model.source != new.model.source:
            policy = replace(policy, author="old" if old.model.source == "author" else "new")
        if policy.rules:
            policy = replace(
                policy,
                constants=policy.constants | old.constants | new.constants,
                requires={**policy.requires, **old.requires, **new.requires},
            )
            old, new = held_by_requirement(old, new, policy.requires)

        changes = self._compare_tables(old.tables, new.tables, policy)
        unattached = self._compare_unattached_indexes(old, new)
        changes.extend(unattached)
        changes.extend(self._compare_enum_types(old.enum_types, new.enum_types))
        changes.extend(self._compare_sequences(old.sequences, new.sequences))
        # Objects compared by definition: views, routines and the rest (#288).
        objects, unwritable = self._compare_objects(old, new, policy)
        objects = in_requirement_order(objects, policy.requires)
        changes.extend(self._carrying(change, old.model, new.model, policy) for change in objects)
        whole = {c.ref for c in objects if c.ref.kind == "matview"}
        changes.extend(self._compare_matview_indexes(old.model, new.model, policy, whole))
        changes.extend(self._compare_tview_indexes(old.model, new.model, policy))
        changes.extend(_dependents_rebuilt(changes, old, new))
        return SchemaDiff(
            changes=changes,
            warnings=[
                *_merged_warnings(old, new),
                *_misordered_warnings(old),
                *unwritable,
                *map(_assumed, unattached),
            ],
        )

    # ------------------------------------------------------------------
    # Table comparison
    # ------------------------------------------------------------------

    def _compare_tables(
        self, old_tables: list[Table], new_tables: list[Table], policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Added, dropped, renamed and edited tables, paired by identity.

        The maps key on :func:`_identity`, never on a bare name: ``tenant.t`` and
        ``etl.t`` are two tables, and pairing one against the other would report
        a ``DROP COLUMN`` on a schema where nothing changed — a migration
        generated from a file rename (#313).

        What a change *prints* is ``Table.qualified``, the spelling the author
        wrote. Identity folds a missing schema; spelling never invents one.
        """
        changes: list[SchemaChange] = []
        old_map = {_identity(t.schema, t.name): t for t in old_tables}
        new_map = {_identity(t.schema, t.name): t for t in new_tables}

        old_only = set(old_map) - set(new_map)
        new_only = set(new_map) - set(old_map)

        # A renamed table is still compared: the rename is one change, and what
        # else the new table declares — columns, indexes, constraints — is more.
        renames = self._renamed_tables(old_only, new_only) if policy.renames else {}
        for old_key, new_key in renames.items():
            old_table, new_table = old_map[old_key], new_map[new_key]
            changes.append(TableRenamed(old_table, new_table))
            # Compared under its new name: every change after the rename runs
            # against a table that no longer answers to the old one.
            renamed = replace(old_table, name=new_table.name, schema=new_table.schema)
            changes.extend(self._compare_table(renamed, new_table, policy))
            old_only.discard(old_key)
            new_only.discard(new_key)

        changes.extend(TableDropped(old_map[key]) for key in sorted(old_only))
        changes.extend(TableAdded(new_map[key]) for key in sorted(new_only))

        for key in sorted(set(old_map) & set(new_map)):
            changes.extend(self._compare_table(old_map[key], new_map[key], policy))

        return changes

    def _compare_table(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """What changed inside one table: columns, indexes, every constraint kind, row security."""
        return [
            *self._compare_table_columns(old_table, new_table, policy),
            *self._compare_indexes(
                old_table.indexes, new_table.indexes, old_table.relation, policy
            ),
            *self._compare_foreign_keys(old_table, new_table, policy),
            *self._compare_check_constraints(old_table, new_table, policy),
            *self._compare_unique_constraints(old_table, new_table, policy),
            *self._compare_primary_keys(old_table, new_table, policy),
            *self._compare_exclusion_constraints(old_table, new_table, policy),
            *_compare_row_security(old_table, new_table),
        ]

    def _renamed_tables(
        self, old_keys: set[tuple[str, str]], new_keys: set[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """Pair a vanished table with an appeared one — **within one schema**.

        PostgreSQL's ``ALTER TABLE … RENAME TO`` takes a bare name and cannot
        move a table between schemas (``ALTER TABLE a.t RENAME TO a.t2`` is a
        syntax error; the operation that moves a table is ``SET SCHEMA``). A
        cross-schema pairing is therefore not a rename by construction.

        That is a grammatical separation, not a threshold: ``_similarity_score``
        scores ``tenant.tb_meter`` against ``etl.tb_meter`` at 0.6, which is
        exactly what it scores the real rename ``tenant.tb_a`` →
        ``tenant.tb_b``. No threshold tells those apart, so feeding qualified
        names to the fuzzy matcher invents a destructive ``RENAME_TABLE``.

        ``_detect_column_renames`` needs no equivalent: a column comparison is
        already scoped to one table.
        """
        renames: dict[tuple[str, str], tuple[str, str]] = {}
        old_schemas = {schema for schema, _ in old_keys}
        for schema in sorted(old_schemas & {schema for schema, _ in new_keys}):
            paired = self._detect_table_renames(
                sorted(name for s, name in old_keys if s == schema),
                sorted(name for s, name in new_keys if s == schema),
            )
            for old_name, new_name in paired.items():
                renames[schema, old_name] = (schema, new_name)
        return renames

    # ------------------------------------------------------------------
    # Objects compared by definition (#288)
    # ------------------------------------------------------------------

    def _compare_objects(
        self, old: Side, new: Side, policy: ComparisonPolicy
    ) -> tuple[list[DefinitionChange], list[BuildWarning]]:
        """Added, dropped and redefined objects, in a stable order — and what cannot be written.

        An object present on both sides whose definition differs is a ``REPLACE``:
        for a view or a routine that is the entire change a migration has to
        carry, and it is invisible to a structural comparison because nothing
        about the object's shape moved. Whether it differs is *policy*'s
        question (:func:`_redefined`).

        The keys are buckets, not identities, so each one's definitions are
        paired by ``pair_definitions`` rather than assumed to be one apiece. A
        kind either side did not read (``Coverage``) is not compared: its
        silence is not absence. An object a side's model holds with no statement
        (a database reads some kinds by existence alone) is the same object as
        the other side's, and when the other side has none, a ``DIFFER_404``
        warning rather than a change no statement can carry.
        """
        changes: list[DefinitionChange] = []
        unwritable: list[BuildWarning] = []
        old_held, new_held = held_by_definition(old.model), held_by_definition(new.model)
        refs = old.objects.keys() | new.objects.keys() | old_held | new_held
        for ref in sorted(refs, key=_object_sort_key):
            if not old.model.coverage.shared(new.model.coverage, _section(ref.kind)):
                continue
            before, after = old.objects.get(ref, []), new.objects.get(ref, [])
            unstated = [
                side
                for side, held, objs in (("old", old_held, before), ("new", new_held, after))
                if ref in held and not objs
            ]
            if unstated:
                if not (ref in old_held and ref in new_held):
                    unwritable.append(
                        BuildWarning.of(
                            "DIFFER_404",
                            kind=ref.kind.replace("_", " ").capitalize(),
                            identity=ref.display,
                            side=unstated[0],
                        )
                    )
                continue
            pairs, dropped, added = pair_definitions(before, after)
            changes.extend(ObjectAdded(ref, obj) for obj in added)
            changes.extend(ObjectDropped(ref, obj) for obj in dropped)
            changes.extend(
                ObjectReplaced(ref, b, a)
                for b, a in pairs
                if _redefined(ref, b, a, old.model, new.model, policy)
            )
        return changes, unwritable

    # ------------------------------------------------------------------
    # Table column comparison
    # ------------------------------------------------------------------

    def _detect_table_renames(
        self, old_names: Iterable[str], new_names: Iterable[str]
    ) -> dict[str, str]:
        """Detect renamed tables using fuzzy matching."""
        renames: dict[str, str] = {}
        for old_name in old_names:
            best_match = self._find_best_match(old_name, new_names)
            if best_match and self._similarity_score(old_name, best_match) > 0.5:
                renames[old_name] = best_match
        return renames

    def _compare_table_columns(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Compare columns between two versions of the same table."""
        changes: list[SchemaChange] = []

        table = old_table.relation
        # By the parser's spelling of each name, which is also what generated DDL
        # writes: an unquoted `UserId` is the column `userid`.
        old_col_map = {c.folded: c for c in old_table.columns}
        new_col_map = {c.folded: c for c in new_table.columns}

        old_col_names = set(old_col_map.keys())
        new_col_names = set(new_col_map.keys())

        renamed_columns = (
            self._detect_column_renames(
                sorted(old_col_names - new_col_names), sorted(new_col_names - old_col_names)
            )
            if policy.renames
            else {}
        )

        for old_name, new_name in renamed_columns.items():
            changes.append(ColumnRenamed(table, old_name, new_name))
            old_col_names.discard(old_name)
            new_col_names.discard(new_name)

        changes.extend(
            ColumnDropped(table, old_col_map[col_name])
            for col_name in sorted(old_col_names - new_col_names)
        )
        changes.extend(
            # In declaration order: ADD COLUMN appends, so a table whose new columns
            # come last ends up in the order the tree declares.
            ColumnAdded(table, column)
            for column in new_table.columns
            if column.folded in new_col_names - old_col_names
        )

        for col_name in sorted(old_col_names & new_col_names):
            old_col = old_col_map[col_name]
            new_col = new_col_map[col_name]
            changes.extend(self._compare_column_properties(table, old_col, new_col, policy))

        # Observed only where a database is a side: two trees that list a table's
        # columns in another order have not changed it, and no statement reorders one.
        old_order, new_order = tuple(old_col_map), tuple(new_col_map)
        observed = policy.fidelity != "as_written"
        if observed and set(old_order) == set(new_order) and old_order != new_order:
            changes.append(ColumnOrderChanged(table, old_order, new_order))

        return changes

    def _detect_column_renames(
        self, old_names: Iterable[str], new_names: Iterable[str]
    ) -> dict[str, str]:
        """Detect renamed columns using fuzzy matching."""
        renames: dict[str, str] = {}
        for old_name in old_names:
            best_match = self._find_best_match(old_name, new_names)
            if best_match and self._similarity_score(old_name, best_match) > 0.5:
                renames[old_name] = best_match
        return renames

    def _compare_column_properties(
        self, table: RelationName, old_col: Column, new_col: Column, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Compare properties of a column, each as *policy*'s rules see it.

        *table* is the table's **spelling**, what a finding prints and what
        generated DDL alters — never an identity. The two are separate fields on
        the model for the same reason ``SchemaObject.signature`` and
        ``signature_key`` are (#275). A change carries what each side wrote; the
        rules decide only whether there is one.
        """
        changes: list[SchemaChange] = []
        old_seen = parity_column(old_col, policy.rules)
        new_seen = parity_column(new_col, policy.rules)

        # Type change, typmod included: a `varchar(50)` widened to `varchar(100)`
        # is a change.
        if _types_differ(old_seen, new_seen):
            changes.append(ColumnTypeChanged(table, old_col, new_col))

        if old_seen.not_null != new_seen.not_null:
            changes.append(
                ColumnNullabilityChanged(table, old_col.folded, nullable=not new_col.not_null)
            )
        elif old_seen.not_null and old_seen.not_null_validated != new_seen.not_null_validated:
            changes.append(
                ColumnNotNullValidityChanged(
                    table, old_col.folded, validated=new_col.not_null_validated
                )
            )

        if not _same_default(old_col, new_col, policy):
            changes.append(
                ColumnDefaultChanged(table, old_col.folded, old_col.default, new_col.default)
            )

        return changes

    # ------------------------------------------------------------------
    # Index, FK, constraint, enum, sequence comparison helpers
    # ------------------------------------------------------------------

    def _compare_indexes(
        self,
        old_indexes: tuple[Index, ...],
        new_indexes: tuple[Index, ...],
        relation: RelationName,
        policy: ComparisonPolicy,
        relation_kind: RelationKind = "table",
        *,
        table_declared: bool = True,
    ) -> list[SchemaChange]:
        """Added, dropped and rebuilt indexes on one relation: the one index comparison.

        The variant carries the ``Index`` itself, not its name under a key two
        modules have to spell alike: a generator that misses the key takes its
        fallback and creates ``idx_{table}`` instead of the index the author
        declared. *relation_kind* names what the relation is, and
        *table_declared* is false for a table neither tree declares (#679).
        """
        kind = {"relation_kind": relation_kind, "table_declared": table_declared}
        return self._compare_named_objects(
            author=policy.author,
            old=parity_indexes(old_indexes, policy.rules, _names(new_indexes)),
            new=parity_indexes(new_indexes, policy.rules, _names(old_indexes)),
            added=partial(IndexAdded, **kind),
            dropped=partial(IndexDropped, **kind),
            table=relation,
            # The access method is part of what an index *is*: a btree and a hash
            # index on one column are two indexes.
            identity=("columns", "unique", "method"),
            differs=_rebuilt,
        )

    def _compare_unattached_indexes(self, old: Side, new: Side) -> list[SchemaChange]:
        """Indexes on a table neither tree declares (#679), compared as a table's are.

        Only between two trees: a database holds every index on a table it has.
        A table one side declares is that side's whole — added or dropped with
        the indexes it holds — so the other side's indexes on it add nothing.
        """
        if not old.model.source == new.model.source == "author":
            return []
        before_all, after_all = undeclared(old), undeclared(new)
        changes: list[SchemaChange] = []
        for ref in sorted(before_all.keys() | after_all.keys(), key=_object_sort_key):
            if any(_declares(side.model, ref) for side in (old, new)):
                continue
            before, after = before_all.get(ref, ()), after_all.get(ref, ())
            relation = (after or before)[0].table
            changes.extend(
                self._compare_indexes(before, after, relation, AUTHOR, table_declared=False)
            )
        return changes

    def _compare_matview_indexes(
        self,
        old: SchemaModel,
        new: SchemaModel,
        policy: ComparisonPolicy,
        whole: set[ObjectRef],
    ) -> list[SchemaChange]:
        """The indexes of each materialized view both sides hold, compared as a table's are.

        A matview added, dropped or redefined is in *whole*: its change carries its
        indexes, which are created with it, so none of them is a change of its own.
        A side that did not read views says nothing about a matview's indexes.
        """
        changes: list[SchemaChange] = []
        for ref in sorted(old.views.keys() & new.views.keys() - whole, key=_object_sort_key):
            changes.extend(self._matview_index_changes(old, new, ref, policy))
        return changes

    def _matview_index_changes(
        self, old: SchemaModel, new: SchemaModel, ref: ObjectRef, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """How the indexes of the materialized view *ref* differ: the one index comparison.

        Only for a matview both sides hold, materialized on both, read by both: a
        side that did not read views says nothing about a matview's indexes.
        """
        before, after = old.views.get(ref), new.views.get(ref)
        if before is None or after is None or not (before.materialized and after.materialized):
            return []
        if not old.coverage.shared(new.coverage, "views"):
            return []
        relation = RelationName(before.schema, before.name)
        return self._compare_indexes(
            before.indexes, after.indexes, relation, policy, relation_kind="matview"
        )

    def _carrying(
        self, change: SchemaChange, old: SchemaModel, new: SchemaModel, policy: ComparisonPolicy
    ) -> SchemaChange:
        """*change* with the indexes a matview it adds, drops or redefines carries.

        A redefined matview also carries how its indexes differ, compared as a
        paired matview's are: the recreate writes them whole, and a reader that
        asks about the indexes (drift) reads the difference.
        """
        change = _with_indexes(change, old, new)
        if not (isinstance(change, ObjectReplaced) and change.ref.kind == "matview"):
            return change
        found = self._matview_index_changes(old, new, change.ref, policy)
        return replace(
            change,
            index_changes=tuple(c for c in found if isinstance(c, IndexAdded | IndexDropped)),
        )

    def _compare_tview_indexes(
        self, old: SchemaModel, new: SchemaModel, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """The indexes of each TVIEW both sides hold, compared as a table's are.

        A TVIEW added or dropped carries its indexes on its own change; one
        redefined keeps them (``pg_tviews_create_or_replace()``), so its index
        differences are changes here. A side whose TVIEW indexes were not read
        (``None``) says nothing about them. Against a database, an author's index
        that is pg_tviews' own is its, and one pg_tviews skipped is refused
        (:func:`adopted_by_pg_tviews`).

        Raises:
            DifferError: ``DIFFER_410``, naming an author's index pg_tviews skipped.
        """
        if not old.coverage.shared(new.coverage, "tviews"):
            return []
        changes: list[SchemaChange] = []
        for ref in sorted(old.tviews.keys() & new.tviews.keys(), key=_object_sort_key):
            before, after = old.tviews[ref], new.tviews[ref]
            if before.indexes is None or after.indexes is None:
                continue
            if policy.author == "old":
                before = self._adopted(before, after, policy)
            elif policy.author == "new":
                after = self._adopted(after, before, policy)
            changes.extend(
                self._compare_indexes(
                    before.indexes or (),
                    after.indexes or (),
                    RelationName(before.schema, before.name),
                    policy,
                    relation_kind="tview",
                )
            )
        return changes

    @staticmethod
    def _adopted(author: TView, catalog: TView, policy: ComparisonPolicy) -> TView:
        """*author*'s TVIEW without the indexes pg_tviews adopted; refused for one it skipped."""
        kept, skipped = adopted_by_pg_tviews(author, catalog, policy.rules)
        if skipped:
            _refuse_skipped(skipped[0])
        return replace(author, indexes=kept)

    @staticmethod
    def _constraints(table: Table, kind: str, policy: ComparisonPolicy) -> list[tuple[Any, Any]]:
        """*table*'s constraints of *kind*, each paired with how *policy*'s rules see it."""
        return [
            (constraint, parity_constraint(table.name, constraint, policy.rules))
            for constraint in table.constraints_of(kind)
        ]

    def _compare_foreign_keys(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Detect added / dropped foreign keys."""
        return self._compare_named_objects(
            author=policy.author,
            old=self._constraints(old_table, "foreign_key", policy),
            new=self._constraints(new_table, "foreign_key", policy),
            added=ForeignKeyAdded,
            dropped=ForeignKeyDropped,
            table=old_table.relation,
            # Not the referenced columns: `REFERENCES p` means p's key, which a
            # database always spells out and a tree need not (`_says_otherwise`).
            identity=(*_KEY_IDENTITY, "ref_table"),
            differs=_says_otherwise,
        )

    def _compare_check_constraints(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Detect added / dropped check constraints."""
        return self._compare_named_objects(
            author=policy.author,
            old=self._constraints(old_table, "check", policy),
            new=self._constraints(new_table, "check", policy),
            added=CheckConstraintAdded,
            dropped=CheckConstraintDropped,
            table=old_table.relation,
            identity=("expression",),
            # The one kind whose body is compared, and the only one that can be:
            # the expression is `RawStream`'s rendering of the parsed predicate, so
            # two spellings of one predicate are one string. A foreign key's
            # referenced column list written on one side and left implicit on the
            # other is the same constraint spelled twice, and telling that apart
            # means resolving the parent's primary key — so reporting it would
            # generate a DROP CONSTRAINT for a constraint that did not change.
            # Its enforcement is compared too: PostgreSQL cannot alter a CHECK's,
            # so a CHECK that stops or starts being enforced is replaced.
            differs=_fields_differ(("expression", "enforced")),
        )

    def _compare_unique_constraints(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Detect added / dropped unique constraints."""
        return self._compare_named_objects(
            author=policy.author,
            old=self._constraints(old_table, "unique", policy),
            new=self._constraints(new_table, "unique", policy),
            added=UniqueConstraintAdded,
            dropped=UniqueConstraintDropped,
            table=old_table.relation,
            identity=_KEY_IDENTITY,
            differs=_says_otherwise,
        )

    def _compare_primary_keys(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Detect an added, dropped or re-keyed primary key."""
        return self._compare_named_objects(
            author=policy.author,
            old=self._constraints(old_table, "primary_key", policy),
            new=self._constraints(new_table, "primary_key", policy),
            added=PrimaryKeyAdded,
            dropped=PrimaryKeyDropped,
            table=old_table.relation,
            identity=_KEY_IDENTITY,
            differs=_says_otherwise,
        )

    def _compare_exclusion_constraints(
        self, old_table: Table, new_table: Table, policy: ComparisonPolicy
    ) -> list[SchemaChange]:
        """Detect added, dropped and changed EXCLUDE constraints.

        Compared whole, as a CHECK is: every part is the parser's rendering, so two
        spellings of one constraint are one, and PostgreSQL has no way to alter one
        in place — a change is its drop and its add.
        """
        parts = ("columns", "operators", "method", "where", "key_options")
        return self._compare_named_objects(
            author=policy.author,
            old=self._constraints(old_table, "exclusion", policy),
            new=self._constraints(new_table, "exclusion", policy),
            added=ExclusionConstraintAdded,
            dropped=ExclusionConstraintDropped,
            table=old_table.relation,
            identity=parts,
            differs=_fields_differ(parts),
        )

    def _compare_enum_types(
        self, old_enums: list[EnumType], new_enums: list[EnumType]
    ) -> list[SchemaChange]:
        """Detect added / dropped / changed enum types, paired by identity."""
        changes: list[SchemaChange] = []
        old_map = {_identity(e.schema, e.name): e for e in old_enums}
        new_map = {_identity(e.schema, e.name): e for e in new_enums}

        # By identity, as tables are: a `set` iterates in hash order, and a `str`
        # hash is randomised per process, so the same two trees listed their enum
        # types in a different order on every run.
        changes.extend(EnumTypeAdded(new_map[key]) for key in sorted(set(new_map) - set(old_map)))
        changes.extend(EnumTypeDropped(old_map[key]) for key in sorted(set(old_map) - set(new_map)))

        for key in sorted(set(old_map) & set(new_map)):
            old_vals = set(old_map[key].values)
            new_vals = set(new_map[key].values)
            if old_vals != new_vals:
                changes.append(
                    EnumValuesChanged(
                        old_map[key].qualified,
                        added=tuple(sorted(new_vals - old_vals)),
                        removed=tuple(sorted(old_vals - new_vals)),
                    )
                )

        return changes

    def _compare_sequences(
        self, old_seqs: list[Sequence], new_seqs: list[Sequence]
    ) -> list[SchemaChange]:
        """Detect added / dropped sequences, paired by identity."""
        changes: list[SchemaChange] = []
        old_map = {_identity(s.schema, s.name): s for s in old_seqs}
        new_map = {_identity(s.schema, s.name): s for s in new_seqs}

        changes.extend(SequenceAdded(new_map[key]) for key in sorted(set(new_map) - set(old_map)))
        changes.extend(SequenceDropped(old_map[key]) for key in sorted(set(old_map) - set(new_map)))

        return changes

    def _compare_named_objects(
        self,
        *,
        old: list[tuple[Any, Any]],
        new: list[tuple[Any, Any]],
        added: Callable[[RelationName, Any], SchemaChange],
        dropped: Callable[[RelationName, Any], SchemaChange],
        table: RelationName,
        identity: tuple[str, ...],
        differs: Callable[[Any, Any], bool] | None = None,
        author: Literal["old", "new"] | None = None,
    ) -> list[SchemaChange]:
        """Add/drop (and, where asked, replace) comparison for a table's own objects.

        *old* and *new* pair each object with how the policy's rules see it: the
        rules decide identity and change, the change carries what the side wrote.
        *identity* names the fields that tell two **unnamed** objects apart —
        see :func:`_object_identity`. *differs* says whether two objects paired
        under one identity are a change rather than a constant; a kind that
        passes none is compared by add and drop only.

        Two unnamed objects can say the same thing — under the catalogued policy
        every CHECK says ``<expression>`` — so each identity holds a list, paired
        in order: one more on a side is one added or dropped, never one collapsed
        into another. An *author* side's unnamed object is paired by what it
        says with the other side's under any name that side alone holds.

        Emitted in a stable order, and a changed object's drop immediately
        precedes its add: PostgreSQL has no ``ALTER CONSTRAINT``, so replacing one
        *is* the pair, and the pair is only valid in that order.
        """
        changes: list[SchemaChange] = []
        old_map: dict[tuple[Any, ...], list[tuple[Any, Any]]] = defaultdict(list)
        new_map: dict[tuple[Any, ...], list[tuple[Any, Any]]] = defaultdict(list)
        for found, pairs in ((old, old_map), (new, new_map)):
            for obj, seen in found:
                pairs[_object_identity(seen, identity)].append((obj, seen))
        if author is not None:
            _pair_by_content(
                *((old_map, new_map) if author == "old" else (new_map, old_map)), identity
            )
        keys = sorted(old_map.keys() | new_map.keys(), key=str)

        changes.extend(
            added(table, obj)
            for key in keys
            for obj, _ in new_map.get(key, [])[len(old_map.get(key, [])) :]
        )
        changes.extend(
            dropped(table, obj)
            for key in keys
            for obj, _ in old_map.get(key, [])[len(new_map.get(key, [])) :]
        )

        for key in keys:
            for (before, before_seen), (after, after_seen) in zip(
                old_map.get(key, []), new_map.get(key, []), strict=False
            ):
                if differs is not None and differs(before_seen, after_seen):
                    changes.append(dropped(table, before))
                    changes.append(added(table, _named_as(after, before)))

        return changes

    # ------------------------------------------------------------------
    # Fuzzy matching helpers
    # ------------------------------------------------------------------

    def _find_best_match(self, name: str, candidates: set[str]) -> str | None:
        """Find best matching name from candidates."""
        if not candidates:
            return None

        best_match = None
        best_score = 0.0

        for candidate in candidates:
            score = self._similarity_score(name, candidate)
            if score > best_score:
                best_score = score
                best_match = candidate

        return best_match

    def _similarity_score(self, name1: str, name2: str) -> float:
        """Calculate similarity score between two names (0.0 to 1.0).

        Uses multiple heuristics to detect renames:
        1. Common suffix/prefix patterns (e.g., "full_name" -> "display_name" = 0.5)
        2. Word-based similarity (e.g., "user_accounts" -> "user_profiles" = 0.5)
        3. Character-based Jaccard similarity
        """
        name1 = name1.lower()
        name2 = name2.lower()

        if name1 == name2:
            return 1.0

        name1_parts = list(identifier_words(name1))
        name2_parts = list(identifier_words(name2))

        if len(name1_parts) > 1 or len(name2_parts) > 1:
            if name1_parts[-1] == name2_parts[-1]:
                return 0.6
            if name1_parts[0] == name2_parts[0]:
                return 0.6

        name1_words = set(name1_parts)
        name2_words = set(name2_parts)
        common_words = name1_words & name2_words

        if common_words:
            return len(common_words) / len(name1_words | name2_words)

        name1_chars = set(name1)
        name2_chars = set(name2)
        common_chars = name1_chars & name2_chars

        if common_chars:
            return len(common_chars) / len(name1_chars | name2_chars)

        return 0.0
