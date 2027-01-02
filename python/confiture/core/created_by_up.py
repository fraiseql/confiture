"""What a migration's up created that its down may drop: an extension or a schema.

``CREATE EXTENSION IF NOT EXISTS`` and ``CREATE SCHEMA IF NOT EXISTS`` do nothing
where the database already holds the object, and then the object is not the
migration's: another migration, another tool or the server's operator created it,
and something may use it. A down that drops it unconditionally would take it
from them. So ``migrate up`` records in the ledger the extensions and schemas
that appeared while a migration's up ran (:meth:`Created.between`), and the down
confiture generates drops one only when the ledger row says this up created it
(:func:`guarded_drop`).

The check is in the down's SQL, not in the runner, so a down file run by hand
with ``psql`` checks it too. A database with no ledger, a row confiture did not
record (an up run by hand) and a ledger from before the columns existed all
record nothing, and nothing is dropped: the safe answer when no one knows. The
drop never cascades, so an object something else still uses fails the down
rather than taking that object with it.
"""

from dataclasses import dataclass

from confiture.core.schema_identity import quote_identifier
from confiture.core.sql_lexer import name_parts

#: The kinds a down drops only when its up created them, and the ledger column
#: that records each.
RECORDED_COLUMNS: dict[str, str] = {
    "extension": "created_extensions",
    "schema": "created_schemas",
}

#: The ``DO`` block's quote: no generated statement inside it holds this tag.
_TAG = "$confiture$"


@dataclass(frozen=True)
class Created:
    """The extensions and schemas one up created, each by the name the catalog holds."""

    extensions: tuple[str, ...] = ()
    schemas: tuple[str, ...] = ()

    @classmethod
    def between(
        cls, before: frozenset[tuple[str, str]], after: frozenset[tuple[str, str]]
    ) -> Created:
        """What appeared between two readings of ``(kind, name)`` pairs."""
        new = after - before
        return cls(
            extensions=tuple(sorted(name for kind, name in new if kind == "extension")),
            schemas=tuple(sorted(name for kind, name in new if kind == "schema")),
        )

    def __bool__(self) -> bool:
        return bool(self.extensions or self.schemas)


@dataclass(frozen=True)
class Ledger:
    """Where a generated down looks: the tracking table, as configured, and its version."""

    table: str
    version: str


def _literal(text: str) -> str:
    """*text* as a standard SQL string constant."""
    return "'" + text.replace("'", "''") + "'"


def _table(table: str) -> str:
    """The configured tracking table as generated SQL names it, each part quoted as needed."""
    parts = name_parts(table)
    if not parts:
        raise ValueError(f"{table!r} is not a table name")
    return ".".join(parts)


def guarded_drop(kind: str, name: str, drop: str, ledger: Ledger) -> str:
    """*drop* run only when *ledger*'s row records that the up created *kind* *name*.

    *name* is the catalog's (folded) name, *drop* the ``DROP … IF EXISTS`` statement
    with its semicolon. The inner ``IF`` is planned only once the ledger is known to
    exist, and the column is read through ``to_jsonb`` so a ledger that predates it
    records nothing instead of failing.
    """
    column = RECORDED_COLUMNS[kind]
    table = _table(ledger.table)
    return (
        f"-- {kind} {quote_identifier(name)} is dropped only if this migration's up created it\n"
        f"DO {_TAG}\n"
        "BEGIN\n"
        f"    IF to_regclass({_literal(table)}) IS NOT NULL THEN\n"
        "        IF EXISTS (\n"
        f"            SELECT 1 FROM {table} AS ledger\n"
        f"            WHERE ledger.version = {_literal(ledger.version)}\n"
        f"            AND to_jsonb(ledger) -> {_literal(column)} ? {_literal(name)}\n"
        "        ) THEN\n"
        f"            {drop.strip()}\n"
        "        END IF;\n"
        "    END IF;\n"
        f"END {_TAG};\n"
    )
