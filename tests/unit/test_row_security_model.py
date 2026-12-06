"""A table's row-level security, read from a tree and compared between two.

``ALTER TABLE … ENABLE | DISABLE | [NO] FORCE ROW LEVEL SECURITY`` sets
``Table.row_security`` / ``Table.force_row_security`` in statement order, as
PostgreSQL applies them; two trees that differ in either are one
``RowSecurityChanged``, written as the ``ALTER TABLE`` that switches it and undone by
the one that switches it back.
"""

import pytest

from confiture.core.differ import SchemaDiffer
from confiture.core.differ_sql import DifferSQLGenerator
from confiture.core.schema_change import RowSecurityChanged
from confiture.core.schema_read import read_text

TABLE = "CREATE TABLE app.tb_doc (id bigint PRIMARY KEY);\n"


def _security(sql: str) -> tuple[bool, bool]:
    (table,) = read_text(TABLE + sql).model.tables.values()
    return table.row_security, table.force_row_security


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("", (False, False)),
        ("ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;", (True, False)),
        ("ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;", (False, True)),
        (
            "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;"
            "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;",
            (True, True),
        ),
        (
            "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;"
            "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY;",
            (False, False),
        ),
        (
            "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY, ENABLE ROW LEVEL SECURITY;"
            "ALTER TABLE app.tb_doc NO FORCE ROW LEVEL SECURITY;",
            (True, False),
        ),
    ],
)
def test_the_tree_reads_row_security_in_statement_order(
    sql: str, expected: tuple[bool, bool]
) -> None:
    assert _security(sql) == expected


def test_two_trees_that_differ_in_it_are_one_change_rendered_both_ways() -> None:
    old = TABLE
    new = (
        TABLE + "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;"
        "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;"
    )
    (change,) = SchemaDiffer().compare(old, new).changes
    assert isinstance(change, RowSecurityChanged)
    assert (change.enabled, change.forced, change.was_enabled, change.was_forced) == (
        True,
        True,
        False,
        False,
    )
    assert str(change) == (
        "CHANGE ROW LEVEL SECURITY app.tb_doc FROM DISABLE, NO FORCE TO ENABLE, FORCE"
    )
    generator = DifferSQLGenerator()
    assert generator.generate_up(change) == (
        "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;\n"
        "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;\n"
    )
    assert generator.generate_down(change) == (
        "ALTER TABLE app.tb_doc DISABLE ROW LEVEL SECURITY;\n"
        "ALTER TABLE app.tb_doc NO FORCE ROW LEVEL SECURITY;\n"
    )


def test_only_the_switch_that_moves_is_written() -> None:
    old = TABLE + "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;"
    new = old + "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;"
    (change,) = SchemaDiffer().compare(old, new).changes
    assert DifferSQLGenerator().generate_up(change) == (
        "ALTER TABLE app.tb_doc FORCE ROW LEVEL SECURITY;\n"
    )


def test_a_table_added_with_row_security_is_created_with_it() -> None:
    new = TABLE + "ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;"
    (change,) = SchemaDiffer().compare("", new).changes
    up = DifferSQLGenerator().generate_up(change)
    assert up is not None
    assert up.endswith("ALTER TABLE app.tb_doc ENABLE ROW LEVEL SECURITY;\n")
