"""Tracking-table state concern for ``MigrationEngine``: init, queries, hook trigger.

Free functions taking the ``MigrationEngine`` instance as their first argument; the
class keeps thin delegating methods, which are its public surface and its patch targets.
"""

import logging
from string.templatelib import Template
from typing import TYPE_CHECKING, Any

import psycopg

from confiture.core.hooks.context import ExecutionContext, HookContext
from confiture.core.ledger import LIVE_ROWS, ledger_exists, steps_table
from confiture.core.step_runner import CheckpointStore
from confiture.exceptions import ConfiturError, MigrationError

if TYPE_CHECKING:
    from confiture.core._migrator.ports import EngineHost
    from confiture.models.migration import Migration
import asyncio
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

#: The ledger's indexes: the suffix each one's name ends in, and its key.
_LEDGER_INDEXES: tuple[tuple[str, Template], ...] = (
    ("pk_confiture", t"pk_confiture"),
    ("slug", t"slug"),
    ("version", t"version"),
    ("applied_at", t"applied_at DESC"),
)


def _qualified_table(migrator: EngineHost) -> str:
    """Reassemble the migrator's tracking table into a single name.

    ``MigrationEngine`` splits the configured ``tracking_table`` into
    ``_table_schema`` / ``_table_base``; :func:`ledger_exists` takes the
    combined form.

    Note:
        The name is qualified only when the *configuration* was. With the
        default ``tb_confiture`` this returns a bare name, so the probe takes
        :mod:`confiture.core.ledger`'s ``search_path``-resolving path — the
        same resolution ``migrator._table_ident`` gets, which is what keeps the
        existence check and the DDL that follows it talking about one table.
    """
    if migrator._table_schema is not None:
        return f"{migrator._table_schema}.{migrator._table_base}"
    return str(migrator._table_base)


def initialize(migrator: EngineHost) -> None:
    """Create the tracking table (Trinity identity pattern). Idempotent.

    Raises:
        MigrationError: If table creation fails.
    """
    try:
        if not ledger_exists(migrator.connection, _qualified_table(migrator)):
            # Create new table with Trinity pattern
            ledger = migrator._table_ident
            migrator._execute_sql(t"""
                CREATE TABLE IF NOT EXISTS {ledger:i} (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    pk_confiture BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
                    slug TEXT NOT NULL UNIQUE,
                    version VARCHAR(255) NOT NULL UNIQUE,
                    name VARCHAR(255) NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    execution_time_ms INTEGER,
                    checksum VARCHAR(64),
                    applied_by TEXT,
                    archived_into VARCHAR(255),
                    created_extensions TEXT[],
                    created_schemas TEXT[]
                )
                """)

            # Create indexes — index names use the validated _table_base
            for suffix, key in _LEDGER_INDEXES:
                index = f"idx_{migrator._table_base}_{suffix}"
                migrator._execute_sql(
                    t"CREATE INDEX IF NOT EXISTS {index:i} ON {ledger:i}({key:q})"
                )
        else:
            # Issue #137 — a ledger created before 0.17.0 has no `applied_by`
            # column; IF NOT EXISTS adds it, and the rows already there keep
            # `applied_by IS NULL` ("applied before 0.17.0; role unknown") as
            # a documented invariant.
            migrator._execute_sql(
                t"ALTER TABLE {migrator._table_ident:i} ADD COLUMN IF NOT EXISTS applied_by TEXT"
            )
            # Issue #539 — rows `migrate squash` archived into a baseline.
            migrator._execute_sql(
                t"ALTER TABLE {migrator._table_ident:i} "
                t"ADD COLUMN IF NOT EXISTS archived_into VARCHAR(255)"
            )
            # The extensions and schemas an up created, which its down may drop.
            migrator._execute_sql(
                t"ALTER TABLE {migrator._table_ident:i} "
                t"ADD COLUMN IF NOT EXISTS created_extensions TEXT[], "
                t"ADD COLUMN IF NOT EXISTS created_schemas TEXT[]"
            )

        migrator.connection.commit()
        # The online runner's checkpoints live beside the ledger (issue #200).
        CheckpointStore(migrator.connection, steps_table(_qualified_table(migrator))).ensure()
    except (psycopg.Error, ConfiturError) as e:
        migrator.connection.rollback()
        raise MigrationError(
            f"Failed to initialize migrations table: {e}",
            resolution_hint="Check database permissions to CREATE TABLE in the target schema",
        ) from e


def is_applied(migrator: EngineHost, version: str) -> bool:
    """Check if migration *version* has been applied."""
    with migrator.connection.cursor() as cursor:
        cursor.execute(t"SELECT COUNT(*) FROM {migrator._table_ident:i} WHERE version = {version}")
        result = cursor.fetchone()
        if result is None:
            return False
        count: int = result[0]
        return count > 0


def get_applied_versions(migrator: EngineHost) -> list[str]:
    """Return all applied migration versions, ordered by applied_at ascending."""
    with migrator.connection.cursor() as cursor:
        cursor.execute(
            t"SELECT version FROM {migrator._table_ident:i} AS ledger "
            t"WHERE {LIVE_ROWS:q} ORDER BY applied_at ASC"
        )
        return [row[0] for row in cursor.fetchall()]


def get_applied_migrations_with_timestamps(migrator: EngineHost) -> list[dict[str, Any]]:
    """Return applied migrations with version, name, and applied_at timestamp."""
    with migrator.connection.cursor() as cursor:
        cursor.execute(
            t"SELECT version, name, applied_at FROM {migrator._table_ident:i} AS ledger "
            t"WHERE {LIVE_ROWS:q} ORDER BY applied_at ASC"
        )
        return [
            {
                "version": row[0],
                "name": row[1],
                "applied_at": row[2].isoformat() if row[2] else None,
            }
            for row in cursor.fetchall()
        ]


def get_current_revision_row(migrator: EngineHost) -> dict[str, Any] | None:
    """Return the most-recently-applied migration row, or None if empty.

    Raises psycopg's UndefinedTable when the tracking table is absent; callers
    must probe ``tracking_table_exists()`` first to distinguish absent from empty.
    """
    with migrator.connection.cursor() as cursor:
        cursor.execute(
            t"SELECT version, name, applied_at, checksum FROM {migrator._table_ident:i} "
            t"AS ledger WHERE {LIVE_ROWS:q} ORDER BY applied_at DESC LIMIT 1"
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return {
        "version": row[0],
        "name": row[1],
        "applied_at": row[2].isoformat() if row[2] else None,
        "checksum": row[3],
    }


def tracking_table_exists(migrator: EngineHost) -> bool:
    """Return True if the tracking table exists in the database."""
    return ledger_exists(migrator.connection, _qualified_table(migrator))


def trigger_hook(
    migrator: EngineHost,
    phase: Any,
    migration: Migration,
    execution_time_ms: int = 0,
    success: bool = False,
    error: str | None = None,
) -> None:
    """Trigger hooks for a migration lifecycle event."""
    # Build execution context with migration metadata
    context = ExecutionContext(
        elapsed_time_ms=execution_time_ms,
        metadata={
            "migration_name": migration.name,
            "migration_version": migration.version,
            "direction": "up",  # Currently only supporting up migrations
            "success": success,
            "error": error,
            "executed_by": "migrator",  # Could be enhanced to track actual user
        },
    )

    hook_context = HookContext(phase=phase, data=context)

    result = _run_coroutine(migrator.hook_registry.trigger(phase, hook_context))
    if result.failed_count > 0:
        logger.warning(
            f"Hook execution failed for phase {phase}: {result.failed_count} hook(s) failed"
        )


def _run_coroutine(coro: Any) -> Any:
    """Run *coro* to completion from synchronous code, whatever the loop state.

    With no event loop running in this thread, a private loop runs it and is
    closed again — the caller's current loop (if any) is never replaced. When
    a loop *is* running (the migrator called from async code), the coroutine
    runs on a worker thread with its own loop, so hooks fire instead of being
    skipped. Hook failures propagate to the caller.
    """

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="confiture-hooks") as pool:
        return pool.submit(asyncio.run, coro).result()
