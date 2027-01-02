"""What an up created, and the down's drop that asks the ledger about it."""

import pglast
import pytest

from confiture.core.created_by_up import Created, Ledger, guarded_drop


def _body(sql: str) -> str:
    [statement] = pglast.parse_sql(sql)
    assert type(statement.stmt).__name__ == "DoStmt"
    return next(arg.arg.sval for arg in statement.stmt.args if arg.defname == "as")


def test_created_is_what_appeared_while_the_up_ran() -> None:
    before = frozenset({("extension", "plpgsql"), ("schema", "public")})
    after = before | {("extension", "unaccent"), ("schema", "fraiseql"), ("schema", "app")}

    assert Created.between(before, after) == Created(
        extensions=("unaccent",), schemas=("app", "fraiseql")
    )


def test_what_the_up_dropped_is_not_created() -> None:
    before = frozenset({("extension", "unaccent"), ("schema", "public")})

    assert not Created.between(before, frozenset({("schema", "public")}))


def test_the_ledger_is_named_as_configured() -> None:
    body = _body(
        guarded_drop(
            "extension", "unaccent", "DROP EXTENSION IF EXISTS unaccent;\n",
            Ledger("ops.tb_migrations", "20260101000000"),
        )
    )  # fmt: skip

    assert "to_regclass('ops.tb_migrations')" in body
    assert "FROM ops.tb_migrations AS ledger" in body


def test_a_quoted_ledger_name_is_kept_and_its_literal_escaped() -> None:
    body = _body(
        guarded_drop(
            "schema", "app", "DROP SCHEMA IF EXISTS app;\n", Ledger('"Ops".tb_confiture', "1")
        )
    )

    assert """to_regclass('"Ops".tb_confiture')""" in body
    assert 'FROM "Ops".tb_confiture AS ledger' in body


def test_a_name_with_a_quote_is_one_literal() -> None:
    sql = guarded_drop(
        "schema", "o'brien", 'DROP SCHEMA IF EXISTS "o\'brien";\n', Ledger("tb_confiture", "1")
    )

    assert "? 'o''brien'" in _body(sql)


def test_a_ledger_that_is_not_a_name_is_refused() -> None:
    with pytest.raises(ValueError, match="not a table name"):
        guarded_drop("schema", "app", "DROP SCHEMA IF EXISTS app;\n", Ledger("a; b", "1"))
