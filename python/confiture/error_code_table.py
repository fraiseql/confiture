"""The error-code catalog as data: one mapping per code, no logic.

``confiture.error_codes`` renders these rows into ``ErrorCodeDefinition`` objects and
the registry; ``tests/unit/test_error_codes_data_table.py`` pins the rows against a
snapshot and keeps this module free of imports and code. Exit codes follow the
canonical convention in ``confiture.error_codes.CANONICAL_EXIT_CODES``.
"""

ERROR_CODE_DEFINITIONS: tuple[dict[str, str | int | None], ...] = (
    # ========== CONFIG (001-099): Configuration errors → exit code 5 ==========
    {
        "code": "CONFIG_001",
        "message_template": "Missing required field '{field}' in {file}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Add the field to your config file or set the corresponding environment variable"
        ),
    },
    {
        "code": "CONFIG_002",
        "message_template": "Invalid YAML syntax in {file}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check the YAML syntax in your configuration file",
    },
    {
        "code": "CONFIG_003",
        "message_template": "Invalid database URL format",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Use format: postgresql://user:password@host:port/database",
    },
    {
        "code": "CONFIG_004",
        "message_template": "Environment config not found: {env}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Create configuration file for this environment or use an existing one",
    },
    {
        "code": "CONFIG_006",
        "message_template": "Database connection failed",
        "severity": "error",
        "exit_code": 3,
        "resolution_hint": "Check database URL, host, port, and credentials",
    },
    {
        "code": "CONFIG_007",
        "message_template": (
            "Conflicting explicit DSN sources: an explicit --config/--env and "
            "CONFITURE_DATABASE_URL are both set"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Pass exactly one explicit source: drop --config/--env, unset "
            "CONFITURE_DATABASE_URL, or pass --no-config to make the env var "
            "authoritative."
        ),
    },
    {
        "code": "CONFIG_008",
        "message_template": "Invalid migration.tracking_table: {value}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Use letters, digits and underscores only, optionally "
            "schema-qualified (e.g. public.tb_confiture)"
        ),
    },
    {
        "code": "CONFIG_009",
        "message_template": "Anonymization secret not set ({env_var})",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Export ANONYMIZATION_SECRET to a long random string kept out of "
            "version control before running an anonymizing sync or a keyed hash "
            "strategy"
        ),
    },
    # ========== MIGR (100-199): Migration execution errors → exit code 1 ==========
    {
        "code": "MIGR_100",
        "message_template": "Migration {version} not found",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": "Check the migration version and ensure the file exists",
    },
    {
        "code": "MIGR_101",
        "message_template": "Migration {version} already applied",
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": "This migration has already been applied to the database",
    },
    {
        "code": "MIGR_102",
        "message_template": "Migration file corrupted: {file}",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": "Regenerate or restore the migration file",
    },
    {
        "code": "MIGR_106",
        "message_template": "Duplicate migration version: {version}",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": (
            "Multiple migration files share the same version number. Rename files "
            "to use unique version prefixes. Run 'confiture migrate validate' to "
            "see all duplicates."
        ),
    },
    {
        "code": "MIGR_107",
        "message_template": (
            "Migration {version} ({name}) issued an explicit COMMIT or ROLLBACK "
            "in its body, breaking confiture's transaction envelope"
        ),
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": (
            "Remove any explicit COMMIT or ROLLBACK from the migration body. "
            "Confiture manages the outer transaction; embedded transaction "
            "control leaves the database in an unrecoverable state if a "
            "subsequent statement fails. If you need autocommit semantics, set "
            "transactional = False on the migration."
        ),
    },
    {
        "code": "MIGR_108",
        "message_template": (
            "Migration {version} is non-transactional and cannot run with "
            "commit=False (inside a SAVEPOINT)"
        ),
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": (
            "A non-transactional migration commits the current transaction and "
            "runs in autocommit, so it cannot be tested inside a SAVEPOINT. "
            "`session.up(dry_run_execute=True)` skips such migrations; apply them "
            "for real with `migrate up`."
        ),
    },
    # ========== SCHEMA (200-299): Schema DDL and build errors → exit code 4 ==========
    {
        "code": "DDL_001",
        "message_template": "Destructive DDL operation refused without --force: {operation}",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": "Re-run with --force if the destructive change is intended",
    },
    {
        "code": "SCHEMA_201",
        "message_template": "Schema directory not found: {directory}",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": "Create the schema directory or check the path",
    },
    {
        "code": "SCHEMA_202",
        "message_template": "Circular dependency detected",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": "Break the circular dependency between schema files",
    },
    {
        "code": "SCHEMA_205",
        "message_template": "psql meta-command in {file} at line {line}",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": (
            "Remove the backslash commands; only SQL statements and inline COPY … "
            "FROM stdin data blocks are applied"
        ),
    },
    {
        "code": "SCHEMA_206",
        "message_template": "{file}: pglast could not parse it — not checked for duplicates",
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "Fix the file's syntax or exclude it from the build; the duplicate scan "
            "skipped it, so an object it defines twice is not reported"
        ),
    },
    {
        "code": "SCHEMA_207",
        "message_template": "{file} is a fraiseql emit-ddl format {format} file; confiture reads formats {formats}",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": (
            "Upgrade confiture to a release that reads this format, or emit the DDL with a "
            "fraiseql-cli that writes one of the formats confiture reads"
        ),
    },
    # ========== DIFFER (400-499): Schema diff detection errors → exit code 5 ==========
    {
        "code": "DIFFER_400",
        "message_template": "Cannot parse SQL DDL",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Fix the SQL syntax in your schema files",
    },
    {
        "code": "DIFFER_401",
        "message_template": "Destructive change forbidden by policy",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Re-run with --allow-destructive, or set migration.destructive to gated or allow",
    },
    {
        "code": "DIFFER_403",
        "message_template": "A schema being compared, parsed or introspected names an object that needs quotes",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Rename it so it needs no quotes; `confiture lint` lists every such name "
            "(naming_003, naming_004)"
        ),
    },
    {
        "code": "DIFFER_402",
        "message_template": (
            "{kind} '{identity}' is defined {count} times in one schema tree: {outcome}; "
            "the comparison used the {used} definition"
        ),
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "Keep one definition, or make the later file an explicit ALTER; "
            "`confiture lint` reports it as build_001 with every file and line"
        ),
    },
    {
        "code": "DIFFER_404",
        "message_template": (
            "{kind} '{identity}' is only in the {side} schema, a database that says it "
            "exists and not how it is made: the diff carries no statement for it"
        ),
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "Write the statement by hand, or declare the object in the tree so the two sides agree"
        ),
    },
    {
        "code": "DIFFER_405",
        "message_template": (
            "Index '{index}' is on {table}, which neither schema declares: the migration "
            "{action} it CONCURRENTLY and assumes the table exists"
        ),
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "Make sure the table exists before the migration runs, or declare it in the schema"
        ),
    },
    {
        "code": "DIFFER_406",
        "message_template": ("Index '{index}' is on {table}: {reason}"),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Declare the relation in the desired schema, before the index — give the "
            "fragment's include_dirs entry a higher `order` than the entry that creates the "
            "relation (entries build by `order`, then by path; where an entry is listed "
            "sequences nothing) — or remove the index"
        ),
    },
    {
        "code": "DIFFER_408",
        "message_template": (
            "Index '{index}' is written before {table}, the relation it is on: the current "
            "schema's build fails at it, so it is not compared"
        ),
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "Move the index after the statement that creates its relation; confiture lint "
            "reports it as build_004"
        ),
    },
    {
        "code": "DIFFER_409",
        "message_template": (
            "{change} '{identity}' carries no statement: the side it came from is compared, "
            "never generated from"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Generate from a side read from a tree (Side.of) or a database (database_side); "
            "a stated or slot side is compared, never generated from"
        ),
    },
    {
        "code": "DIFFER_410",
        "message_template": (
            "Index '{index}' on TVIEW {tview} has the name of an index pg_tviews created on "
            "it, and is another index: pg_tviews skipped its CREATE INDEX, so the database "
            "does not hold it"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Rename the index in the schema: pg_tviews reserves the names of its own indexes "
            "on a TVIEW (tviews.registry.managed_indexes)"
        ),
    },
    {
        "code": "DIFFER_411",
        "message_template": (
            "{kind} '{identity}' depends on {relation}, which diff.exclude leaves out of "
            "the comparison: the diff says nothing about it"
        ),
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "Narrow the diff.exclude / --exclude pattern so it leaves the relation in, or "
            "move the object to the tool that owns the relation"
        ),
    },
    # ========== ROLLBACK (600-699): Rollback errors → exit code 8 ==========
    {
        "code": "ROLLBACK_600",
        "message_template": "Cannot rollback: irreversible change",
        "severity": "critical",
        "exit_code": 8,
        "resolution_hint": "Manual intervention required; cannot automatically rollback",
    },
    # ========== PGGIT (900-999): pgGit integration errors → exit code 7 ==========
    {
        "code": "PGGIT_900",
        "message_template": "pgGit command failed",
        "severity": "error",
        "exit_code": 7,
        "resolution_hint": "Check pgGit is installed and configured",
    },
    # ========== PRECON (1000-1099): Precondition errors → exit code 5 ==========
    {
        "code": "PRECON_1000",
        "message_template": "Precondition not met: {condition}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Ensure the precondition is satisfied before retrying",
    },
    {
        "code": "PRECON_1001",
        "message_template": "Database not initialized",
        "severity": "error",
        "exit_code": 2,
        "resolution_hint": "Run 'confiture init' to initialize the database",
    },
    # ========== LOCK (1300-1399): Database locking errors → exit code 6 ==========
    {
        "code": "LOCK_1300",
        "message_template": "Cannot acquire database lock",
        "severity": "error",
        "exit_code": 6,
        "resolution_hint": "Wait for other operations to complete",
    },
    # ========== ANON (1400-1499): Anonymization errors → exit code 5 ==========
    {
        "code": "ANON_1400",
        "message_template": "Invalid anonymization rule",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check anonymization rule syntax",
    },
    # ========== MIGR extra: granular migration execution codes ==========
    {
        "code": "CONFIG_010",
        "message_template": "Database URL not set in environment '{env}'",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Set database_url in db/environments/{env}.yaml or DATABASE_URL environment variable"
        ),
    },
    {
        "code": "CONFIG_011",
        "message_template": (
            "pglast {version} does not expose {members}; confiture cannot walk DDL with it"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": ("Install a pglast release confiture supports (pglast>=8.7)"),
    },
    {
        "code": "CONFIG_012",
        "message_template": "Lint baseline file is missing or malformed: {file}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Create or regenerate it with `confiture lint --baseline <file> --write-baseline`"
        ),
    },
    {
        "code": "CONFIG_013",
        "message_template": "{call} needs a connection {mode}: {reason}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Pass a connection in the mode the call names, or a URL: confiture never "
            "changes the mode of a connection it did not open"
        ),
    },
    {
        "code": "CONFIG_014",
        "message_template": (
            "pg_tviews {installed} offers read contract {contract}; confiture reads {supported}"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Run pg_tviews 0.1.0-beta.30 or later, whose `tviews.contract_version()` is a "
            "contract confiture reads (2 or 3) and whose registry holds every column it "
            "reads. From the release before the one installed, ALTER EXTENSION pg_tviews "
            "UPDATE (confiture migrate up runs it); from an older one, drop the extension "
            "and create the TVIEWs again (confiture migrate up --recreate-pg-tviews)"
        ),
    },
    {
        "code": "CONFIG_015",
        "message_template": (
            "The ledger {table!r} does not resolve for this session, but a relation of that "
            "name exists in {elsewhere}"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Point at the existing ledger — set migration.tracking_table to it, or put its "
            "schema on the connection's search_path"
        ),
    },
    {
        "code": "CONFIG_016",
        "message_template": (
            "pg_tviews {installed} in this database cannot be brought to the loaded "
            "library {library}"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "A pg_tviews release updates only from the one before it: from an older "
            "catalog, confiture migrate up --recreate-pg-tviews drops the extension and "
            "creates every TVIEW again from the schema files. A library that matches "
            "neither the catalog nor the installed package needs PostgreSQL restarted; "
            "ALTER EXTENSION needs the extension's owner or a superuser"
        ),
    },
    {
        "code": "CONFIG_017",
        "message_template": (
            "The view helpers' schema {schema} would be on the search_path of role {role}"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Every unqualified object a migration creates would land in that schema. Connect "
            'as a role not named confiture, or set the role\'s search_path without "$user"'
        ),
    },
    # ========== Default error codes for exception types ==========
    # These are the base codes used as defaults in exception __init__ methods.
    # More specific codes (e.g., MIGR_100, SCHEMA_201) are used at raise sites.
    {
        "code": "MIGR_001",
        "message_template": "Migration error",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": "Check migration files and database state",
    },
    {
        "code": "MIGR_004",
        "message_template": "Migration file already exists",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": "Use --force flag to overwrite existing file",
    },
    {
        "code": "SCHEMA_001",
        "message_template": "Schema error",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": "Check SQL DDL files for errors",
    },
    {
        "code": "SYNC_001",
        "message_template": "Sync error",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check source and target database connections",
    },
    {
        "code": "DIFF_001",
        "message_template": "Schema diff error",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check SQL DDL for parsing issues",
    },
    {
        "code": "VALID_001",
        "message_template": "Validation error",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check validation rules and data integrity",
    },
    {
        "code": "VALID_002",
        "message_template": "Destructive migration refused: data is lost when it applies",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Review the migration, then run migrate up --allow-destructive",
    },
    {
        "code": "VALID_003",
        "message_template": "renumber refused: {migration} reads {file} at its current path",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Leave the file where it is, or archive the migration with `migrate squash`. "
            "--force does not override this: rewriting an applied migration changes its checksum"
        ),
    },
    {
        "code": "VALID_004",
        "message_template": (
            "renumber refused: {migration} reads a path confiture cannot resolve statically"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check those reads, then re-run with --force",
    },
    {
        "code": "VALID_005",
        "message_template": "compaction refused: {file} would be built in a different position",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Rename the unnumbered sibling, or renumber the files one at a time",
    },
    {
        "code": "VALID_006",
        "message_template": "squash refused: the tree is not the schema migrations 1..{through} build",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Squash from the replay (drop --from-build), or cut where the tree is",
    },
    {
        "code": "VALID_007",
        "message_template": "squash refused: the baseline needs a version after {through}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Pass --version with a version that sorts after the cut",
    },
    {
        "code": "VALID_008",
        "message_template": (
            "migration {version} is the baseline of {count} squashed migration(s), and this "
            "database's ledger holds part of that history"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Bring the database to the squashed version with the archived migrations first, "
            "or restore the squashed files"
        ),
    },
    {
        "code": "VALID_009",
        "message_template": "squash refused: {environment} {problem}",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Deploy the squashed migrations there first, cut at an older version, or list an "
            "environment that cannot be reached in db/project.yaml squash.skip_environments"
        ),
    },
    {
        "code": "VALID_010",
        "message_template": (
            "Migration refused: a backfill step is still the generator's placeholder: {migrations}"
        ),
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": (
            "Replace each -- confiture:backfill placeholder with the statements that fix the rows "
            "it names, or with -- confiture:backfill none when no row needs it"
        ),
    },
    {
        "code": "VERIFY_001",
        "message_template": "Verify file contains forbidden SQL",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Verify files must only contain SELECT queries",
    },
    {
        "code": "ROLLBACK_001",
        "message_template": "Rollback error",
        "severity": "critical",
        "exit_code": 8,
        "resolution_hint": "Check rollback SQL and database state",
    },
    {
        "code": "SQL_001",
        "message_template": "SQL execution error",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": "Check the SQL statement for errors",
    },
    {
        "code": "GIT_001",
        "message_template": "Git operation error",
        "severity": "error",
        "exit_code": 7,
        "resolution_hint": "Check git repository status",
    },
    {
        "code": "GIT_002",
        "message_template": "Not a git repository",
        "severity": "error",
        "exit_code": 7,
        "resolution_hint": "Initialize a git repository or use a valid repository path",
    },
    {
        "code": "GIT_003",
        "message_template": "Base ref unreachable in this checkout",
        "severity": "error",
        "exit_code": 7,
        "resolution_hint": (
            "In CI, set fetch-depth: 0 (actions/checkout) or run 'git fetch "
            "--unshallow origin <branch>'"
        ),
    },
    {
        "code": "GRANT_001",
        "message_template": "Grant accompaniment error",
        "severity": "error",
        "exit_code": 7,
        "resolution_hint": "Stage a migration file alongside grant changes",
    },
    {
        "code": "GEN_001",
        "message_template": "External generator error",
        "severity": "error",
        "exit_code": 1,
        "resolution_hint": "Check the external generator command and its output",
    },
    {
        "code": "REBUILD_001",
        "message_template": "Schema rebuild error",
        "severity": "error",
        "exit_code": 4,
        "resolution_hint": "Check schema DDL and database state",
    },
    {
        "code": "RESTORE_001",
        "message_template": "Restore error",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check backup format and pg_restore availability",
    },
    {
        "code": "SEED_001",
        "message_template": "Seed execution error",
        "severity": "error",
        "exit_code": 5,
        "resolution_hint": "Check seed file syntax and database state",
    },
    {
        "code": "SEED_002",
        "message_template": "{count} seed file(s) failed",
        "severity": "warning",
        "exit_code": 0,
        "resolution_hint": (
            "The build continued because --continue-on-error (or seed.continue_on_error) "
            "is set; re-run without it to stop at the first failure"
        ),
    },
    {
        "code": "SEED_003",
        "message_template": "No seed files found for environment '{env}'",
        "severity": "info",
        "exit_code": 0,
        "resolution_hint": (
            "Add seed files under the environment's seed directory, or drop --sequential"
        ),
    },
)
