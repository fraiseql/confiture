"""The one reader of a live database's schema: ``pg_catalog`` in, the schema model out.

``read(conn, schemas=…)`` answers in the types ``core/schema_model.py`` defines — the
same ones the lint inventory builds from DDL — so a table read live and the same
table read from its DDL can be compared as values, not reconciled by whoever
compares them. Before it, thirty-eight modules issued catalog SQL of their own and
the live side of ``confiture drift`` was a dict keyed by strings.

Where PostgreSQL answers in text, the text is read by the **same** code that reads
DDL: ``pg_get_constraintdef`` through ``ddl_walk.read_constraint``,
``pg_get_indexdef`` through ``ddl_walk.read_index``, ``format_type`` through
``ddl_walk.written_type``. One reader on both sides is what makes a parity test
meaningful rather than two readers agreeing by luck.

An index that exists only to back a PRIMARY KEY, UNIQUE or EXCLUDE constraint is read
and flagged (``Index.backs_constraint``): the DDL declares the constraint, never the
index, so it is never *extra* — but it still answers to its name.

Deliberately not read, each for a stated reason:

- objects an **extension** owns (``pg_depend.deptype = 'e'``) — they are the
  extension's, not the tree's;
- a sequence a **column** owns (``deptype`` ``a`` for ``serial``, ``i`` for an
  identity) — it is part of that column, and the tree never wrote it;
- a ``NOT NULL`` constraint row (PostgreSQL 18's ``contype = 'n'``) as a
  constraint — it is ``attnotnull``, read on the column, and its ``convalidated``
  is the column's ``not_null_validated``: a NOT NULL added ``NOT VALID`` sets
  ``attnotnull`` while the rows before it may be NULL. Before 18 there is no such
  row and ``attnotnull`` is the whole answer.

That list is :func:`read`'s, the model a tree is compared with. The listings
below it answer narrower questions — which relations, which schemas, every index
a table carries — and each docstring says what it keeps. Routines, views and
triggers are read into the model too (:func:`read` with ``routines`` / ``views``
/ ``triggers``, :func:`routine_of`, :func:`views`, :func:`triggers`): a routine's
argument types through the one signature canonicaliser, so a routine read live
and read from DDL are one routine by the same rule. :class:`RoutineRow` is the catalog row the introspector also
needs — argument names and modes, cost, comment — which the model does not hold.
A listing says whether an extension owns an object, or leaves it out on request,
because the callers disagree on purpose — a drift check asks what the *tree*
holds, an introspector what the *database* holds.
"""

import functools
import re
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Concatenate

import pglast
from pglast.stream import RawStream
from psycopg.pq import TransactionStatus

from confiture.core.ddl_objects import DDLObject, object_of, tview_object
from confiture.core.ddl_walk import (
    default_kind,
    function_reads,
    read_constraint,
    read_index,
    render_default,
    rendered_query,
    uncascaded_tables,
    written_type,
)
from confiture.core.ddl_walk import type_name as ddl_type_name
from confiture.core.schema_identity import DEFAULT_SCHEMA, quote_identifier
from confiture.core.schema_model import (
    DEFINED_OTHER_KINDS,
    TVIEW_OPTIONS,
    TVIEWS_SCHEMA,
    Column,
    Constraint,
    Coverage,
    EnumType,
    GeneratedKind,
    IdentityKind,
    Index,
    ObjectRef,
    OtherObject,
    RelationName,
    Routine,
    RoutineKind,
    SchemaModel,
    Table,
    Trigger,
    TView,
    View,
    Volatility,
    other_ref,
    ref_for,
    routine_ref,
    trigger_ref,
    tview_ref,
    view_ref,
)
from confiture.core.schema_model import Sequence as SequenceModel
from confiture.core.type_lattice import canonical_type, signature_from_type_names
from confiture.exceptions import ConfigurationError

if TYPE_CHECKING:
    import psycopg

#: An object an extension created.
_EXTENSION_OWNED = """
    EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = '{catalog}'::regclass AND d.objid = {oid} AND d.deptype = 'e'
    )
"""

#: Not an object an extension created.
_NOT_EXTENSION_OWNED = "NOT " + _EXTENSION_OWNED

#: Not a routine PostgreSQL created with another object: a range type's
#: constructors and its multirange's are recorded as the type's implicit
#: dependents, made and dropped with it, and no tree declares them.
_NOT_IMPLICIT_ROUTINE = """
    NOT EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'i'
    )
"""

#: The first object id ``initdb`` does not hand out (PostgreSQL's
#: ``FirstNormalObjectId``): an object below it — ``plpgsql``, ``pg_catalog``'s
#: own — came with the cluster, and no tree declares it.
_FIRST_USER_OID = 16384


#: The ``search_path`` every read that deparses runs under (#639). The deparsers
#: (``pg_get_viewdef``, ``pg_get_functiondef``, ``format_type``, …) qualify a name
#: only when the reading session's path would not find it, so a database or role
#: that sets its own path read the same stored object as another text. ``public``
#: is what a session that sets nothing sees: a database that sets no path reads as
#: it always did. Not ``"$user"``: that depends on who reads.
READ_PATH = DEFAULT_SCHEMA


@contextmanager
def read_path(conn: psycopg.Connection) -> Generator[None]:
    """Read under :data:`READ_PATH`, and give *conn* back with the path it came with.

    Set and restored through ``execute`` alone — a caller's connection may be any
    :class:`~confiture.core.connection.Connection` — and never ``SET LOCAL``, which
    is inert under autocommit and outlives the read inside a caller's transaction.
    A read whose transaction aborts leaves the restore to the caller's rollback,
    which undoes the ``SET`` with the rest.
    """
    row = conn.execute(t"SELECT current_setting('search_path')").fetchone()
    if row is None or row[0] == READ_PATH:
        yield
        return
    saved = row[0]
    conn.execute(t"SELECT set_config('search_path', {READ_PATH}, false)")
    try:
        yield
    finally:
        if conn.info.transaction_status != TransactionStatus.INERROR:
            conn.execute(t"SELECT set_config('search_path', {saved}, false)")


def reads_under_one_path[**P, R](
    reader: Callable[Concatenate[psycopg.Connection, P], R],
) -> Callable[Concatenate[psycopg.Connection, P], R]:
    """*reader*, run under :data:`READ_PATH` (:func:`read_path`); nested reads set it once."""

    @functools.wraps(reader)
    def under_one_path(conn: psycopg.Connection, *args: P.args, **kwargs: P.kwargs) -> R:
        with read_path(conn):
            return reader(conn, *args, **kwargs)

    return under_one_path


def _created(catalog: str, oid: str) -> str:
    """Neither an extension's object nor one ``initdb`` made: one the database's users created."""
    owned = _EXTENSION_OWNED.format(catalog=catalog, oid=oid)
    return f"{oid} >= {_FIRST_USER_OID} AND NOT {owned}"


#: Every object of the kinds no typed section holds, by the identity ``ddl_objects``
#: gives it: ``(kind, schema, name)`` — ``schema`` ``NULL`` for a kind that lives in
#: no schema, a policy or rule named ``table.name``. The kinds read whole are read
#: by :func:`_defined_others`; the rest by existence only.
_OTHER_OBJECTS = f"""
SELECT 'schema', NULL, n.nspname FROM pg_namespace n
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_namespace", "n.oid")}
UNION ALL
SELECT 'extension', NULL, e.extname FROM pg_extension e
WHERE {_created("pg_extension", "e.oid")}
UNION ALL
SELECT 'domain', n.nspname, t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE t.typtype = 'd' AND n.nspname = ANY(%(schemas)s) AND {_created("pg_type", "t.oid")}
UNION ALL
SELECT 'type', n.nspname, t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE (t.typtype = 'r'
       OR (t.typtype = 'c' AND EXISTS (
           SELECT 1 FROM pg_class c WHERE c.oid = t.typrelid AND c.relkind = 'c')))
  AND n.nspname = ANY(%(schemas)s) AND {_created("pg_type", "t.oid")}
UNION ALL
SELECT 'policy', n.nspname, c.relname || '.' || p.polname
FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_policy", "p.oid")}
UNION ALL
SELECT 'rule', n.nspname, c.relname || '.' || r.rulename
FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE r.rulename <> '_RETURN' AND n.nspname = ANY(%(schemas)s) AND {_created("pg_rewrite", "r.oid")}
UNION ALL
SELECT 'event_trigger', NULL, e.evtname FROM pg_event_trigger e
WHERE {_created("pg_event_trigger", "e.oid")}
UNION ALL
SELECT 'statistics', n.nspname, s.stxname
FROM pg_statistic_ext s JOIN pg_namespace n ON n.oid = s.stxnamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_statistic_ext", "s.oid")}
UNION ALL
SELECT 'foreign_table', n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'f' AND n.nspname = ANY(%(schemas)s) AND {_created("pg_class", "c.oid")}
UNION ALL
SELECT 'foreign_data_wrapper', NULL, w.fdwname FROM pg_foreign_data_wrapper w
WHERE {_created("pg_foreign_data_wrapper", "w.oid")}
UNION ALL
SELECT 'server', NULL, s.srvname FROM pg_foreign_server s
WHERE {_created("pg_foreign_server", "s.oid")}
UNION ALL
SELECT 'publication', NULL, p.pubname FROM pg_publication p
WHERE {_created("pg_publication", "p.oid")}
UNION ALL
SELECT 'conversion', n.nspname, c.conname
FROM pg_conversion c JOIN pg_namespace n ON n.oid = c.connamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_conversion", "c.oid")}
UNION ALL
SELECT 'operator_class', n.nspname, o.opcname
FROM pg_opclass o JOIN pg_namespace n ON n.oid = o.opcnamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_opclass", "o.oid")}
UNION ALL
SELECT 'operator_family', n.nspname, o.opfname
FROM pg_opfamily o JOIN pg_namespace n ON n.oid = o.opfnamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_opfamily", "o.oid")}
UNION ALL
SELECT 'access_method', NULL, a.amname FROM pg_am a
WHERE {_created("pg_am", "a.oid")}
"""


def _other_objects(
    conn: psycopg.Connection, schemas: Sequence[str]
) -> dict[ObjectRef, OtherObject]:
    """Every object of the kinds no typed section holds: by identity, and whole where it can.

    A domain, a composite or range type, a policy and a rule carry their definition
    (:data:`DEFINED_OTHER_KINDS`): the statement PostgreSQL's catalog says creates
    each, read through ``ddl_objects.object_of`` as a tree's statement is. Every
    other kind is held by existence alone.
    """
    found = (
        OtherObject(kind, schema or DEFAULT_SCHEMA, name)
        for kind, schema, name in conn.execute(_OTHER_OBJECTS, {"schemas": list(schemas)})
    )
    defined = _defined_others(conn, schemas)
    return {(ref := other_ref(obj)): replace(obj, definition=defined.get(ref)) for obj in found}


def _qualified(schema: str, name: str) -> str:
    return f"{quote_identifier(schema)}.{quote_identifier(name)}"


def _collate(schema: str | None, name: str | None) -> str:
    """A ``COLLATE`` clause, or nothing when the collation is the type's own."""
    return "" if name is None else f" COLLATE {_qualified(schema or DEFAULT_SCHEMA, name)}"


#: A domain: its base type, a collation other than the base type's, its default,
#: NOT NULL, and each CHECK by name. PostgreSQL 18 also writes NOT NULL as a
#: constraint (``contype 'n'``): ``typnotnull`` says it once.
_DOMAINS = f"""
SELECT n.nspname, t.typname, format_type(t.typbasetype, t.typtypmod),
       CASE WHEN t.typcollation NOT IN (0, b.typcollation) THEN cn.nspname END,
       CASE WHEN t.typcollation NOT IN (0, b.typcollation) THEN co.collname END,
       pg_get_expr(t.typdefaultbin, 0), t.typnotnull,
       ARRAY(SELECT k.conname FROM pg_constraint k
             WHERE k.contypid = t.oid AND k.contype = 'c' ORDER BY k.conname),
       ARRAY(SELECT pg_get_constraintdef(k.oid) FROM pg_constraint k
             WHERE k.contypid = t.oid AND k.contype = 'c' ORDER BY k.conname)
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
JOIN pg_type b ON b.oid = t.typbasetype
LEFT JOIN pg_collation co ON co.oid = t.typcollation
LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace
WHERE t.typtype = 'd' AND n.nspname = ANY(%(schemas)s) AND {_created("pg_type", "t.oid")}
"""

#: A composite type's attributes, in order, each with a collation other than its type's.
_COMPOSITES = f"""
SELECT n.nspname, t.typname,
       ARRAY(SELECT a.attname FROM pg_attribute a
             WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum),
       ARRAY(SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a
             WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum),
       ARRAY(SELECT cn.nspname FROM pg_attribute a
             JOIN pg_type at ON at.oid = a.atttypid
             LEFT JOIN pg_collation co
               ON co.oid = a.attcollation AND a.attcollation NOT IN (0, at.typcollation)
             LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace
             WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum),
       ARRAY(SELECT co.collname FROM pg_attribute a
             JOIN pg_type at ON at.oid = a.atttypid
             LEFT JOIN pg_collation co
               ON co.oid = a.attcollation AND a.attcollation NOT IN (0, at.typcollation)
             WHERE a.attrelid = t.typrelid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum)
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
JOIN pg_class c ON c.oid = t.typrelid AND c.relkind = 'c'
WHERE t.typtype = 'c' AND n.nspname = ANY(%(schemas)s) AND {_created("pg_type", "t.oid")}
"""

#: A range type: each option only where it is not what PostgreSQL would choose —
#: the subtype's default operator class, its own collation, no functions.
_RANGES = f"""
SELECT n.nspname, t.typname, format_type(r.rngsubtype, NULL),
       CASE WHEN NOT oc.opcdefault THEN ocn.nspname END,
       CASE WHEN NOT oc.opcdefault THEN oc.opcname END,
       CASE WHEN r.rngcollation NOT IN (0, st.typcollation) THEN cn.nspname END,
       CASE WHEN r.rngcollation NOT IN (0, st.typcollation) THEN co.collname END,
       canon_n.nspname, canon.proname, diff_n.nspname, diff.proname,
       mn.nspname, m.typname
FROM pg_range r
JOIN pg_type t ON t.oid = r.rngtypid
JOIN pg_namespace n ON n.oid = t.typnamespace
JOIN pg_type st ON st.oid = r.rngsubtype
JOIN pg_opclass oc ON oc.oid = r.rngsubopc
JOIN pg_namespace ocn ON ocn.oid = oc.opcnamespace
LEFT JOIN pg_collation co ON co.oid = r.rngcollation
LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace
LEFT JOIN pg_proc canon ON canon.oid = r.rngcanonical
LEFT JOIN pg_namespace canon_n ON canon_n.oid = canon.pronamespace
LEFT JOIN pg_proc diff ON diff.oid = r.rngsubdiff
LEFT JOIN pg_namespace diff_n ON diff_n.oid = diff.pronamespace
JOIN pg_type m ON m.oid = r.rngmultitypid
JOIN pg_namespace mn ON mn.oid = m.typnamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_type", "t.oid")}
"""

#: A policy: permissive or not, its command, its roles (``0`` is PUBLIC), its two
#: expressions as the catalog deparses them against its table.
_POLICIES = f"""
SELECT n.nspname, c.relname, p.polname, p.polpermissive, p.polcmd,
       0 = ANY(p.polroles),
       ARRAY(SELECT r.rolname FROM pg_roles r WHERE r.oid = ANY(p.polroles) ORDER BY r.rolname),
       pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid)
FROM pg_policy p
JOIN pg_class c ON c.oid = p.polrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND {_created("pg_policy", "p.oid")}
"""

_RULES = f"""
SELECT pg_get_ruledef(r.oid)
FROM pg_rewrite r
JOIN pg_class c ON c.oid = r.ev_class
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE r.rulename <> '_RETURN' AND n.nspname = ANY(%(schemas)s) AND {_created("pg_rewrite", "r.oid")}
"""

#: ``polcmd``'s letters, as ``CREATE POLICY … FOR`` spells them.
_POLICY_COMMANDS = {"*": "ALL", "r": "SELECT", "a": "INSERT", "w": "UPDATE", "d": "DELETE"}


def _domain_statement(row: tuple[Any, ...]) -> str:
    schema, name, base, coll_schema, collation, default, not_null, names, checks = row
    clauses = [f"CREATE DOMAIN {_qualified(schema, name)} AS {base}"]
    clauses.append(_collate(coll_schema, collation).strip())
    if default is not None:
        clauses.append(f"DEFAULT {default}")
    if not_null:
        clauses.append("NOT NULL")
    for check_name, check in zip(names, checks, strict=True):
        # A name PostgreSQL made up for an unnamed CHECK is no name, as a table's is.
        generated = re.fullmatch(rf"{re.escape(name)}_check\d*", check_name)
        named = "" if generated else f"CONSTRAINT {quote_identifier(check_name)} "
        clauses.append(named + check.removesuffix(" NOT VALID"))
    return " ".join(clause for clause in clauses if clause)


def _composite_statement(row: tuple[Any, ...]) -> str:
    schema, name, attributes, types, coll_schemas, collations = row
    columns = ", ".join(
        f"{quote_identifier(attribute)} {type_}{_collate(coll_schema, collation)}"
        for attribute, type_, coll_schema, collation in zip(
            attributes, types, coll_schemas, collations, strict=True
        )
    )
    return f"CREATE TYPE {_qualified(schema, name)} AS ({columns})"


def _default_multirange(name: str) -> str:
    """The name PostgreSQL gives a range type's multirange when none is written."""
    at = name.find("range")
    return f"{name[:at]}multirange{name[at + 5 :]}" if at >= 0 else f"{name}_multirange"


def _range_statement(row: tuple[Any, ...]) -> str:
    (schema, name, subtype, opc_schema, opclass, coll_schema, collation, canon_schema,
     canonical, diff_schema, diff, multi_schema, multirange) = row  # fmt: skip
    options = [f"SUBTYPE = {subtype}"]
    if opclass is not None:
        options.append(f"SUBTYPE_OPCLASS = {_qualified(opc_schema, opclass)}")
    if collation is not None:
        options.append(f"COLLATION = {_qualified(coll_schema, collation)}")
    if canonical is not None:
        options.append(f"CANONICAL = {_qualified(canon_schema, canonical)}")
    if diff is not None:
        options.append(f"SUBTYPE_DIFF = {_qualified(diff_schema, diff)}")
    if (multi_schema, multirange) != (schema, _default_multirange(name)):
        options.append(f"MULTIRANGE_TYPE_NAME = {_qualified(multi_schema, multirange)}")
    return f"CREATE TYPE {_qualified(schema, name)} AS RANGE ({', '.join(options)})"


def _policy_statement(row: tuple[Any, ...]) -> str:
    schema, table, name, permissive, command, public, roles, using, check = row
    grantees = (["PUBLIC"] if public else []) + [quote_identifier(role) for role in roles]
    text = (
        f"CREATE POLICY {quote_identifier(name)} ON {_qualified(schema, table)}"
        f" AS {'PERMISSIVE' if permissive else 'RESTRICTIVE'}"
        f" FOR {_POLICY_COMMANDS[command]} TO {', '.join(grantees)}"
    )
    if using is not None:
        text += f" USING ({using})"
    if check is not None:
        text += f" WITH CHECK ({check})"
    return text


def _defined_others(conn: psycopg.Connection, schemas: Sequence[str]) -> dict[ObjectRef, str]:
    """Each object of :data:`DEFINED_OTHER_KINDS` in *schemas*, as ``object_of`` defines it."""
    wanted = {"schemas": list(schemas)}
    texts = [_domain_statement(row) for row in conn.execute(_DOMAINS, wanted)]
    texts += [_composite_statement(row) for row in conn.execute(_COMPOSITES, wanted)]
    texts += [_range_statement(row) for row in conn.execute(_RANGES, wanted)]
    texts += [_policy_statement(row) for row in conn.execute(_POLICIES, wanted)]
    texts += [row[0] for row in conn.execute(_RULES, wanted)]
    defined: dict[ObjectRef, str] = {}
    for text in texts:
        obj = object_of(text, pglast.parse_sql(text)[0])
        if obj is not None:
            defined[obj.ref] = obj.definition
    return defined


#: The ``relkind`` letters of a table, partitioned or not.
TABLE_KINDS = ("r", "p")

#: What ``information_schema.tables`` lists, which is what "a table exists" has
#: meant to its callers: a table, a partitioned table, a view, a foreign table.
TABLE_LIKE = ("r", "p", "v", "f")

_RELATIONS = f"""
SELECT c.oid, n.nspname, c.relname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = ANY(%s)
  AND n.nspname = ANY(%s)
  AND {_NOT_EXTENSION_OWNED.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname
"""

#: Whether no ``NOT VALID`` NOT NULL covers the column (PostgreSQL 18's
#: ``contype = 'n'``; no row matches before 18, so every NOT NULL is validated).
_NOT_NULL_VALIDATED = """
NOT EXISTS (
    SELECT 1 FROM pg_constraint n
    WHERE n.conrelid = a.attrelid AND n.contype = 'n' AND n.conkey[1] = a.attnum
      AND NOT n.convalidated
)"""

_COLUMNS = f"""
SELECT
    a.attrelid,
    a.attname,
    format_type(a.atttypid, a.atttypmod),
    a.attnotnull,
    pg_get_expr(d.adbin, d.adrelid),
    a.attidentity,
    a.attgenerated,
    {_NOT_NULL_VALIDATED}
FROM pg_attribute a
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attrelid = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attrelid, a.attnum
"""

#: The referenced relation's schema and name ride along with a foreign key's
#: definition: ``pg_get_constraintdef`` qualifies it only when ``search_path`` would
#: not find it, so its spelling says where the *session* looks, not where the table is.
#: A constraint PostgreSQL clones onto each partition of a partitioned table
#: (``conparentid``), or a child holds only by inheritance (``conislocal`` false),
#: is the parent's, which the tree declares once, on the parent.
_CONSTRAINTS = """
SELECT k.conrelid, k.conname, pg_get_constraintdef(k.oid), rn.nspname, rc.relname
FROM pg_constraint k
LEFT JOIN pg_class rc ON rc.oid = k.confrelid
LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE k.conrelid = ANY(%s) AND k.contype IN ('p', 'u', 'c', 'f', 'x')
  AND k.conparentid = 0 AND k.conislocal
ORDER BY k.conrelid, k.conname
"""

#: Whether an index is usable (#689). A failed ``CREATE INDEX CONCURRENTLY`` leaves
#: it neither valid nor ready; a partitioned table's own index (``relkind 'I'``)
#: built ``ON ONLY`` is invalid by design until every partition's is attached, and
#: is read as valid.
_VALID = "(i.indisvalid AND i.indisready) OR ic.relkind = 'I'"

#: An index attached to a partitioned table's index (``pg_inherits``) is that
#: index's, as a cloned constraint is: the tree declares it once, on the parent.
#: The last column is pg_tviews' test of a TVIEW's user index: no constraint at all
#: uses the index — a foreign key elsewhere that references it included.
_INDEXES = f"""
SELECT
    i.indrelid,
    pg_get_indexdef(i.indexrelid),
    EXISTS (
        SELECT 1 FROM pg_constraint k
        WHERE k.conindid = i.indexrelid AND k.conrelid = i.indrelid
          AND k.contype IN ('p', 'u', 'x')
    ),
    {_VALID},
    EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid)
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
WHERE i.indrelid = ANY(%s)
  AND NOT EXISTS (SELECT 1 FROM pg_inherits h WHERE h.inhrelid = i.indexrelid)
ORDER BY i.indrelid, ic.relname
"""

_ENUMS = f"""
SELECT n.nspname, t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder)
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
JOIN pg_enum e ON e.enumtypid = t.oid
WHERE n.nspname = ANY(%s)
  AND {_NOT_EXTENSION_OWNED.format(catalog="pg_type", oid="t.oid")}
GROUP BY n.nspname, t.typname
ORDER BY n.nspname, t.typname
"""

_SEQUENCES = f"""
SELECT n.nspname, c.relname, s.seqstart, s.seqincrement, s.seqmin, s.seqmax
FROM pg_sequence s
JOIN pg_class c ON c.oid = s.seqrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s)
  AND {_NOT_EXTENSION_OWNED.format(catalog="pg_class", oid="c.oid")}
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype IN ('a', 'i')
  )
ORDER BY n.nspname, c.relname
"""

#: ``attidentity`` / ``attgenerated`` codes, as the catalog stores them.
_IDENTITY: dict[str, IdentityKind] = {"a": "always", "d": "by default"}
_GENERATED: dict[str, GeneratedKind] = {"s": "stored", "v": "virtual"}


def _expression(text: str) -> Any:
    """A catalog expression's parse node — so it is rendered the way DDL is."""
    select: Any = pglast.parse_sql(f"SELECT {text}")[0].stmt
    return select.targetList[0].val


def _type_nodes(types: list[str]) -> list[Any]:
    """``format_type`` output, read back through the parser that reads DDL."""
    if not types:
        return []
    columns = ", ".join(f"c{i} {spelled}" for i, spelled in enumerate(types))
    create: Any = pglast.parse_sql(f"CREATE TABLE t ({columns})")[0].stmt
    return [elt.typeName for elt in create.tableElts]


def _column(row: tuple[Any, ...], type_node: Any) -> Column:
    _relid, name, spelled, not_null, stored, identity, generated, validated = row
    generated_kind = _GENERATED.get(generated or "")
    expression = _expression(stored) if stored and not generated_kind else None
    return Column(
        name=name,
        folded=name,
        line=0,
        type_text=spelled,
        type_key=canonical_type(ddl_type_name(type_node)),
        raw_sql_type=written_type(type_node),
        not_null=bool(not_null),
        not_null_validated=bool(validated) or not not_null,
        default=render_default(expression) if expression is not None else None,
        default_kind=default_kind(expression) if expression is not None else None,
        identity=_IDENTITY.get(identity or ""),
        generated=RawStream()(_expression(stored)) if stored and generated_kind else None,
        generated_kind=generated_kind,
    )


def _constraint(
    name: str, definition: str, ref_schema: str | None = None, ref_name: str | None = None
) -> Constraint | None:
    """``pg_get_constraintdef``, read by the one constraint reader.

    A foreign key references the relation the catalog names, schema included,
    whatever ``search_path`` made the definition's text leave off.
    """
    alter: Any = pglast.parse_sql(
        f"ALTER TABLE t ADD CONSTRAINT {quote_identifier(name)} {definition}"
    )[0].stmt
    read = read_constraint(alter.cmds[0].def_)
    if not isinstance(read, Constraint):
        return None
    if read.kind == "foreign_key" and ref_schema and ref_name:
        return replace(read, ref_table=RelationName(ref_schema, ref_name))
    return read


#: Each table's ``ENABLE`` / ``FORCE ROW LEVEL SECURITY``.
_ROW_SECURITY = """
SELECT c.oid, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c WHERE c.oid = ANY(%s)
"""


def _with_primary_keys(columns: list[Column], constraints: list[Constraint]) -> tuple[Column, ...]:
    covered = {name for c in constraints if c.kind == "primary_key" for name in c.columns}
    return tuple(replace(c, primary_key=True) if c.folded in covered else c for c in columns)


def _tables(
    conn: psycopg.Connection, schemas: list[str], kinds: Sequence[str]
) -> tuple[dict[ObjectRef, Table], dict[ObjectRef, frozenset[str]]]:
    """The tables of *kinds* in *schemas*, and the names of each one's indexes a constraint uses."""
    relations = conn.execute(_RELATIONS, (list(kinds), schemas)).fetchall()
    oids = [oid for oid, _schema, _name in relations]
    rows: dict[int, list[tuple[Any, ...]]] = defaultdict(list)
    for row in conn.execute(_COLUMNS, (oids,)).fetchall():
        rows[row[0]].append(row)
    constraints: dict[int, list[Constraint]] = defaultdict(list)
    for relid, name, definition, ref_schema, ref_name in conn.execute(
        _CONSTRAINTS, (oids,)
    ).fetchall():
        read = _constraint(name, definition, ref_schema, ref_name)
        if read is not None:
            constraints[relid].append(read)
    indexes: dict[int, list[tuple[Any, bool, bool]]] = defaultdict(list)
    used: dict[int, set[str]] = defaultdict(set)
    for relid, definition, backs, valid, constrained in conn.execute(_INDEXES, (oids,)).fetchall():
        stmt: Any = pglast.parse_sql(definition)[0].stmt
        indexes[relid].append((stmt, bool(backs), bool(valid)))
        if constrained:
            used[relid].add(stmt.idxname)
    security = {
        oid: (bool(enabled), bool(forced))
        for oid, enabled, forced in conn.execute(_ROW_SECURITY, (oids,)).fetchall()
    }

    tables: dict[ObjectRef, Table] = {}
    for oid, schema, name in relations:
        columns = [
            _column(row, node)
            for row, node in zip(rows[oid], _type_nodes([r[2] for r in rows[oid]]), strict=True)
        ]
        index_models: list[Index] = [
            replace(
                read_index(stmt, table=RelationName(schema, name)),
                backs_constraint=backs,
                valid=valid,
            )
            for stmt, backs, valid in indexes[oid]
        ]
        tables[ref_for("table", schema, name)] = Table(
            name=name,
            schema=schema,
            columns=_with_primary_keys(columns, constraints[oid]),
            constraints=tuple(constraints[oid]),
            indexes=tuple(index_models),
            row_security=security[oid][0],
            force_row_security=security[oid][1],
        )
    constrained = {
        ref_for("table", schema, name): frozenset(used[oid]) for oid, schema, name in relations
    }
    return tables, constrained


def _with_indexes(
    tview: TView,
    managed: frozenset[str],
    table: Table | None,
    constrained: frozenset[str],
) -> TView:
    """*tview* holding the indexes on its table, as pg_tviews tells them apart.

    pg_tviews' own are those ``tviews.registry.managed_indexes`` names; the user's
    are every other one no constraint uses. Its table not read, they are not read.
    """
    if table is None:
        return replace(tview, indexes=None)
    return replace(
        tview,
        indexes=tuple(
            i for i in table.indexes if i.name not in managed and i.name not in constrained
        ),
        managed_indexes=tuple(i for i in table.indexes if i.name in managed),
    )


@reads_under_one_path
def read(
    conn: psycopg.Connection,
    *,
    schemas: Sequence[str],
    kinds: Sequence[str] = TABLE_KINDS,
    routines: bool = False,
    views: bool = False,
    triggers: bool = False,
    other_objects: bool = False,
) -> SchemaModel:
    """The schema the database holds in *schemas*, in the model DDL is read into.

    *kinds* are the ``relkind`` letters read as tables: a table and a partitioned
    table by default, which is what a tree declares with ``CREATE TABLE``. A
    caller that has always meant something else by "a table" says so —
    ``introspect`` reads ``('r',)``, the plugin's snapshot :data:`TABLE_LIKE`.

    *other_objects* reads every object of the kinds no typed section holds — a
    schema, an extension, a domain, a policy, … — that they exist (``Coverage``
    says ``existence``), and, for a domain, a composite or range type, a policy
    and a rule, what they are (``OtherObject.definition``, #708).

    *routines*, *views* and *triggers* read those too — each a query, and a
    view's a deparse per view — for the callers that compare them. An
    extension's own routines and views are left out, as its tables are.

    A pg_tviews TVIEW (#504) is always read as one object, whoever reads: its
    parts — the ``tv_*`` table and the backing view ``tviews.registry`` names —
    are left out of the tables and views, because they are the TVIEW's, and the
    triggers pg_tviews puts on a base table run its own functions and are never
    read as a user's. A ``v_<entity>`` view of the application's schema is the
    tree's own unless the registry names it.
    A database whose pg_tviews offers no read contract confiture knows is
    refused (``CONFIG_014``) rather than read as parts.
    """
    wanted = list(schemas)
    enum_types = {
        ref_for("type", schema, name): EnumType(name=name, schema=schema, values=tuple(labels))
        for schema, name, labels in conn.execute(_ENUMS, (wanted,)).fetchall()
    }
    sequences = {
        ref_for("sequence", schema, name): SequenceModel(
            name=name,
            schema=schema,
            start=start,
            increment=increment,
            min_value=minimum,
            max_value=maximum,
        )
        for schema, name, start, increment, minimum, maximum in conn.execute(
            _SEQUENCES, (wanted,)
        ).fetchall()
    }
    routine_models: dict[ObjectRef, list[Routine]] = defaultdict(list)
    if routines:
        for row in _catalog_routines(conn, wanted, kinds=_MODEL_PROKINDS):
            if not row.extension_owned:
                routine = routine_of(row)
                routine_models[routine_ref(routine)].append(routine)
    registered = _tviews(conn, wanted)
    parts = {oid for _tview, oid, _managed in registered}
    view_models = (
        {
            view_ref(view): view
            for view in _views(conn, wanted, extensions=False, indexes=True, skip=parts)
        }
        if views
        else {}
    )
    read_tables, constrained = _tables(conn, wanted, kinds)
    tview_models = {
        tview_ref(tview): _with_indexes(
            tview,
            managed,
            read_tables.get(ref := ref_for("table", tview.schema, tview.name)),
            constrained.get(ref, frozenset()),
        )
        for tview, _oid, managed in registered
    }
    tables = {
        ref: table
        for ref, table in read_tables.items()
        if ref_for("tview", ref.schema, ref.name) not in tview_models
    }
    return SchemaModel(
        tables=tables,
        enum_types=enum_types,
        sequences=sequences,
        routines={ref: tuple(found) for ref, found in routine_models.items()},
        views=view_models,
        triggers=({trigger_ref(t): t for t in _triggers(conn, wanted)} if triggers else {}),
        tviews=tview_models,
        other_objects=_other_objects(conn, wanted) if other_objects else {},
        source="catalog",
        coverage=Coverage.of(
            {
                **dict.fromkeys(("tables", "enum_types", "sequences", "tviews"), "definition"),
                **{
                    section: "definition"
                    for section, read in (
                        ("routines", routines),
                        ("views", views),
                        ("triggers", triggers),
                    )
                    if read
                },
                **({"other_objects": "existence"} if other_objects else {}),
            }
        ),
    )


# ---------------------------------------------------------------------------
# Probes: one fact about one object, for a caller that needs no whole model
# ---------------------------------------------------------------------------

_RELATION_EXISTS = f"""
SELECT EXISTS (
    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %s AND c.relname = %s AND c.relkind = ANY(%s)
      AND {_NOT_EXTENSION_OWNED.format(catalog="pg_class", oid="c.oid")}
)
"""

_SCHEMA_EXISTS = "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)"


_COLUMNS_OF = f"""
SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
       pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated,
       {_NOT_NULL_VALIDATED}
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""

_CONSTRAINT_EXISTS = """
SELECT EXISTS (
    SELECT 1 FROM pg_constraint k
    JOIN pg_class c ON c.oid = k.conrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %s AND c.relname = %s AND k.conname = %s
      AND (%s::text IS NULL OR k.contype = %s::"char")
)
"""

_INDEX_EXISTS = """
SELECT EXISTS (
    SELECT 1 FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_index i ON i.indexrelid = c.oid
    JOIN pg_class t ON t.oid = i.indrelid
    WHERE n.nspname = %s AND c.relname = %s AND (%s::text IS NULL OR t.relname = %s::text)
)
"""

_CONSTRAINTS_OF = """
SELECT k.conname, pg_get_constraintdef(k.oid), rn.nspname, rc.relname
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_class rc ON rc.oid = k.confrelid
LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE n.nspname = %s AND c.relname = %s AND k.contype IN ('p', 'u', 'c', 'f', 'x')
ORDER BY k.conname
"""

#: Every relation a column can belong to: tables, views, matviews, foreign tables.
_COLUMN_TYPES = """
SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod)
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE a.attnum > 0
  AND NOT a.attisdropped
  AND c.relkind IN ('r', 'p', 'm', 'v', 'f')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg_toast%'
"""

#: ``pg_constraint.contype`` by the model's constraint kind.
_CONTYPE = {
    "primary_key": "p",
    "unique": "u",
    "check": "c",
    "foreign_key": "f",
    "exclusion": "x",
}


def _scalar(conn: psycopg.Connection, sql: str, params: tuple[Any, ...]) -> Any:
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    return row[0] if row else None


def relation_exists(
    conn: psycopg.Connection, schema: str, name: str, kinds: Sequence[str] = TABLE_KINDS
) -> bool:
    """Whether *schema.name* exists as one of the ``relkind`` letters *kinds*."""
    return bool(_scalar(conn, _RELATION_EXISTS, (schema, name, list(kinds))))


def schema_exists(conn: psycopg.Connection, schema: str) -> bool:
    return bool(_scalar(conn, _SCHEMA_EXISTS, (schema,)))


_EXTENSIONS_AND_SCHEMAS = """
SELECT 'extension', extname FROM pg_extension
UNION ALL
SELECT 'schema', nspname FROM pg_namespace
"""


def extensions_and_schemas(conn: psycopg.Connection) -> frozenset[tuple[str, str]]:
    """Every extension and schema the database holds, as ``(kind, name)``.

    ``migrate up`` reads it before and after a migration's up: what appeared is
    what the up created (:class:`~confiture.core.created_by_up.Created`).
    """
    with conn.cursor() as cursor:
        cursor.execute(_EXTENSIONS_AND_SCHEMAS)
        return frozenset((kind, name) for kind, name in cursor.fetchall())


def constraint_exists(
    conn: psycopg.Connection, schema: str, table: str, name: str, kind: str | None = None
) -> bool:
    """Whether *table* carries a constraint called *name*, of the model *kind* if given."""
    contype = _CONTYPE[kind] if kind is not None else None
    return bool(_scalar(conn, _CONSTRAINT_EXISTS, (schema, table, name, contype, contype)))


def index_exists(
    conn: psycopg.Connection, schema: str, name: str, table: str | None = None
) -> bool:
    """Whether an index called *name* exists in *schema*, on *table* if given."""
    return bool(_scalar(conn, _INDEX_EXISTS, (schema, name, table, table)))


@reads_under_one_path
def constraints(conn: psycopg.Connection, schema: str, table: str) -> tuple[Constraint, ...]:
    """One table's constraints, read the way :func:`read` reads them."""
    with conn.cursor() as cursor:
        cursor.execute(_CONSTRAINTS_OF, (schema, table))
        rows = cursor.fetchall()
    read_back = (_constraint(*row) for row in rows)
    return tuple(c for c in read_back if c is not None)


@reads_under_one_path
def columns(conn: psycopg.Connection, schema: str, table: str) -> tuple[Column, ...]:
    """The columns of one relation, in order, read the way :func:`read` reads them."""
    with conn.cursor() as cursor:
        cursor.execute(_COLUMNS_OF, (schema, table))
        rows = cursor.fetchall()
    nodes = _type_nodes([row[1] for row in rows])
    return tuple(_column((None, *row), node) for row, node in zip(rows, nodes, strict=True))


@reads_under_one_path
def column(conn: psycopg.Connection, schema: str, table: str, name: str) -> Column | None:
    return next((c for c in columns(conn, schema, table) if c.folded == name), None)


@reads_under_one_path
def column_types(conn: psycopg.Connection) -> dict[str, str]:
    """``schema.table.column`` (case-folded) → ``format_type``, for every user relation."""
    with conn.cursor() as cursor:
        cursor.execute(_COLUMN_TYPES)
        rows = cursor.fetchall()
    return {f"{s}.{t}.{c}".lower(): spelled for s, t, c, spelled in rows}


def relations(
    conn: psycopg.Connection, schemas: Sequence[str], kinds: Sequence[str] = TABLE_KINDS
) -> list[tuple[str, str]]:
    """``(schema, name)`` of every relation of the ``relkind`` letters *kinds* in *schemas*.

    The relations :func:`read` would read, named and nothing more — for a caller
    that counts or lists them and would otherwise pay for every column's parse.
    """
    rows = conn.execute(_RELATIONS, (list(kinds), list(schemas))).fetchall()
    return [(schema, name) for _oid, schema, name in rows]


#: Every name ``pg_class`` holds — table, index, sequence, view, matview, foreign
#: table, composite type, an extension's own — outside the TOAST and temporary
#: namespaces: the names a ``CREATE … IF NOT EXISTS`` finds taken.
_EVERY_RELATION = """
SELECT n.nspname, c.relname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname <> 'pg_toast' AND n.nspname !~ '^pg_(toast_)?temp_'
"""


def relation_names(conn: psycopg.Connection) -> frozenset[tuple[str, str]]:
    """``(schema, name)`` of every relation of every kind, as the catalog holds them.

    What a migration's ``CREATE TABLE IF NOT EXISTS`` would find already there:
    any ``pg_class`` entry of that name makes it skip, whatever its kind.
    """
    return frozenset((schema, name) for schema, name in conn.execute(_EVERY_RELATION).fetchall())


def current_schema(conn: psycopg.Connection) -> str | None:
    """Where an unqualified ``CREATE`` lands for this session: ``current_schema()``.

    Read under the session's own ``search_path`` (never :data:`READ_PATH`): it is
    that path's answer that is asked. ``None`` when the path names no existing schema.
    """
    row = conn.execute(t"SELECT current_schema()").fetchone()
    return None if row is None else row[0]


#: The relations named in the two arrays: each one's kind, owner and comment (a
#: literal PostgreSQL quoted).
_OWNED = """
SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner),
       quote_literal(obj_description(c.oid, 'pg_class'))
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN unnest(%s::text[], %s::text[]) AS wanted(schema_name, relation_name)
  ON wanted.schema_name = n.nspname AND wanted.relation_name = c.relname
ORDER BY n.nspname, c.relname
"""

#: Each privilege granted on those relations to a role other than the owner:
#: ``NULL`` for ``PUBLIC``.
_GRANTED = """
SELECT n.nspname, c.relname,
       CASE a.grantee WHEN 0 THEN NULL ELSE pg_get_userbyid(a.grantee) END,
       a.privilege_type, a.is_grantable
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN unnest(%s::text[], %s::text[]) AS wanted(schema_name, relation_name)
  ON wanted.schema_name = n.nspname AND wanted.relation_name = c.relname
CROSS JOIN LATERAL aclexplode(c.relacl) a
WHERE a.grantee <> c.relowner
ORDER BY 1, 2, 3 NULLS FIRST, 5, 4
"""

#: How ``ALTER``, ``COMMENT ON`` and ``GRANT … ON`` name a relation of each ``relkind``.
_RELATION_KEYWORDS = {"v": "VIEW", "m": "MATERIALIZED VIEW", "r": "TABLE"}


def attached(
    conn: psycopg.Connection, relations: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], tuple[str, ...]]:
    """What a ``DROP`` of each of *relations* takes with it: its owner, comment and grants (#787).

    Keyed ``(schema, name)``, each as the statement that sets it again:
    ``ALTER … OWNER TO``, ``COMMENT ON … IS``, one ``GRANT`` per grantee, in the
    order ``pg_dump`` writes them. A relation's owner holds its own privileges,
    so a grant to the owner is not written. None of it is compared: it is what a
    migration that drops a view to create it again writes after, as a tree's
    ``SchemaRead.attached`` is.
    """
    wanted = list(relations)
    names = ([schema for schema, _ in wanted], [name for _, name in wanted])
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    for schema, name, kind, owner, comment in conn.execute(_OWNED, names).fetchall():
        keyword = _RELATION_KEYWORDS.get(kind, "TABLE")
        relation = _qualified(schema, name)
        found[(schema, name)].append(
            f"ALTER {keyword} {relation} OWNER TO {quote_identifier(owner)};\n"
        )
        if comment is not None:
            found[(schema, name)].append(f"COMMENT ON {keyword} {relation} IS {comment};\n")
    grants: dict[tuple[str, str, str | None, bool], list[str]] = defaultdict(list)
    for schema, name, grantee, privilege, grantable in conn.execute(_GRANTED, names).fetchall():
        grants[(schema, name, grantee, grantable)].append(privilege)
    for (schema, name, grantee, grantable), privileges in grants.items():
        to = "PUBLIC" if grantee is None else quote_identifier(grantee)
        found[(schema, name)].append(
            f"GRANT {', '.join(privileges)} ON {_qualified(schema, name)} TO {to}"
            + (" WITH GRANT OPTION" if grantable else "")
            + ";\n"
        )
    return {key: tuple(statements) for key, statements in found.items()}


#: Every schema the current role can use: the rule ``information_schema.schemata``
#: applies, so a schema the role could not drop or read is not listed.
_SCHEMAS = """
SELECT n.nspname
FROM pg_namespace n
WHERE pg_has_role(n.nspowner, 'USAGE') OR has_schema_privilege(n.oid, 'CREATE, USAGE')
ORDER BY n.nspname
"""

#: PostgreSQL's own namespaces; every session's temporary ones are named by prefix.
_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema", "pg_toast"})
_SESSION_SCHEMA_PREFIXES = ("pg_temp_", "pg_toast_temp_")


def schemas(conn: psycopg.Connection) -> list[str]:
    """Every schema the current role can use, PostgreSQL's own included, by name."""
    return [row[0] for row in conn.execute(_SCHEMAS).fetchall()]


def user_schemas(conn: psycopg.Connection) -> list[str]:
    """The schemas of :func:`schemas` that PostgreSQL did not make, by name."""
    return [
        name
        for name in schemas(conn)
        if name not in _SYSTEM_SCHEMAS and not name.startswith(_SESSION_SCHEMA_PREFIXES)
    ]


#: Every index on a table, a partitioned table or a materialized view — the ones
#: backing a constraint included, which :func:`read` flags. This is the set
#: ``pg_indexes`` lists.
_ALL_INDEXES = f"""
SELECT n.nspname, t.relname, pg_get_indexdef(i.indexrelid), {_VALID}
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname = ANY(%s)
  AND t.relkind IN ('r', 'p', 'm')
  AND ic.relkind IN ('i', 'I')
ORDER BY n.nspname, t.relname, ic.relname
"""


@reads_under_one_path
def indexes(conn: psycopg.Connection, schemas: Sequence[str]) -> dict[ObjectRef, tuple[Index, ...]]:
    """Every index in *schemas*, by the table it is on, a constraint's own included.

    Read by the one index reader :func:`read` uses; each index's ``table`` is the
    relation's schema and name.
    """
    found: dict[ObjectRef, list[Index]] = defaultdict(list)
    rows = conn.execute(_ALL_INDEXES, (list(schemas),)).fetchall()
    for schema, table, definition, valid in rows:
        stmt = pglast.parse_sql(definition)[0].stmt
        found[ref_for("table", schema, table)].append(
            replace(read_index(stmt, table=RelationName(schema, table)), valid=bool(valid))
        )
    return {ref: tuple(found_on) for ref, found_on in found.items()}


@reads_under_one_path
def invalid_indexes(conn: psycopg.Connection, schemas: Sequence[str]) -> set[tuple[str, str]]:
    """``(schema, name)`` of every index in *schemas* a failed concurrent build left INVALID (#689).

    Names as the catalog holds them, case kept: what a statement naming one resolves to.
    """
    return {
        (index.table.schema or "", index.name)
        for found in indexes(conn, schemas).values()
        for index in found
        if not index.valid and index.name
    }


# ---------------------------------------------------------------------------
# Views, triggers and routines
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoutineRow:
    """A ``pg_proc`` row, the catalog's letters kept as the catalog writes them.

    ``kind`` is ``prokind`` (``f`` function, ``p`` procedure, ``a`` aggregate,
    ``w`` window) and ``volatility`` ``provolatile``. ``arg_types`` spells every
    argument, ``OUT`` and ``TABLE`` ones included, in order, and ``arg_names`` /
    ``arg_modes`` run alongside it — empty when the catalog stores none, which for
    ``arg_modes`` means every argument is ``IN``. ``input_types`` are the
    arguments that decide which overload a call reaches, and
    ``identity_arguments`` is ``pg_get_function_identity_arguments`` — the text
    an ``ALTER FUNCTION name(…)`` names the routine by. ``result`` is
    ``pg_get_function_result``: ``None`` for a procedure.
    """

    oid: int
    schema: str
    name: str
    kind: str
    volatility: str
    language: str
    result: str | None
    returns_set: bool
    source: str | None
    standard_body: bool
    cost: float
    arg_names: tuple[str, ...]
    arg_modes: tuple[str, ...]
    arg_types: tuple[str, ...]
    input_types: tuple[str, ...]
    identity_arguments: str
    comment: str | None
    security_definer: bool
    config: tuple[str, ...]
    extension_owned: bool

    @property
    def search_path_pinned(self) -> bool:
        """Whether ``proconfig`` holds a ``search_path=…`` entry.

        ``SET search_path = value`` and ``SET search_path FROM CURRENT`` both
        write one; ``RESET`` and ``SET DEFAULT`` do not — so the prefix is the
        test, matching the static reading of a ``CREATE FUNCTION``.
        """
        return any(entry.startswith("search_path=") for entry in self.config)


#: ``pg_get_viewdef`` runs only when asked for: a deparse per view is the
#: expensive half of the query, and an existence check does not need it.
_VIEWS = f"""
SELECT c.oid,
       n.nspname,
       c.relname,
       c.relkind = 'm',
       CASE WHEN %s THEN pg_get_viewdef(c.oid, true) END,
       {_EXTENSION_OWNED.format(catalog="pg_class", oid="c.oid")}
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('v', 'm')
  AND n.nspname = ANY(%s)
ORDER BY n.nspname, c.relname
"""

# `NOT tgisinternal` is load-bearing: a FOREIGN KEY creates internal triggers on
# both tables, and reporting those would put two items on every FK in the schema.
# A trigger that runs a pg_tviews function is the TVIEW's refresh machinery,
# created by the extension on each base table (#504), never the tree's. Only
# pg_tviews': a user may declare a trigger on another extension's function.
_TRIGGERS_WHERE = """
FROM pg_trigger t
JOIN pg_class c ON c.oid = t.tgrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT t.tgisinternal
  AND n.nspname = ANY(%s)
  AND NOT EXISTS (
    SELECT 1 FROM pg_depend d JOIN pg_extension e ON e.oid = d.refobjid
    WHERE d.classid = 'pg_proc'::regclass AND d.objid = t.tgfoid
      AND d.deptype = 'e' AND e.extname = 'pg_tviews'
  )
ORDER BY n.nspname, c.relname, t.tgname
"""
_TRIGGERS = "SELECT n.nspname, c.relname, t.tgname" + _TRIGGERS_WHERE
_TRIGGER_DEFINITIONS = "SELECT pg_get_triggerdef(t.oid)" + _TRIGGERS_WHERE

#: The release a database runs: ``extversion`` is pg_tviews' own version from
#: 0.1.0-beta.20 on (every earlier beta said ``0.1.0``).
_PG_TVIEWS = "SELECT extversion FROM pg_extension WHERE extname = 'pg_tviews'"

#: The read contracts confiture reads: ``tviews.registry``, its ``options`` keys, and
#: what ``pg_tviews_create_or_replace()`` takes and returns. pg_tviews bumps
#: ``tviews.contract_version()`` on any change a reader could misread; contract 2
#: (pg_tviews ADR 0211) moved every policy column into ``options`` and made the
#: options a call passes the whole declaration. Contract 3 (pg_tviews 0.1.0-beta.35)
#: renamed the rest of pg_tviews' surface and left all three as contract 2 has them,
#: so confiture reads both.
CONTRACT_VERSIONS = frozenset({2, 3})

_HAS_CONTRACT = "SELECT to_regprocedure(%s) IS NOT NULL"

#: The first pg_tviews release that offers a contract in :data:`CONTRACT_VERSIONS`.
MINIMUM_PG_TVIEWS = "0.1.0-beta.30"

#: The registry columns confiture reads: ``options`` holds every option, defaults
#: filled; ``view`` is the backing view in pg_tviews' own schema; ``managed_indexes``
#: the indexes pg_tviews created on the TVIEW's table, which tells them from the
#: user's. A contract grows by appended columns, so a build without one is refused,
#: not read as a TVIEW that declares nothing — whatever version it reports: the
#: column is the gate.
REGISTRY_COLUMNS = ("schema", "name", "query", "options", "view", "managed_indexes")

_REGISTRY_COLUMNS_HELD = """
SELECT attname::text FROM pg_attribute
WHERE attrelid = to_regclass(format('%%I.%%I', %s::text, 'registry'))
  AND attnum > 0 AND NOT attisdropped
"""

# The argument types are spelled inside the one query, in order: a round trip
# per parameter was what the introspector used to pay. `input_types` come from
# `proargtypes` — *not* `pg_get_function_identity_arguments`, which on
# PostgreSQL 18 returns `a integer, OUT b integer` for a routine with an OUT
# parameter, names and OUT parameters included.
_ROUTINES = f"""
SELECT p.oid,
       n.nspname,
       p.proname,
       p.prokind::text,
       p.provolatile::text,
       l.lanname,
       pg_get_function_result(p.oid),
       p.proretset,
       CASE WHEN p.prosqlbody IS NULL THEN p.prosrc ELSE pg_get_function_sqlbody(p.oid) END,
       p.prosqlbody IS NOT NULL,
       p.procost,
       p.proargnames,
       p.proargmodes::text[],
       ARRAY(
           SELECT format_type(a.t, NULL)
           FROM unnest(COALESCE(p.proallargtypes::oid[], p.proargtypes::oid[]))
                WITH ORDINALITY AS a(t, ord)
           ORDER BY a.ord
       ),
       ARRAY(
           SELECT format_type(a.t, NULL)
           FROM unnest(p.proargtypes::oid[]) WITH ORDINALITY AS a(t, ord)
           ORDER BY a.ord
       ),
       pg_get_function_identity_arguments(p.oid),
       d.description,
       p.prosecdef,
       p.proconfig,
       {_EXTENSION_OWNED.format(catalog="pg_proc", oid="p.oid")}
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
LEFT JOIN pg_description d ON d.objoid = p.oid AND d.classoid = 'pg_proc'::regclass
WHERE n.nspname = ANY(%s)
  AND p.prokind = ANY(%s)
  AND {_NOT_IMPLICIT_ROUTINE}
  {{filters}}
ORDER BY n.nspname, p.proname, p.oid
"""

#: A routine that is not a trigger function, by the result it declares.
_NOT_A_TRIGGER = "AND pg_get_function_result(p.oid) IS DISTINCT FROM 'trigger'"

#: ``prokind`` as the model names it. A window function is created by
#: ``CREATE FUNCTION … WINDOW``: a function, as the DDL says.
_ROUTINE_KINDS: dict[str, RoutineKind] = {
    "f": "function",
    "w": "function",
    "p": "procedure",
    "a": "aggregate",
}

#: The ``prokind`` letters the model reads: every routine a tree can declare.
_MODEL_PROKINDS = tuple(_ROUTINE_KINDS)

#: ``provolatile`` as the model names it.
_VOLATILITIES: dict[str, Volatility] = {"i": "immutable", "s": "stable", "v": "volatile"}

#: Languages whose ``prosrc`` names a compiled symbol rather than holding a body.
_SYMBOL_LANGUAGES = frozenset({"c", "internal"})


def routine_of(row: RoutineRow) -> Routine:
    """A catalog row as the model's :class:`Routine`.

    The signature is ``proargtypes`` spelled by ``format_type`` — the arguments a
    call is resolved by, ``VARIADIC`` included and ``OUT`` left out — and keyed
    through ``type_lattice.signature_from_type_names``, the canonicaliser the DDL
    side's keys come from. ``prosrc`` is the body where it is one: a C or
    internal routine's is the name of a symbol. A SQL-standard body has an empty
    ``prosrc``: it is ``pg_get_function_sqlbody``'s deparse, ``standard_body`` set.
    """
    return Routine(
        name=row.name,
        schema=row.schema,
        kind=_ROUTINE_KINDS.get(row.kind, "function"),
        signature=", ".join(row.input_types),
        signature_key=signature_from_type_names(row.input_types),
        returns=row.result,
        language=row.language,
        body=None if row.language in _SYMBOL_LANGUAGES else row.source,
        standard_body=row.standard_body,
        security_definer=row.security_definer,
        search_path_pinned=row.search_path_pinned,
        volatility=_VOLATILITIES.get(row.volatility, "volatile"),
    )


@reads_under_one_path
def views(
    conn: psycopg.Connection,
    schemas: Sequence[str],
    *,
    definitions: bool = False,
    extensions: bool = True,
) -> list[View]:
    """Every view and materialized view in *schemas*, with its definition if asked.

    ``definition`` is ``pg_get_viewdef(oid, true)`` — PostgreSQL's deparse, so two
    databases compared through it pass through one deparser — when *definitions*
    asks for it, and ``None`` otherwise: a deparse per view is the expensive half.
    An extension's own views are listed unless *extensions* is ``False``.
    """
    return _views(conn, schemas, definitions=definitions, extensions=extensions, indexes=False)


def _views(
    conn: psycopg.Connection,
    schemas: Sequence[str],
    *,
    definitions: bool = True,
    extensions: bool,
    indexes: bool,
    skip: frozenset[int] | set[int] = frozenset(),
) -> list[View]:
    rows = [
        row
        for row in conn.execute(_VIEWS, (definitions, list(schemas))).fetchall()
        if (extensions or not row[5]) and row[0] not in skip
    ]
    on: dict[int, list[Index]] = defaultdict(list)
    matviews = {oid: RelationName(schema, name) for oid, schema, name, mat, *_ in rows if mat}
    if indexes and matviews:
        for relid, definition, _backs, valid, _constrained in conn.execute(
            _INDEXES, (list(matviews),)
        ).fetchall():
            stmt = pglast.parse_sql(definition)[0].stmt
            on[relid].append(replace(read_index(stmt, table=matviews[relid]), valid=bool(valid)))
    return [
        View(
            name=name,
            schema=schema,
            materialized=bool(materialized),
            definition=definition,
            indexes=tuple(on[oid]),
        )
        for oid, schema, name, materialized, definition, _extension_owned in rows
    ]


@reads_under_one_path
def tviews(conn: psycopg.Connection, schemas: Sequence[str]) -> list[TView]:
    """Every pg_tviews TVIEW in *schemas*; none where the extension is not installed.

    The registry alone is read: a TVIEW's indexes are not (``indexes`` is ``None``),
    since they are on its table, which :func:`read` reads.
    """
    return [replace(tview, indexes=None) for tview, _view_oid, _managed in _tviews(conn, schemas)]


def require_supported_pg_tviews(
    installed: str | None, contract: int | None, missing: Sequence[str] = ()
) -> None:
    """Refuse a pg_tviews whose read contract is not one confiture reads.

    *contract* is what ``tviews.contract_version()`` answers, ``None`` where the
    function does not exist: pg_tviews 0.1.0-beta.19 and earlier, which kept
    their objects wherever ``search_path`` put them. *missing* are the
    :data:`REGISTRY_COLUMNS` its registry lacks: a contract grows by appended
    columns, so a build of it may lack one.

    Raises:
        ConfigurationError: ``CONFIG_014``, naming the installed release and what it lacks.
    """
    release = installed or "of an unknown release"
    read = _contracts_read()
    if contract in CONTRACT_VERSIONS and not missing:
        return
    if contract in CONTRACT_VERSIONS:
        raise ConfigurationError(
            f"pg_tviews {release}'s tviews.registry has no {', '.join(missing)}; "
            f"confiture reads the registry of pg_tviews {MINIMUM_PG_TVIEWS} and later.",
            error_code="CONFIG_014",
            resolution_hint=f"Upgrade the server's pg_tviews to {MINIMUM_PG_TVIEWS} or later",
        )
    if contract is None or contract < min(CONTRACT_VERSIONS):
        offers = (
            "has no read contract (tviews.contract_version())"
            if contract is None
            else f"offers read contract {contract}"
        )
        raise ConfigurationError(
            f"pg_tviews {release} {offers}; confiture reads {read}, which pg_tviews "
            f"{MINIMUM_PG_TVIEWS} and later offer.",
            error_code="CONFIG_014",
            resolution_hint=UPGRADE_HINT,
        )
    raise ConfigurationError(
        f"pg_tviews {release} offers read contract {contract}; confiture reads {read}.",
        error_code="CONFIG_014",
        resolution_hint=(
            f"Run a confiture that reads contract {contract}, or a pg_tviews that offers "
            f"contract {max(CONTRACT_VERSIONS)}"
        ),
    )


#: How a database reaches a pg_tviews confiture reads. A release updates only from
#: the one before it; anything older is dropped and its TVIEWs created again, which
#: the schema files can do since they hold every TVIEW's definition.
UPGRADE_HINT = (
    f"Upgrade the server's pg_tviews to {MINIMUM_PG_TVIEWS} or later. From the release "
    "before the one installed, ALTER EXTENSION pg_tviews UPDATE (confiture migrate up "
    "runs it); from an older one, drop the extension and create the TVIEWs again "
    "(confiture migrate up --recreate-pg-tviews)"
)


def _contracts_read() -> str:
    numbers = sorted(CONTRACT_VERSIONS)
    if len(numbers) == 1:
        return f"contract {numbers[0]}"
    return f"contracts {', '.join(map(str, numbers[:-1]))} and {numbers[-1]}"


def _contract(conn: psycopg.Connection) -> int | None:
    if not _scalar(conn, _HAS_CONTRACT, (f"{TVIEWS_SCHEMA}.contract_version()",)):
        return None
    with conn.cursor() as cursor:
        cursor.execute(t"SELECT {TVIEWS_SCHEMA:i}.contract_version()")
        row = cursor.fetchone()
    return None if row is None else int(row[0])


def require_supported_pg_tviews_on(conn: psycopg.Connection) -> None:
    """Refuse this database's pg_tviews when confiture does not read its contract.

    A database without the extension passes: there is nothing to refuse.

    Raises:
        ConfigurationError: ``CONFIG_014``, as :func:`require_supported_pg_tviews`.
    """
    installed = conn.execute(_PG_TVIEWS).fetchone()
    if installed is not None:
        _require_readable(conn, installed[0])


#: What a database runs of pg_tviews: the catalog (``extversion``), the package
#: installed on the server (``default_version``), and whether the package's scripts
#: chain from the catalog to the loaded library.
_PG_TVIEWS_RELEASES = """
SELECT e.extversion, a.default_version
FROM pg_extension e
LEFT JOIN pg_available_extensions a ON a.name = e.extname
WHERE e.extname = 'pg_tviews'
"""

_PG_TVIEWS_UPDATE_PATH = """
SELECT path IS NOT NULL FROM pg_extension_update_paths('pg_tviews')
WHERE source = %s AND target = %s
"""


@dataclass(frozen=True)
class PgTviewsReleases:
    """The pg_tviews releases one database runs.

    Attributes:
        catalog: ``extversion``, the release whose SQL the database holds.
        library: what ``tviews.pg_tviews_version()`` answers: the library the
            server loaded, which may be newer than the catalog between a package
            install and ``ALTER EXTENSION pg_tviews UPDATE``. ``None`` where the
            catalog has no such function in ``tviews`` (0.1.0-beta.19 and earlier).
        package: ``default_version``, the release installed on the server's disk.
        update_path: whether the package's scripts lead from *catalog* to *library*.
    """

    catalog: str
    library: str | None
    package: str | None
    update_path: bool


def pg_tviews_releases(conn: psycopg.Connection) -> PgTviewsReleases | None:
    """The pg_tviews releases *conn*'s database runs; ``None`` without the extension.

    ``pg_tviews_version()`` and ``pg_extension_update_paths()`` call nothing the
    library refuses while its catalog revision differs, so this reads a database
    caught between a package install and its ``ALTER EXTENSION … UPDATE``.
    """
    row = conn.execute(_PG_TVIEWS_RELEASES).fetchone()
    if row is None:
        return None
    catalog, package = row
    library = None
    if _scalar(conn, _HAS_CONTRACT, (f"{TVIEWS_SCHEMA}.pg_tviews_version()",)):
        with conn.cursor() as cursor:
            cursor.execute(t"SELECT {TVIEWS_SCHEMA:i}.pg_tviews_version()")
            found = cursor.fetchone()
        library = None if found is None else found[0]
    target = library or package
    update_path = bool(
        target is not None
        and target != catalog
        and _scalar(conn, _PG_TVIEWS_UPDATE_PATH, (catalog, target))
    )
    return PgTviewsReleases(catalog, library, package, update_path)


#: The views and materialized views outside pg_tviews that read one of *its*
#: relations: a TVIEW's table, or anything in pg_tviews' own schema. ``DROP
#: EXTENSION … CASCADE`` and dropping those tables would take them along.
_READERS_OF_PG_TVIEWS = """
SELECT DISTINCT n.nspname, c.relname
FROM pg_depend d
JOIN pg_rewrite w ON d.classid = 'pg_rewrite'::regclass AND w.oid = d.objid
JOIN pg_class c ON c.oid = w.ev_class
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE d.refclassid = 'pg_class'::regclass
  AND d.refobjid <> c.oid
  AND d.refobjid IN (
      SELECT r.oid FROM pg_class r JOIN pg_namespace rn ON rn.oid = r.relnamespace
      WHERE rn.nspname = %s
         OR (rn.nspname, r.relname) IN (SELECT * FROM unnest(%s::text[], %s::text[])))
  AND n.nspname <> %s
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend x
      WHERE x.classid = 'pg_class'::regclass AND x.objid = c.oid AND x.deptype = 'e'
  )
ORDER BY 1, 2
"""


def readers_of_pg_tviews(
    conn: psycopg.Connection, tables: Sequence[RelationName]
) -> list[RelationName]:
    """The views outside pg_tviews that read one of *tables* or pg_tviews' own schema."""
    schemas = [t.schema or DEFAULT_SCHEMA for t in tables]
    names = [t.name for t in tables]
    rows = conn.execute(
        _READERS_OF_PG_TVIEWS, (TVIEWS_SCHEMA, schemas, names, TVIEWS_SCHEMA)
    ).fetchall()
    return [RelationName(schema, name) for schema, name in rows]


def _require_readable(conn: psycopg.Connection, installed: str | None) -> None:
    contract = _contract(conn)
    held = {row[0] for row in conn.execute(_REGISTRY_COLUMNS_HELD, (TVIEWS_SCHEMA,)).fetchall()}
    missing = [column for column in REGISTRY_COLUMNS if column not in held]
    require_supported_pg_tviews(installed, contract, missing)


def _tviews(
    conn: psycopg.Connection, schemas: Sequence[str]
) -> list[tuple[TView, int | None, frozenset[str]]]:
    installed = conn.execute(_PG_TVIEWS).fetchone()
    if installed is None:
        return []
    _require_readable(conn, installed[0])
    # Each registered TVIEW as the registry writes it, read by name; its backing
    # view's oid — in pg_tviews' own schema, so a ``v_<entity>`` view beside the
    # table is the tree's — ``NULL`` once that view is gone, and the names of the
    # indexes pg_tviews created on its table (``NULL`` once it is gone).
    query = t"""
        SELECT to_jsonb(r), r.view::oid::bigint,
               COALESCE(ARRAY(
                   SELECT c.relname::text FROM unnest(r.managed_indexes) m
                   JOIN pg_class c ON c.oid = m
               ), '{{}}')
        FROM {TVIEWS_SCHEMA:i}.registry r
        WHERE r.schema = ANY({list(schemas)})
        ORDER BY r.schema, r.name
        """
    return [
        (registry_tview(row), view_oid, frozenset(managed))
        for row, view_oid, managed in conn.execute(query).fetchall()
    ]


def registry_tview(row: Mapping[str, Any]) -> TView:
    """A ``tviews.registry`` row, as ``to_jsonb`` writes it, as the model's :class:`TView`.

    Contract 2 holds every option in ``options``, each key set, its default
    filled. A column this reader does not know is ignored: pg_tviews adds them
    without bumping the contract. Every option the model does not compare is
    carried in ``other_options``, so the call written from this side passes back
    what the database holds: the contract's round trip.
    """
    options = row["options"]
    return TView(
        name=row["name"],
        schema=row["schema"],
        definition=rendered_query(row["query"]),
        logged=options["logged"],
        fillfactor=options["fillfactor"],
        uncascaded_policy=options["uncascaded_policy"],
        time_refresh=options["time_refresh"],
        function_reads=function_reads(options["function_reads"]),
        uncascaded_tables=uncascaded_tables(options["uncascaded_tables"]),
        other_options={k: v for k, v in options.items() if k not in TVIEW_OPTIONS},
    )


@reads_under_one_path
def triggers(conn: psycopg.Connection, schemas: Sequence[str]) -> list[Trigger]:
    """Every trigger a user created on a relation in *schemas*."""
    return _triggers(conn, schemas)


def _triggers(conn: psycopg.Connection, schemas: Sequence[str]) -> list[Trigger]:
    return [
        Trigger(name=name, table=table, schema=schema)
        for schema, table, name in conn.execute(_TRIGGERS, (list(schemas),)).fetchall()
    ]


@reads_under_one_path
def routines(
    conn: psycopg.Connection,
    schemas: Sequence[str],
    *,
    kinds: Sequence[str] = ("f", "p"),
    include_triggers: bool = True,
    name_pattern: str | None = None,
    exact_name: bool = False,
) -> list[RoutineRow]:
    """Every routine of the ``prokind`` letters *kinds* in *schemas*.

    *include_triggers* ``False`` leaves out a function that ``RETURNS trigger``;
    *name_pattern* keeps the names it matches — ``LIKE`` it, or equal to it when
    *exact_name*. Ordered by schema, name, then ``oid``, so overloads keep the
    order they were created in. :func:`routine_of` reads a row into the model.
    """
    return _catalog_routines(
        conn,
        schemas,
        kinds=kinds,
        include_triggers=include_triggers,
        name_pattern=name_pattern,
        exact_name=exact_name,
    )


def _catalog_routines(
    conn: psycopg.Connection,
    schemas: Sequence[str],
    *,
    kinds: Sequence[str],
    include_triggers: bool = True,
    name_pattern: str | None = None,
    exact_name: bool = False,
) -> list[RoutineRow]:
    filters = [] if include_triggers else [_NOT_A_TRIGGER]
    params: list[Any] = [list(schemas), list(kinds)]
    if name_pattern is not None:
        filters.append("AND p.proname = %s" if exact_name else "AND p.proname LIKE %s")
        params.append(name_pattern)
    sql = _ROUTINES.format(filters="\n  ".join(filters))
    return [
        RoutineRow(
            oid=oid,
            schema=schema,
            name=name,
            kind=kind,
            volatility=volatility,
            language=language,
            result=result,
            returns_set=bool(returns_set),
            source=source,
            standard_body=bool(standard_body),
            cost=float(cost),
            arg_names=tuple(arg_names or ()),
            arg_modes=tuple(arg_modes or ()),
            arg_types=tuple(arg_types or ()),
            input_types=tuple(input_types or ()),
            identity_arguments=identity_arguments or "",
            comment=comment,
            security_definer=bool(security_definer),
            config=tuple(config or ()),
            extension_owned=bool(extension_owned),
        )
        for (
            oid,
            schema,
            name,
            kind,
            volatility,
            language,
            result,
            returns_set,
            source,
            standard_body,
            cost,
            arg_names,
            arg_modes,
            arg_types,
            input_types,
            identity_arguments,
            comment,
            security_definer,
            config,
            extension_owned,
        ) in conn.execute(sql, tuple(params)).fetchall()
    ]


#: One statement, both kinds, each row tagged with which catalogue answered.
_EXISTING = """
SELECT 'relation' AS kind, name
  FROM unnest(%(relations)s::text[]) AS name
 WHERE to_regclass(name) IS NOT NULL
UNION ALL
SELECT 'routine' AS kind, n.nspname || '.' || p.proname
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname || '.' || p.proname = ANY(%(routines)s::text[])
"""


def existing_names(
    conn: psycopg.Connection, *, relations: Iterable[str], routines: Iterable[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Which of these ``schema.name`` spellings the database holds, in one round trip.

    A relation of any kind, as ``to_regclass`` resolves the text; a routine of any
    kind and any signature. An extension's own objects count: the question is
    whether a name resolves, not whether a tree declares it.
    """
    rows = conn.execute(
        _EXISTING, {"relations": sorted(relations), "routines": sorted(routines)}
    ).fetchall()
    return (
        frozenset(name for kind, name in rows if kind == "relation"),
        frozenset(name for kind, name in rows if kind == "routine"),
    )


#: Each extension's requirements: an installed one's as ``CREATE EXTENSION`` recorded
#: them (``pg_depend``), any other's as its default version's control file declares.
_EXTENSION_REQUIREMENTS = """
SELECT e.extname, array_agg(r.extname)
FROM pg_depend d
JOIN pg_extension e ON d.classid = 'pg_extension'::regclass AND e.oid = d.objid
JOIN pg_extension r ON d.refclassid = 'pg_extension'::regclass AND r.oid = d.refobjid
WHERE d.deptype = 'n'
GROUP BY e.extname
UNION ALL
SELECT v.name, v.requires
FROM pg_available_extensions a
JOIN pg_available_extension_versions v ON v.name = a.name AND v.version = a.default_version
WHERE a.installed_version IS NULL AND v.requires IS NOT NULL
"""


def extension_requirements(conn: psycopg.Connection) -> dict[str, frozenset[str]]:
    """The extensions each extension on *conn*'s server requires, by name; none listed for none.

    Only the server knows: a control file says it (``requires = 'jsonb_delta'``),
    and ``CREATE EXTENSION … CASCADE`` installs what it names. A tree that writes
    the one holds the other once applied, which a comparison with a database reads
    from here (``differ.ComparisonPolicy.requires``).
    """
    return {
        name: frozenset(required)
        for name, required in conn.execute(_EXTENSION_REQUIREMENTS).fetchall()
    }


#: Each routine ``read`` models, as PostgreSQL writes the statement that creates it.
#: An aggregate has none (``pg_get_functiondef`` refuses one): it is compared by
#: its signature, and a change to it is not one this reader can write.
_ROUTINE_DEFINITIONS = f"""
SELECT pg_get_functiondef(p.oid)
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = ANY(%s)
  AND p.prokind IN ('f', 'p', 'w')
  AND {_NOT_EXTENSION_OWNED.format(catalog="pg_proc", oid="p.oid")}
  AND {_NOT_IMPLICIT_ROUTINE}
ORDER BY n.nspname, p.proname, p.oid
"""


def _view_statement(view: View) -> str:
    keyword = "MATERIALIZED VIEW" if view.materialized else "VIEW"
    name = f"{quote_identifier(view.schema or DEFAULT_SCHEMA)}.{quote_identifier(view.name)}"
    return f"CREATE {keyword} {name} AS {view.definition}"


def _other_statement(obj: OtherObject) -> str | None:
    if obj.kind in DEFINED_OTHER_KINDS:
        return obj.definition
    if obj.kind == "schema":
        return f"CREATE SCHEMA {quote_identifier(obj.name)}"
    if obj.kind == "extension":
        return f"CREATE EXTENSION {quote_identifier(obj.name)}"
    return None


@reads_under_one_path
def catalogued_objects(
    conn: psycopg.Connection, model: SchemaModel, schemas: Sequence[str]
) -> dict[ObjectRef, list[DDLObject]]:
    """The objects *model* holds that a statement creates, each as PostgreSQL writes it.

    *model* is :func:`read`'s, of *schemas*. A routine is ``pg_get_functiondef``'s,
    a trigger ``pg_get_triggerdef``'s, a view its ``pg_get_viewdef`` behind the
    ``CREATE`` that names it, a TVIEW the call pg_tviews creates one with, a
    schema or an extension its name, a domain, a type, a policy or a rule the
    definition :func:`read` gave it — read through ``ddl_objects.object_of``, as a
    tree's statements are, so a change can carry the statement that undoes it.
    Every other object kind the model holds by existence alone, and has no entry.
    """
    wanted = list(schemas)
    texts = [row[0] for row in conn.execute(_ROUTINE_DEFINITIONS, (wanted,)).fetchall()]
    texts += [row[0] for row in conn.execute(_TRIGGER_DEFINITIONS, (wanted,)).fetchall()]
    texts += [_view_statement(view) for view in model.views.values() if view.definition]
    texts += [text for obj in model.other_objects.values() if (text := _other_statement(obj))]
    found: dict[ObjectRef, list[DDLObject]] = defaultdict(list)
    for text in texts:
        raw = pglast.parse_sql(text)[0]
        obj = object_of(text, raw)
        if obj is not None:
            found[obj.ref].append(obj)
    for ref, tview in model.tviews.items():
        found[ref].append(tview_object(ref, tview))
    held = {*model.routines, *model.views, *model.triggers, *model.tviews, *model.other_objects}
    return {ref: objs for ref, objs in found.items() if ref in held}
