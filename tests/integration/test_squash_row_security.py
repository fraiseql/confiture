"""``squash --from-build`` refuses a tree that would build the schema without its access rules.

The tree becomes the baseline every later database is built from, so it is used
only once a database built from it holds what the replayed chain holds: each
table's ``ENABLE`` / ``FORCE ROW LEVEL SECURITY`` and each policy, whole. A tree
that dropped either, or wrote a policy otherwise, is refused (``VALID_006``).
"""

from pathlib import Path

import pytest

from confiture.core.squash import plan_squash
from confiture.exceptions import ValidationError

pytestmark = pytest.mark.integration

THROUGH = "20260102000000"
MIGRATIONS = {
    "20260101000000_docs": (
        "CREATE TABLE docs (id int PRIMARY KEY, owner text);\n",
        "DROP TABLE docs;\n",
    ),
    "20260102000000_isolation": (
        "ALTER TABLE docs ENABLE ROW LEVEL SECURITY;\n"
        "ALTER TABLE docs FORCE ROW LEVEL SECURITY;\n"
        "CREATE POLICY own_docs ON docs USING (owner = current_user);\n",
        "DROP POLICY own_docs ON docs;\n"
        "ALTER TABLE docs NO FORCE ROW LEVEL SECURITY;\n"
        "ALTER TABLE docs DISABLE ROW LEVEL SECURITY;\n",
    ),
}
TREE = (
    "CREATE TABLE docs (id int PRIMARY KEY, owner text);\n"
    "ALTER TABLE docs ENABLE ROW LEVEL SECURITY;\n"
    "ALTER TABLE docs FORCE ROW LEVEL SECURITY;\n"
    "CREATE POLICY own_docs ON docs USING (owner = current_user);\n"
)


@pytest.fixture
def migrations(tmp_path: Path) -> Path:
    directory = tmp_path / "migrations"
    directory.mkdir()
    for stem, (up, down) in MIGRATIONS.items():
        (directory / f"{stem}.up.sql").write_text(up)
        (directory / f"{stem}.down.sql").write_text(down)
    return directory


def test_a_tree_that_holds_the_access_rules_is_used(migrations: Path, test_db_url: str) -> None:
    plan = plan_squash(migrations, THROUGH, server_url=test_db_url, build_sql=TREE)
    assert plan.source == "build"


@pytest.mark.parametrize(
    ("tree", "named"),
    [
        (TREE.replace("ALTER TABLE docs ENABLE ROW LEVEL SECURITY;\n", ""), "docs"),
        (TREE.replace("ALTER TABLE docs FORCE ROW LEVEL SECURITY;\n", ""), "docs"),
        (
            TREE.replace("ALTER TABLE docs ENABLE ROW LEVEL SECURITY;\n", "").replace(
                "ALTER TABLE docs FORCE ROW LEVEL SECURITY;\n", ""
            ),
            "docs",
        ),
        (TREE.replace("USING (owner = current_user)", "USING (true)"), "own_docs"),
        (
            TREE.replace(
                "CREATE POLICY own_docs ON docs", "CREATE POLICY own_docs ON docs FOR SELECT"
            ),
            "own_docs",
        ),
        (
            TREE.replace("CREATE POLICY own_docs ON docs USING (owner = current_user);\n", ""),
            "own_docs",
        ),
        (TREE + "CREATE POLICY stray ON docs USING (true);\n", "stray"),
    ],
    ids=[
        "no-enable",
        "no-force",
        "neither",
        "policy-using-true",
        "policy-for-select",
        "policy-missing",
        "policy-extra",
    ],
)
def test_a_tree_that_loses_an_access_rule_is_refused(
    tree: str, named: str, migrations: Path, test_db_url: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        plan_squash(migrations, THROUGH, server_url=test_db_url, build_sql=tree)
    assert refused.value.error_code == "VALID_006"
    assert named in str(refused.value)
