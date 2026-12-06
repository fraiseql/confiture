"""Drift reports a routine whose security the database holds otherwise.

A body change is not a drift kind (``UNRENDERED_REDEFINITIONS``), but who a routine
runs as is: ``SECURITY DEFINER`` runs it with its owner's privileges, and one whose
``search_path`` is not pinned can be made to run a caller's objects with them. A
routine that differs from the tree in either is ``routine_security_mismatch``,
critical, at both tiers.
"""

from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

from confiture.core.drift import SchemaDriftDetector

TREE = """
CREATE SCHEMA app;
CREATE TABLE app.tb_doc (id bigint PRIMARY KEY, owner text);
CREATE FUNCTION app.doc_count() RETURNS bigint LANGUAGE sql STABLE
    AS $$ SELECT count(*) FROM app.tb_doc $$;
CREATE FUNCTION app.doc_owner(p_id bigint) RETURNS text LANGUAGE sql STABLE
    SECURITY DEFINER SET search_path = app, pg_temp
    AS $$ SELECT owner FROM app.tb_doc WHERE id = p_id $$;
"""


def _built(make_database: Callable[[str], str], *statements: str) -> str:
    url = make_database("confiture_routine_security")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(TREE)
        for statement in statements:
            conn.execute(statement)
    return url


@pytest.fixture(params=["structural", "materialised"])
def scratch(request: pytest.FixtureRequest, test_db_url: str) -> str | None:
    return None if request.param == "structural" else test_db_url


def _items(url: str, tmp_path: Path, scratch: str | None) -> list[tuple[str, str, str | None]]:
    tree = tmp_path / "schema.sql"
    tree.write_text(TREE)
    with psycopg.connect(url) as conn:
        report = SchemaDriftDetector(conn, scratch_url=scratch).compare_with_schema_file(str(tree))
    return sorted(
        (i.drift_type.value, i.severity.value, i.subject.name if i.subject else None)
        for i in report.drift_items
    )


def test_a_database_built_from_the_tree_has_no_drift(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    assert _items(_built(fresh_database_factory), tmp_path, scratch) == []


@pytest.mark.parametrize(
    ("statement", "routine"),
    [
        ("ALTER FUNCTION app.doc_count() SECURITY DEFINER", "doc_count"),
        ("ALTER FUNCTION app.doc_owner(bigint) SECURITY INVOKER", "doc_owner"),
        ("ALTER FUNCTION app.doc_owner(bigint) RESET search_path", "doc_owner"),
    ],
)
def test_a_routine_whose_security_differs_is_critical(
    statement: str,
    routine: str,
    tmp_path: Path,
    fresh_database_factory: Callable[[str], str],
    scratch: str | None,
) -> None:
    url = _built(fresh_database_factory, statement)
    assert _items(url, tmp_path, scratch) == [("routine_security_mismatch", "critical", routine)]


def test_a_changed_body_alone_is_still_no_finding(
    tmp_path: Path, fresh_database_factory: Callable[[str], str], scratch: str | None
) -> None:
    url = _built(
        fresh_database_factory,
        "CREATE OR REPLACE FUNCTION app.doc_count() RETURNS bigint LANGUAGE sql STABLE "
        "AS $$ SELECT count(*) + 0 FROM app.tb_doc $$",
    )
    assert _items(url, tmp_path, scratch) == []
