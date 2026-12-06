"""Whether two policies' ``USING`` and ``WITH CHECK`` say the same thing.

Without a scratch server a policy's expressions are compared for presence alone
(``ddl_objects.shape``): the tree writes ``owner = current_user``, the catalog
``(owner = CURRENT_USER)``, and no reader of text tells a respelling from a
rewrite. For most objects that is a stated limit of the structural tier. For a
policy it is not good enough: ``USING (true)`` in place of a tenant check has the
same shape and opens every row.

So the two are asked of the database's own server, read-only. Each expression is
first compared as parsed, an explicit cast on a constant ignored (the catalog
writes ``'x'::text`` for ``'x'``); when that differs, each is planned in
``EXPLAIN (VERBOSE, COSTS OFF) SELECT (<expression>) FROM <table>`` and the two
plans compared: the server analyses both, so two spellings of one expression plan
alike, and two different expressions do not. ``EXPLAIN`` without ``ANALYZE`` runs
nothing and takes only the lock a ``SELECT`` does. Each expression is written from
its parse tree, never spliced as text.
"""

import json
from string.templatelib import Template
from typing import Any

import pglast
import pglast.ast
import psycopg
from pglast.stream import RawStream

from confiture.core.schema_identity import DEFAULT_SCHEMA

__all__ = ["expressions_differ", "policy_clauses"]

#: The two expression slots of a ``CREATE POLICY``.
CLAUSES = ("qual", "with_check")


def policy_clauses(definition: str) -> tuple[str | None, str, dict[str, Any]]:
    """The table a ``CREATE POLICY`` *definition* is on, and its two expression nodes.

    ``(schema, table, {"qual": node | None, "with_check": node | None})``.
    """
    stmt = pglast.parse_sql(definition)[0].stmt
    assert isinstance(stmt, pglast.ast.CreatePolicyStmt), definition
    table = stmt.table
    assert table is not None, definition
    return (
        table.schemaname,
        str(table.relname),
        {clause: getattr(stmt, clause) for clause in CLAUSES},
    )


def _plain(node: Any) -> Any:
    """*node* as a value, without locations and without a cast on a constant."""
    if isinstance(node, pglast.ast.TypeCast) and isinstance(node.arg, pglast.ast.A_Const):
        return _plain(node.arg)
    if isinstance(node, pglast.ast.Node):
        return {
            "@": type(node).__name__,
            **{name: _plain(getattr(node, name)) for name in node if name != "location"},
        }
    if isinstance(node, tuple | list):
        return [_plain(item) for item in node]
    return node


def _plan(conn: psycopg.Connection, schema: str, table: str, expression: Any) -> str:
    """The plan *conn*'s server makes of *expression* over *schema*.*table*, as text.

    The expression is SQL pglast wrote from its parse tree, so a fragment, never a
    value a caller typed.
    """
    fragment = Template(RawStream()(expression))
    with conn.transaction(), psycopg.Cursor(conn) as cur:
        cur.execute(t"EXPLAIN (VERBOSE, COSTS OFF) SELECT ({fragment:q}) FROM {schema:i}.{table:i}")
        return "\n".join(str(row[0]) for row in cur.fetchall())


def expressions_differ(
    conn: psycopg.Connection, expected: str, actual: str
) -> tuple[bool | None, str]:
    """Whether the ``USING`` or ``WITH CHECK`` of two definitions of one policy differ.

    *expected* and *actual* are ``CREATE POLICY`` statements (the tree's, and the
    one ``live_catalog`` writes from ``pg_policy``). ``(True, clause)`` names the
    first clause that differs; ``(False, "")`` when neither does; ``(None, reason)``
    when the server could not plan one of the two (no ``SELECT`` on the table, an
    expression naming what the database lacks), and so could not say.
    """
    schema, _table, wanted = policy_clauses(expected)
    live_schema, live_table, held = policy_clauses(actual)
    on = live_schema or schema or DEFAULT_SCHEMA
    for clause in CLAUSES:
        mine, theirs = wanted[clause], held[clause]
        if (mine is None) != (theirs is None):
            return True, clause
        if mine is None or json.dumps(_plain(mine)) == json.dumps(_plain(theirs)):
            continue
        try:
            differs = _plan(conn, on, live_table, mine) != _plan(conn, on, live_table, theirs)
        except psycopg.Error as exc:
            reason = str(exc).strip()
            return None, reason.splitlines()[0] if reason else type(exc).__name__
        if differs:
            return True, clause
    return False, ""
