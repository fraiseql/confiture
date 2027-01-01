"""The desired-state round trip: current schema, artifact, migration, preflight, apply, no drift.

``fraiseql compile --emit-ddl`` writes the schema the application wants; the
database carries the schema it has. What makes the artifact useful is the
round trip a deployer runs: diff the two, generate the migration, certify it
with preflight, apply it, and find nothing left to migrate. Every step here is
the CLI call the deployer would make, against the local test database.

The deployer adds the localized-field index ``fraiseql compile`` prints, on
``tv_product``: a relation the application's own schema declares and the artifact
does not. The artifact and the index alone are refused (``DIFFER_406``): a desired
state is whole, and one without ``tv_product`` would drop it. The deployer composes
them into the tree that declares it.
"""

import json
from pathlib import Path

import psycopg
from tests._helpers import EMIT_DDL as ARTIFACT
from tests._helpers import artifact_with_localized_index
from typer.testing import CliRunner

from confiture.cli.main import app

runner = CliRunner()


def _invoke(*args: str):
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, f"{' '.join(args[:2])} exited {result.exit_code}: {result.output}"
    return result


#: The relation the artifact indexes, which the application's own schema declares.
TV_PRODUCT = "CREATE TABLE tv_product (id INTEGER NOT NULL, data JSONB NOT NULL);\n"


def _database(connection: psycopg.Connection, url: str, tmp_path: Path) -> Path:
    """The database carries one of the artifact's two tables, and the application's own."""
    with connection.cursor() as cur:
        cur.execute((ARTIFACT / "user.sql").read_text())
        cur.execute(TV_PRODUCT)
    connection.commit()
    config = tmp_path / "local.yaml"
    config.write_text(f"name: test\ndatabase_url: {url}\n")
    return config


def test_the_artifact_and_index_alone_are_refused(
    clean_test_db: psycopg.Connection, test_db_url: str, tmp_path: Path
) -> None:
    config = _database(clean_test_db, test_db_url, tmp_path)
    artifact = artifact_with_localized_index(tmp_path / "artifact")

    result = runner.invoke(
        app,
        ["migrate", "diff", "--from", "db", "--to", str(artifact), "--config", str(config),
         "--format", "json"],
    )  # fmt: skip

    assert result.exit_code == 5, result.output
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "DIFFER_406"
    assert "tv_product" in error["message"]


def test_round_trip_leaves_nothing_to_migrate(
    clean_test_db: psycopg.Connection, test_db_url: str, tmp_path: Path
) -> None:
    config = _database(clean_test_db, test_db_url, tmp_path)
    composed = artifact_with_localized_index(tmp_path / "schema")
    (composed / "10_tv_product.sql").write_text(TV_PRODUCT)
    migrations = tmp_path / "migrations"

    _invoke(
        "migrate", "diff", "--from", "db", "--to", str(composed), "--config", str(config),
        "--generate", "--name", "adopt_post", "--migrations-dir", str(migrations),
    )  # fmt: skip
    written = sorted(p.name for p in migrations.iterdir())
    assert [n.split("_", 1)[1] for n in written] == ["adopt_post.down.sql", "adopt_post.up.sql"]
    up = (migrations / written[1]).read_text()
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tv_product_name_fr ON public.tv_product" in up
    )

    preflight = _invoke(
        "migrate", "preflight", "--migrations-dir", str(migrations), "--config", str(config),
        "--format", "json",
    )  # fmt: skip
    payload = json.loads(preflight.stdout)
    # A CREATE OR REPLACE FUNCTION may replace a function readers on the old version call:
    # preflight cannot tell, so the window is not certified safe, for that reason alone.
    assert payload["ok"], payload["issues"]
    assert not payload["window_safe"]
    replica = [i for i in payload["issues"] if i["code"].startswith("PFLIGHT_REPLICA")]
    assert [i["code"] for i in replica] == ["PFLIGHT_REPLICA_REPLACE_OBJECT"], replica
    assert {change["tier"] for change in payload["change_set"]["changes"]} <= {
        "additive",
        "reversible",
    }, payload["change_set"]

    _invoke("migrate", "up", "--migrations-dir", str(migrations), "--config", str(config))

    drift = _invoke("drift", "--schema", str(composed), "--config", str(config), "--format", "json")
    report = json.loads(drift.stdout)
    assert report["has_drift"] is False, report["drift_items"]


#: ``ix_tb_post_title``, which FraiseQL writes into ``90_indexes.sql``: there it sorts before
#: ``post.sql`` and the desired state is refused (``DIFFER_406``, the build fails at the index),
#: so the checked-in artifact leaves it out. Written after its table, it is the case below.
POST_TITLE = 'CREATE INDEX IF NOT EXISTS "ix_tb_post_title" ON "tb_post" ((lower(title)));\n'


def test_an_index_on_the_new_table_is_proven_new_against_the_target(
    clean_test_db: psycopg.Connection, test_db_url: str, tmp_path: Path, fresh_database: str
) -> None:
    """The file carries a concurrent index, so it keeps ``CREATE TABLE IF NOT EXISTS tb_post``.

    Statically that proves nothing, and the plain index on ``tb_post`` is flagged.
    ``--against`` a copy of the target, which does not hold ``tb_post``, proves the
    table new: the index on it is replica-safe and ``additive``.
    """
    config = _database(clean_test_db, test_db_url, tmp_path)
    with psycopg.connect(fresh_database, autocommit=True) as copy:
        copy.execute((ARTIFACT / "user.sql").read_text())
        copy.execute(TV_PRODUCT)
    composed = artifact_with_localized_index(tmp_path / "schema")
    # The accent-insensitive function is a CREATE OR REPLACE, which no target proves new:
    # the round trip above covers it, and this case is about the table.
    (composed / "accent-insensitive.sql").unlink()
    (composed / "10_tv_product.sql").write_text(TV_PRODUCT)
    with (composed / "post.sql").open("a") as post:
        post.write(POST_TITLE)
    migrations = tmp_path / "migrations"

    _invoke(
        "migrate", "diff", "--from", "db", "--to", str(composed), "--config", str(config),
        "--generate", "--name", "adopt_post", "--migrations-dir", str(migrations),
    )  # fmt: skip
    [up] = migrations.glob("*.up.sql")
    assert "CREATE TABLE IF NOT EXISTS tb_post" in up.read_text()

    static = runner.invoke(
        app,
        ["migrate", "preflight", "--migrations-dir", str(migrations), "--config", str(config),
         "--format", "json"],
    )  # fmt: skip
    assert json.loads(static.stdout)["window_safe"] is False

    preflight = _invoke(
        "migrate", "preflight", "--migrations-dir", str(migrations), "--config", str(config),
        "--against", fresh_database, "--format", "json",
    )  # fmt: skip
    payload = json.loads(preflight.stdout)
    assert payload["ok"] and payload["window_safe"], payload["issues"]
    assert {change["tier"] for change in payload["change_set"]["changes"]} == {"additive"}, payload[
        "change_set"
    ]

    _invoke("migrate", "up", "--migrations-dir", str(migrations), "--config", str(config))

    drift = _invoke("drift", "--schema", str(composed), "--config", str(config), "--format", "json")
    assert json.loads(drift.stdout)["has_drift"] is False
