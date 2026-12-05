"""Configuration models for Confiture.

This module defines the schema for Confiture YAML configuration files.

Configuration Structure
=======================

::

    name: local
    database_url: postgresql://localhost/myapp_local

    include_dirs:
      - db/schema

    migration:
      tracking_table: public.tb_confiture

    build:
      linting:
        enabled: true
        strict: false
      output_path: db/generated/schema.sql

    seed:
      execution_mode: concatenate  # or "sequential"

    rebuild:
      threshold: 5
      backup: true

    locking:
      enabled: true
      timeout_ms: 30000
      extra_keys: [0x4652414953450001]  # another tool's advisory key

Environment Variables
====================

``database_url`` and ``scratch_url`` support ``${VAR}`` substitution, whole or in part::

    database_url: ${DATABASE_URL}
    database_url: postgresql://app:${DB_PASSWORD}@localhost:${TUNNEL_LOCAL_PORT}/app

``${TUNNEL_LOCAL_PORT}`` is left for ``ssh_tunnel``, which fills in the port it opened.

File Discovery
==============

``Migrator.from_config()`` accepts:

1. Path: ``"db/environments/prod.yaml"``
2. ``Environment`` instance (pre-loaded config)
"""

import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from confiture.config._env_vars import expand_connection_url, expand_env_vars, references
from confiture.core.schema_identity import identifier_identity
from confiture.exceptions import ConfigurationError
from confiture.url_redaction import redact_credentials_in, redact_url

_TablePrivilege = Literal[
    "SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"
]

# SSH parameter validation patterns
_VALID_SSH_HOST_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-._]*$")
# Must start with a word character: a leading `-` would make the destination an
# option to ssh, a leading `.` or `@` is never a login name.
_VALID_SSH_USER_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_\-\.@]*$")


class CommentValidationConfig(BaseModel):
    """Comment validation configuration for schema builder.

    Detects unclosed block comments in SQL files that would corrupt
    concatenated schemas.

    Attributes:
        enabled: Whether to validate comments (default: True)
        fail_on_unclosed_blocks: Fail if unclosed block comments found (default: True)
        fail_on_spillover: Fail if file ends inside unclosed comment (default: True)
    """

    enabled: bool = True
    fail_on_unclosed_blocks: bool = True
    fail_on_spillover: bool = True


class SeparatorConfig(BaseModel):
    """File separator configuration for schema builder.

    Controls the style of separators between concatenated SQL files.

    Attributes:
        style: Separator style (block_comment, line_comment, mysql, custom)
        custom_template: Custom template for separators (only used if style=custom)
    """

    style: str = "block_comment"  # Options: block_comment, line_comment, mysql, custom
    custom_template: str | None = None


class BuildLintConfig(BaseModel):
    """SQL linting configuration for schema builder.

    Runs schema validation during build to catch issues early.

    Attributes:
        enabled: Whether to lint schema (default: False - disabled by default)
        fail_on_error: Fail build if linting errors found (default: True)
        fail_on_warning: Fail build if linting warnings found (default: False)
        rules: List of linting rules to apply
    """

    enabled: bool = False  # Default: disabled (opt-in)
    fail_on_error: bool = True
    fail_on_warning: bool = False
    rules: list[str] = Field(
        default_factory=lambda: [
            "naming_convention",
            "primary_key",
            "documentation",
            "missing_index",
            "security",
        ]
    )


class BuildConfig(BaseModel):
    """Build configuration options.

    Attributes:
        two_pass: Take each foreign key out of its ``CREATE TABLE`` and add it with ``ALTER TABLE`` once every table exists, so no file order has to satisfy it. A key the schema model cannot hold whole (``MATCH FULL``, ``ON DELETE SET NULL (col)``) stays where it is written.
        validate_comments: Block-comment validation before a build (``enabled``, ``fail_on_unclosed_blocks``, ``fail_on_spillover``).
        separators: How file boundaries are marked in the built schema (``style``: block_comment, line_comment, mysql, custom; ``custom_template``).
        lint: Lint run as part of ``confiture build`` (``enabled``, ``fail_on_error``, ``fail_on_warning``, ``rules``).
    """

    sort_mode: str = "alphabetical"  # Options: alphabetical, hex
    two_pass: bool = False
    validate_comments: CommentValidationConfig = Field(default_factory=CommentValidationConfig)
    separators: SeparatorConfig = Field(default_factory=SeparatorConfig)
    lint: BuildLintConfig = Field(default_factory=BuildLintConfig)


class SeedProfile(BaseModel):
    """A named subset of seed files, selected by glob patterns.

    Patterns are ``include_dirs``' own gitignore globs over each seed file's path
    relative to the seeds directory, which is read as a tree: a pattern with no
    ``/`` matches the filename at any depth (``stats_*.sql``), one with a ``/`` is
    anchored at the seeds directory (``stats/``, ``core/*.sql``). Selection is
    include-then-exclude: an empty ``include`` starts from all files; ``exclude``
    then removes matches. Lets CI apply a lean test seed (e.g. excluding large
    ETL-statistics partitions) for faster, higher-parallel test databases.

    Attributes:
        include: Globs a seed's path must match to be included (empty = all files).
        exclude: Globs over a seed's path that remove an otherwise-included file.
        name: The key it is configured under in ``seed.profiles``, filled from
            that key; ``None`` for a profile built in code without one. What a
            run that applied it records as ``ApplyResult.seed_profile``.
    """

    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    name: str | None = None


class SeedConfig(BaseModel):
    """Seed data application configuration.

    Controls how seed files are executed (concatenated vs sequential).
    Sequential mode executes each file independently within its own savepoint,
    avoiding PostgreSQL parser limits for large files (650+ rows).

    Attributes:
        execution_mode: Execution strategy ("concatenate" | "sequential")
        continue_on_error: Continue applying files if one fails (default: False)
        transaction_mode: "savepoint" (one transaction, a savepoint per file — a failure
            rolls back that file only) or "transaction" (each file commits on its own,
            so files before a failure stay applied)
        profiles: Named seed subsets (see :class:`SeedProfile`). Absent ⇒ today's
            apply-all behaviour is unchanged.
    """

    execution_mode: str = "concatenate"  # "concatenate" | "sequential"
    continue_on_error: bool = False
    transaction_mode: Literal["savepoint", "transaction"] = "savepoint"
    profiles: dict[str, SeedProfile] = Field(default_factory=dict)

    @field_validator("profiles")
    @classmethod
    def _profiles_know_their_names(cls, profiles: dict[str, SeedProfile]) -> dict[str, SeedProfile]:
        """Each profile named by its key; a ``name`` written that disagrees is refused."""
        for key, profile in profiles.items():
            if profile.name not in (None, key):
                msg = f"seed profile {key!r} is named {profile.name!r}: a profile is its key"
                raise ValueError(msg)
        return {key: profile.model_copy(update={"name": key}) for key, profile in profiles.items()}

    def get_profile(self, name: str) -> SeedProfile:
        """Return the named seed profile, or raise a clear configuration error.

        Args:
            name: Profile name to resolve.

        Returns:
            The matching :class:`SeedProfile`.

        Raises:
            ConfigurationError: If no profile by that name is defined.
        """
        try:
            return self.profiles[name]
        except KeyError:
            defined = ", ".join(sorted(self.profiles)) or "(none defined)"
            raise ConfigurationError(
                f"Unknown seed profile: {name!r}. Defined profiles: {defined}.",
                error_code="CONFIG_010",
                resolution_hint="Define it under seed.profiles.<name> in the environment "
                "config, or omit --profile/--seed-profile.",
            ) from None


#: A key ``pg_advisory_lock(bigint)`` takes: a signed 64-bit integer, never a bool.
_AdvisoryKey = Annotated[StrictInt, Field(ge=-(2**63), le=2**63 - 1)]


class LockingConfig(BaseModel):
    """Distributed locking configuration.

    Controls how Confiture acquires locks to prevent concurrent migrations
    in multi-pod Kubernetes deployments.

    Attributes:
        enabled: Whether locking is enabled (default: True)
        timeout_ms: Lock acquisition timeout in milliseconds (default: 30000)
        extra_keys: Other tools' advisory lock keys, each a signed 64-bit integer, that ``migrate up`` and ``migrate down`` also take, in the one-``bigint`` form, after confiture's own lock and in this order, holding them for the whole run (default: none). FraiseQL's boot DDL takes ``0x4652414953450001``.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    timeout_ms: int = 30000  # 30 seconds default
    extra_keys: list[_AdvisoryKey] = Field(default_factory=list)


class MigrationGeneratorConfig(BaseModel):
    """Config for one named external migration generator.

    Attributes:
        command: Shell command template with {from}, {to}, {output} placeholders
        description: Human-readable label for the generator
    """

    model_config = ConfigDict(extra="forbid")

    command: str
    description: str = ""

    @field_validator("command")
    @classmethod
    def validate_command(cls, v: str) -> str:
        """Validate command is non-empty and contains all required placeholders."""
        if not v:
            raise ValueError("command must not be empty")
        missing = [p for p in ("{from}", "{to}", "{output}") if p not in v]
        if missing:
            raise ValueError(f"command is missing required placeholder(s): {', '.join(missing)}")
        return v


class BackfillConfig(BaseModel):
    """How the online runner's backfill stage runs (issue #200).

    Attributes:
        batch_size: Rows per committed batch of a backfill (default: 5000).
        max_lock_ms: Pause, in milliseconds, between batches while another session waits for a lock on the table; unset disables the guard. ``--max-lock-ms`` on ``migrate steps --resume`` and ``migrate up --online`` overrides it per run.
    """

    model_config = ConfigDict(extra="forbid")

    batch_size: int = 5000
    max_lock_ms: int | None = None


#: Where the grant sweep is when ``migration.grant_dir`` does not say.
DEFAULT_GRANT_DIR = "db/7_grant"


class MigrationConfig(BaseModel):
    """Migration configuration options.

    Attributes:
        rebuild_threshold: Number of pending migrations above which ``migrate status --check-rebuild`` recommends a rebuild from DDL (default: 50).
        grant_dir: Directory holding GRANT/REVOKE files that grant-accompaniment and the ACL lint read, relative to the directory the command runs in (default: ``db/7_grant``).
        allow_unsafe_under_replication: Downgrade replica-unsafe preflight findings to warnings even when ``infrastructure.replicas`` are declared.
        strict_mode: Whether to fail on warnings/notices (default: False)
        destructive: What ``migrate diff --generate`` does with a change that loses data (a dropped table or column, a narrowed type): ``gated`` (default) writes it marked ``-- confiture:destructive`` so ``migrate up`` needs ``--allow-destructive``; ``allow`` writes it unmarked; ``forbid`` refuses to generate (``DIFFER_401``). ``--allow-destructive`` / ``--forbid-destructive`` on ``migrate diff`` override it per run.
        backfill: The online runner's backfill settings (batch size, lock-waiter guard)
        locking: Distributed locking configuration
        migration_generators: Named external generator commands
        snapshot_history: Write schema snapshot alongside each generated migration (default: True)
        snapshots_dir: Directory for schema history snapshots (default: db/schema_history)
        live_snapshot: Snapshot the build read back from a temporary database by default (default: False)
        tracking_table: Name of the confiture tracking table, optionally schema-qualified
            (e.g. ``public.tb_confiture``). Defaults to ``tb_confiture``.
    """

    model_config = ConfigDict(extra="forbid")

    strict_mode: bool = False  # Whether to fail on warnings/notices
    destructive: Literal["gated", "allow", "forbid"] = "gated"
    backfill: BackfillConfig = Field(default_factory=BackfillConfig)
    locking: LockingConfig = Field(default_factory=LockingConfig)
    migration_generators: dict[str, MigrationGeneratorConfig] = Field(default_factory=dict)
    snapshot_history: bool = True
    snapshots_dir: str = "db/schema_history"
    live_snapshot: bool = False
    tracking_table: str = "tb_confiture"
    rebuild_threshold: int = 5
    grant_dir: str = DEFAULT_GRANT_DIR
    # Issue #139 — replica-aware forward-compatibility lint. When True, unsafe
    # operations are downgraded from errors to warnings even if replicas are
    # declared. RISK: you accept that a single-step DDL change may surface
    # errors on read replicas during the replication-lag window.
    allow_unsafe_under_replication: bool = False


def migration_block(config_data: Any, source: Path | str) -> MigrationConfig:
    """The ``migration:`` block of a config, validated: the one reader of it.

    ``config_data`` is what the file at ``source`` holds — a mapping as
    ``load_config`` returns it, or an ``Environment`` that has validated it already.
    Where the file lives does not matter. An absent or empty block is the defaults;
    a block that is not a mapping, holds a value of the wrong type or a key the block
    does not have is ``CONFIG_002``, so a typo is never a silently default run.

    Raises:
        ConfigurationError: The block does not validate (``CONFIG_002``).
    """
    if isinstance(config_data, Environment):
        return config_data.migration
    block = config_data.get("migration") if isinstance(config_data, dict) else None
    try:
        return MigrationConfig.model_validate({} if block is None else block)
    except ValidationError as e:
        raise ConfigurationError(
            f"Invalid `migration:` settings in {source}: {e}",
            error_code="CONFIG_002",
            context={"file_path": str(source)},
            resolution_hint=f"Fix the `migration:` block in {source}.",
        ) from e


class InfrastructureConfig(BaseModel):
    """Deployment-topology declarations confiture reads (issue #139).

    ``replicas`` lists declared read-replica identifiers. Its mere presence
    (non-empty) makes the replica-safety lint error rather than warn — the
    project is telling confiture it runs under replication. The deploy tool
    (fraisier) owns the live topology; confiture only reads this declaration.

    Attributes:
        replicas: Read replicas of this environment (hostnames or DSNs); declaring any makes replica-unsafe DDL a preflight error.
    """

    replicas: list[str] = Field(default_factory=list)


class SshTunnelConfig(BaseModel):
    """SSH tunnel configuration for remote database access.

    When set, confiture opens an SSH tunnel before connecting to the database.
    The tunnel is torn down automatically after the operation completes.

    This is the standard configuration for self-hosted production databases
    accessed via ``ssh user@host psql -d dbname``.

    Attributes:
        host: SSH server hostname (e.g. "db.example.com")
        user: SSH username. Defaults to the current OS user if omitted.
        remote_host: PostgreSQL host on the remote side (default: localhost).
            Ignored when ``remote_socket`` is set.
        remote_port: PostgreSQL port on the remote side (default: 5432).
            Ignored when ``remote_socket`` is set.
        remote_socket: Unix domain socket path on the remote side
            (e.g. ``/var/run/postgresql/.s.PGSQL.5432``).  When set, the
            tunnel forwards a local TCP port to this socket instead of a
            TCP ``remote_host:remote_port`` pair.  Requires OpenSSH ≥ 6.7.
        local_port: Local port to bind. 0 = pick a free port automatically (default: 0)
        identity_file: Path to SSH private key. If omitted, uses ssh-agent / default key.
        timeout_s: Seconds to wait for the tunnel to open (default: 10)
        known_hosts_file: The known_hosts file ssh checks the server's host key against. If omitted, ssh's own (``~/.ssh/known_hosts`` and the system file).
        accept_new_host_keys: Trust a host key ssh has never seen and record it (``StrictHostKeyChecking=accept-new``). Default ``false``: the host must already be in the known_hosts file, and an unknown key refuses the tunnel.

    The server's host key is checked strictly (``StrictHostKeyChecking=yes``): add it to
    the known_hosts file before the first connection (``ssh-keyscan`` the host and check
    the fingerprint out of band), or opt in to ``accept_new_host_keys``.

    Example config (TCP remote port)::

        ssh_tunnel:
          host: db.example.com
          user: lionel
          remote_port: 5432
          local_port: 0          # auto-assign

    Example config (Unix socket on remote)::

        ssh_tunnel:
          host: db.example.com
          user: lionel
          remote_socket: /var/run/postgresql/.s.PGSQL.5432
          local_port: 0          # auto-assign
    """

    host: str
    user: str | None = None
    remote_host: str = "localhost"

    @field_validator("host")
    @classmethod
    def validate_host(cls, v: str) -> str:
        """Reject hostnames that contain shell metacharacters."""
        if not _VALID_SSH_HOST_RE.match(v):
            raise ValueError(
                f"Invalid SSH hostname: {v!r}. "
                "Use only letters, digits, hyphens, dots, and underscores."
            )
        return v

    @field_validator("user")
    @classmethod
    def validate_user(cls, v: str | None) -> str | None:
        """Reject usernames that contain shell metacharacters."""
        if v is not None and not _VALID_SSH_USER_RE.match(v):
            raise ValueError(
                f"Invalid SSH username: {v!r}. "
                "Start with a letter, digit or underscore; then letters, digits, "
                "hyphens, underscores, dots, or @."
            )
        return v

    remote_port: int = 5432
    remote_socket: str | None = None
    local_port: int = 0
    identity_file: str | None = None
    timeout_s: int = 10
    known_hosts_file: str | None = None
    accept_new_host_keys: bool = False

    @field_validator("known_hosts_file")
    @classmethod
    def validate_known_hosts_file(cls, v: str | None) -> str | None:
        """Reject a path ssh could not read back as one option value."""
        if v is not None and (not v.strip() or any(c in v for c in '"\n\r')):
            raise ValueError(
                f"Invalid known_hosts_file: {v!r}. A path without double quotes or newlines."
            )
        return v


class DirectoryConfig(BaseModel):
    """Directory configuration with pattern matching.

    Attributes:
        path: Directory to read, relative to the project root.
        recursive: Descend into subdirectories (default: true).
        include: Glob patterns a file must match to be built (default: ``**/*.sql``).
        exclude: Glob patterns that remove files from the build.
        auto_discover: What happens when this directory does not exist: ``true`` (the default) skips the entry, ``false`` fails the build. It decides nothing about which files are selected — ``include`` and ``exclude`` decide that on their own.
        order: Which block of the build this entry's files land in. Entries are grouped by ``order``, the groups concatenated low to high, and inside a group the build's sort mode decides. Every entry defaults to 0, so a config that never sets it has one group. The order entries are *listed* in sequences nothing; it breaks one tie, deciding which entry owns a file two entries both select.
    """

    path: str
    recursive: bool = True
    include: list[str] = Field(default_factory=lambda: ["**/*.sql"])
    exclude: list[str] = Field(default_factory=list)
    auto_discover: bool = True
    order: int = 0


#: The prefixes libpq reads as a URI; anything else is keyword text or a database name.
_URL_SCHEMES = ("postgresql://", "postgres://")


def _libpq_reading(url: str) -> dict[str, Any] | None:
    """The keywords libpq reads from a PostgreSQL *url*, or ``None`` when it cannot.

    psycopg's error is never passed on: it can quote the input, password and all.
    """
    if not url.startswith(_URL_SCHEMES):
        return None
    try:
        return conninfo_to_dict(url)
    except ProgrammingError:
        return None


class DatabaseConfig(BaseModel):
    """Database connection configuration.

    Can be initialized from a connection URL or individual parameters. A field
    that is ``None`` is libpq's to fill when the connection opens (``PGHOST``,
    the default socket, ``PGUSER``, …), exactly as it would be for the URL.
    """

    # Carries a password: pydantic must not echo rejected input back in error text.
    model_config = ConfigDict(hide_input_in_errors=True)

    host: str | None = "localhost"
    #: An ``int``, or libpq's comma-separated list for a multi-host URL.
    port: int | str | None = 5432
    database: str | None = "postgres"
    user: str | None = "postgres"
    password: str | None = ""
    #: Every other libpq keyword the URL sets (``sslmode``, ``options``, …).
    parameters: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def from_url(cls, url: str) -> DatabaseConfig:
        """Read a PostgreSQL URL with libpq's own parser.

        A socket directory in ``?host=``, a user without a password, a
        percent-encoded part, a multi-host list and every query parameter read
        as libpq reads them; a part the URL leaves out is ``None``, not a
        default.

        Args:
            url: A ``postgresql://`` or ``postgres://`` URL.

        Returns:
            DatabaseConfig instance

        Raises:
            ValueError: *url* is not a PostgreSQL URL libpq can read; the
                message carries it with its password masked.

        Example:
            >>> config = DatabaseConfig.from_url("postgresql://user:pass@localhost:5432/mydb")
            >>> config.host
            'localhost'
        """
        params = _libpq_reading(url)
        if params is None:
            raise ValueError(f"Invalid PostgreSQL URL: {redact_credentials_in(url)}")
        port = params.pop("port", None)
        return cls(
            host=params.pop("host", None),
            port=int(port) if port is not None and port.isdigit() else port,
            database=params.pop("dbname", None),
            user=params.pop("user", None),
            password=params.pop("password", None),
            parameters={key: str(value) for key, value in params.items()},
        )

    def conninfo(self) -> str:
        """The libpq connection string this configuration names, password included."""
        return make_conninfo(
            "",
            host=self.host,
            port=self.port,
            dbname=self.database,
            user=self.user,
            password=self.password,
            **self.parameters,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for use with create_connection."""
        return {
            "database": {
                "host": self.host,
                "port": self.port,
                "database": self.database,
                "user": self.user,
                "password": self.password,
            }
        }


class AclGrant(BaseModel):
    """A single role's expected privileges on a table.

    Privileges are normalized uppercase regardless of YAML casing; the
    PostgreSQL grant vocabulary is case-insensitive but mixing styles in
    config is noisy, so we pick one.

    Attributes:
        role: Database role the privileges are granted to.
        privileges: Table privileges the role must hold (SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, ALL); case-insensitive in YAML.
    """

    model_config = ConfigDict(extra="forbid")

    role: str
    privileges: list[_TablePrivilege]

    @field_validator("privileges", mode="before")
    @classmethod
    def _normalize_privileges(cls, value: Any) -> Any:
        """Uppercase incoming privilege names so YAML can be case-insensitive."""
        if isinstance(value, list):
            return [v.upper() if isinstance(v, str) else v for v in value]
        return value


class AclTableExpectation(BaseModel):
    """One ``acls:`` entry — a schema-scoped set of expected table grants.

    Named ``AclTableExpectation`` to leave namespace open for future
    column-level (``AclColumnExpectation``) and sequence-level
    (``AclSequenceExpectation``) variants.  ``AclExpectation`` is the same
    class under its shorter name, and the name most callers import.

    ``apply_to`` is either the literal string ``"ALL_TABLES"`` (every base
    table in the schema except those matching ``ignore``) or a list of
    ``fnmatch`` glob patterns evaluated against the bare relname.

    Attributes:
        schema_: Schema the entry applies to (YAML key ``schema``).
        apply_to: ``ALL_TABLES`` or an explicit list of table names in that schema.
        ignore: Table names in the schema that are exempt from the expectation.
        grants: The roles and privileges every in-scope table must carry.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    # ``schema`` shadows ``BaseModel.schema`` (the JSON-schema accessor) so we
    # store it on the attribute ``schema_`` and let YAML use the natural key.
    schema_: str = Field(alias="schema")
    apply_to: Literal["ALL_TABLES"] | list[str]
    ignore: list[str] = Field(default_factory=list)
    grants: list[AclGrant]


# The shorter name.  Kept as a plain assignment (not a subclass) so
# ``isinstance(x, AclExpectation)`` and ``isinstance(x, AclTableExpectation)``
# behave identically — they're the same class.
AclExpectation = AclTableExpectation


# Postgres ``pg_class.relkind`` values in scope for ownership coverage
# (table, sequence, view, materialized view).  Functions and procedures
# have separate ownership semantics — not in scope for v1.
_OWNERSHIP_RELKINDS: frozenset[str] = frozenset({"r", "S", "v", "m"})

# Strict regex for a Postgres role identifier: unquoted ``[a-z_][a-z0-9_]*``
# (matches the unquoted-identifier rule), or any double-quoted form
# ``"..."`` permitting whitespace and mixed case.
_ROLE_IDENT_RE = re.compile(r'^("[^"]+"|[a-z_][a-z0-9_]*)$')


class OwnershipApplyTo(BaseModel):
    """One schema-scoped entry in the ``ownership.apply_to`` list (issue #124).

    ``relkinds`` accepts only ``r`` (regular table), ``S`` (sequence),
    ``v`` (view), or ``m`` (materialized view).  Default covers all four.

    Attributes:
        schema_: Schema the ownership expectation applies to (YAML key ``schema``).
        relkinds: ``pg_class.relkind`` letters to check (default: r tables, S sequences, v views, m materialized views).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: str = Field(alias="schema")
    relkinds: list[str] = Field(default_factory=lambda: ["r", "S", "v", "m"])

    @field_validator("relkinds")
    @classmethod
    def _validate_relkinds(cls, v: list[str]) -> list[str]:
        bad = set(v) - _OWNERSHIP_RELKINDS
        if bad:
            raise ValueError(
                f"Invalid relkinds: {sorted(bad)}. "
                f"Must be a subset of {sorted(_OWNERSHIP_RELKINDS)}."
            )
        return v


class FunctionCoverage(BaseModel):
    """The ``function_coverage:`` block in environment YAML (issue #136).

    Enables the ``func_001`` lint rule that walks the configured DDL
    directories and flags any fully-qualified function/procedure
    signature defined in more than one ``.sql`` file.

    Opt-in by default (``enabled=False``) to avoid surprising existing
    projects with pre-existing duplicates.  Documented upgrade path:
    enable, run, fix or opt out per call site with
    ``-- confiture:func-allow-duplicate``, then leave on.

    Attributes:
        enabled: Master switch.  When False the rule is a no-op even if
            scope-matching files contain duplicates.
        apply_to: Schema-name patterns (``fnmatch``-style) that scope
            the check.  ``["*"]`` covers every schema; ``["public",
            "stat_etl"]`` covers only those two.
        ignore: Object-path globs (``schema.name``) that opt specific
            callables out of detection regardless of how many files
            define them.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    apply_to: list[str] = Field(default_factory=lambda: ["*"])
    ignore: list[str] = Field(default_factory=list)


#: ``tree_008``'s vocabulary when a project has not named its own: the words a
#: filename uses to say the work is not finished. The one place they are
#: written down — everything else, the rule included, reads them from here.
DEFAULT_STATUS_WORDS: tuple[str, ...] = ("TODO", "FIXME", "WIP", "DRAFT")


class LintSettings(BaseModel):
    """The ``lint:`` block in environment YAML: what the lint rules resolve against.

    ``build_003`` subtracts the objects a body references from the objects the
    build creates, and the build is not the only thing that creates objects: a
    migration does, and so does an extension installed outside the tree. A live
    database answers for both when one is reachable; ``ignore_objects`` and
    ``search_path`` are what a project uses when none is. An extension the
    build itself creates (``CREATE EXTENSION`` in the tree) is answered by a
    scratch database on ``scratch_url``, and needs no entry here.
    ``status_words`` belongs to ``tree_008``, which reads names rather than SQL.

    Attributes:
        ignore_objects: ``fnmatch`` globs over ``schema.name``. A reference
            matching one is never reported as unresolved — the escape hatch
            for an object created outside the DDL tree
            (``public.gen_random_uuid`` from an extension the platform installs,
            ``pg_stat_statements*``).
        search_path: The schemas an unqualified *relation* in a body is looked
            for in, in order. Empty (the default) means an unqualified name is
            not judged at all: without knowing what resolves it, every
            ``now()`` becomes a finding. Unqualified *routine* calls are never
            judged even with this set — ``pg_catalog`` is on every search path
            and confiture cannot enumerate it.
        status_words: The words in a file or directory name that say the work
            is unfinished, matched case-insensitively against the
            underscore-separated parts of the name. The default is
            :data:`DEFAULT_STATUS_WORDS`; a project that writes ``_SPIKE``
            says so here.
    """

    model_config = ConfigDict(extra="forbid")

    ignore_objects: list[str] = Field(default_factory=list)
    search_path: list[str] = Field(default_factory=list)
    status_words: list[str] = Field(default_factory=lambda: list(DEFAULT_STATUS_WORDS))


class SecurityLinting(BaseModel):
    """The ``security_lint:`` block in environment YAML (issue #161).

    Enables the ``sec_002`` lint rule that flags ``SECURITY DEFINER``
    functions and procedures that do not pin ``search_path``.

    Opt-in by default (``enabled=False``).  Set ``enabled: true`` to
    activate.  Use ``severity: error`` to make the check a hard CI gate
    (default ``warning`` is advisory).

    Attributes:
        enabled: Master switch.
        apply_to: Schema-name patterns (``fnmatch``-style) that scope
            the check.  ``["*"]`` covers every schema.
        ignore: Object-path globs (``schema.name``) that opt specific
            callables out of detection for deliberate exceptions.
        severity: Violation severity — ``"warning"`` (advisory, exit 0)
            or ``"error"`` (hard gate, exit 1).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    apply_to: list[str] = Field(default_factory=lambda: ["*"])
    ignore: list[str] = Field(default_factory=list)
    severity: str = "warning"

    @field_validator("severity")
    @classmethod
    def _check_severity(cls, v: str) -> str:
        if v not in ("warning", "error"):
            raise ValueError(f"severity must be 'warning' or 'error', got {v!r}")
        return v


_PRIVILEGE_KEYWORDS: frozenset[str] = frozenset(
    {
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "TRUNCATE",
        "REFERENCES",
        "TRIGGER",
        "EXECUTE",
        "USAGE",
    }
)


class OwnershipExpectation(BaseModel):
    """The ``ownership:`` block in environment YAML (issue #124).

    A single declaration — unlike :class:`AclExpectation` which is a
    list — because ownership has exactly one canonical owner per
    environment.

    Mirrors the structure of :class:`AclTableExpectation` (#120) but on
    the ownership axis.  Declaring the block is the opt-in: once it is
    declared, ``lint_enabled`` defaults to ``True``.

    Attributes:
        expected_owner: Canonical role that should own every in-scope
            relation in the environment.
        apply_to: Per-schema scope entries (which relkinds to check).
        ignore: Object-path globs that opt specific relations out of
            both static lint and runtime drift detection.
        lint_enabled: Master switch for the static ``own_001`` rule.
        bootstrap_connection_url: Optional superuser URL used by
            ``confiture bootstrap`` (issue #137).  Required for
            ``--mode apply`` because ``CREATE ROLE`` and ``REASSIGN OWNED``
            both need superuser.  Falls back to the env's main URL
            only when the user passes the explicit override; we never
            guess.  Supports ``${VAR}`` expansion at load time.
        default_privileges: Mapping of ``schema -> role ->
            [PRIVILEGE, ...]`` used to plan ``ALTER DEFAULT PRIVILEGES``
            statements in ``confiture bootstrap`` (issue #137 part 1).
            ``None`` means the bootstrap step is skipped with a one-line
            notice.  Privilege strings are validated against the
            standard PostgreSQL allow-list.
    """

    model_config = ConfigDict(extra="forbid")

    expected_owner: str
    apply_to: list[OwnershipApplyTo]
    ignore: list[str] = Field(default_factory=list)
    lint_enabled: bool = True
    bootstrap_connection_url: str | None = None
    default_privileges: dict[str, dict[str, list[str]]] | None = None

    @property
    def owner_identity(self) -> str:
        """The role PostgreSQL holds: ``AppOwner`` for ``'"AppOwner"'``. Compare this."""
        return identifier_identity(self.expected_owner)

    @property
    def owner_spelling(self) -> str:
        """How SQL writes the role: ``expected_owner`` as the YAML wrote it. Write this."""
        return self.expected_owner

    @field_validator("expected_owner")
    @classmethod
    def _validate_owner_name(cls, v: str) -> str:
        if not _ROLE_IDENT_RE.match(v):
            raise ValueError(
                f"Invalid role identifier: {v!r}. "
                f"Use an unquoted ``[a-z_][a-z0-9_]*`` form, or a double-quoted "
                f'``"Name"`` form for mixed-case roles.'
            )
        return v

    @field_validator("default_privileges")
    @classmethod
    def _validate_default_privileges(
        cls, v: dict[str, dict[str, list[str]]] | None
    ) -> dict[str, dict[str, list[str]]] | None:
        if v is None:
            return None
        for schema, role_map in v.items():
            for role, privs in role_map.items():
                unknown = {p.upper() for p in privs} - _PRIVILEGE_KEYWORDS
                if unknown:
                    raise ValueError(
                        f"Invalid privilege keyword(s) for {schema}.{role}: "
                        f"{sorted(unknown)}. Allowed: "
                        f"{sorted(_PRIVILEGE_KEYWORDS)}."
                    )
        return v


class DriftConfig(BaseModel):
    """``drift:`` — how ``confiture drift`` and ``migrate validate --check-live-drift`` judge column order (#226) and stray objects.

    ``ignore_column_order`` turns the ``column_order_mismatch`` item off;
    ``column_order_severity`` is ``warning`` (default, never fails a run on its
    own) or ``critical`` (fails like a missing column). ``--ignore-column-order``
    on either command wins over the file. ``extra_objects`` decides which stray
    schemas, extensions, domains, policies, … an ``extra_object`` reports;
    ``--extra-objects`` wins over the file.

    Attributes:
        ignore_column_order: Never report ``column_order_mismatch`` (default: false).
        column_order_severity: Severity of a ``column_order_mismatch`` item: ``warning`` (default) or ``critical`` (fails the run).
        extra_objects: ``declared`` (default): an ``extra_object`` (info) only of a kind the DDL declares, in a schema it declares. ``all``: one of any kind, a policy or rule nobody declared included, graded ``warning`` so a deploy gate can escalate it. Either way a policy on a table the DDL declares is reported, ``critical``. The default schema is never reported unless the DDL creates it.
    """

    ignore_column_order: bool = False
    column_order_severity: Literal["warning", "critical"] = "warning"
    extra_objects: Literal["declared", "all"] = "declared"


class DiffConfig(BaseModel):
    """``diff:`` — what every schema comparison leaves out (#767).

    ``exclude`` names the relations another tool owns — a runtime's bookkeeping
    tables, created at boot and never declared in the tree — so ``migrate diff``,
    ``confiture drift``, ``migrate validate --check-live-drift`` and ``seed drift``
    neither report nor drop them. ``--exclude`` on ``migrate diff``, ``confiture
    drift`` and ``migrate validate`` adds to the list; ``seed drift`` skips the
    tables it names.

    Attributes:
        exclude: Relation patterns left out of every comparison, on both sides: ``name`` matches the relation's name in any schema, ``schema.name`` that schema's only; each part is a case-sensitive glob (``*``, ``?``, ``[…]``). A table, view, materialized view, TVIEW, sequence or foreign table goes with its columns, constraints, indexes, triggers, policies and rules; a foreign key or trigger of the tree's own on one is reported (``DIFFER_411``). A name in an excluded relation that needs quotes is neither refused (``DIFFER_403``) nor linted (``naming_003``/``naming_004``).
    """

    exclude: list[str] = Field(default_factory=list)


def _read_config_yaml(config_path: Path, *, allow_empty: bool = False) -> dict[str, Any]:
    """The YAML mapping at ``config_path``; anything else is a ``ConfigurationError``.

    With ``allow_empty`` a file that holds no document — empty, or only comments —
    is the empty mapping: for an optional file, that is "nothing declared".
    """
    try:
        with Path(config_path).open() as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigurationError(f"Invalid YAML in {config_path}: {e}") from e

    if data is None and allow_empty:
        return {}
    if not isinstance(data, dict):
        raise ConfigurationError(
            f"Invalid config format in {config_path}: expected dictionary, got {type(data)}"
        )
    return data


def _resolve_dir_items(
    items: list[Any], project_dir: Path, config_path: Path, field_name: str, *, check_exists: bool
) -> list[str | dict[str, Any]]:
    """Resolve a directory list (strings or ``{path: …}`` dicts) to absolute paths.

    With ``check_exists`` a missing directory is an error unless the item sets
    ``auto_discover`` (the ``include_dirs`` rule); the superuser lists are not
    checked at load time.
    """
    resolved: list[str | dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            abs_path = (project_dir / item).resolve()
            if check_exists and not abs_path.exists():
                raise ConfigurationError(
                    f"Include directory does not exist: {abs_path}\nSpecified in {config_path}"
                )
            resolved.append(str(abs_path))
        elif isinstance(item, dict):
            path_str = item.get("path")
            if not path_str:
                raise ConfigurationError(
                    f"Missing 'path' field in {field_name} item: {item}\nIn {config_path}"
                )
            abs_path = (project_dir / path_str).resolve()
            if check_exists and not abs_path.exists() and not item.get("auto_discover", True):
                raise ConfigurationError(
                    f"Include directory does not exist: {abs_path}\nSpecified in {config_path}"
                )
            resolved_item = item.copy()
            resolved_item["path"] = str(abs_path)
            resolved.append(resolved_item)
        else:
            raise ConfigurationError(
                f"Invalid {field_name} item type: {type(item)}. Expected str or dict.\nIn {config_path}"
            )
    return resolved


def _normalize_acls(data: dict[str, Any]) -> None:
    """Flatten a nested ``acls:`` block into the model's split fields.

    Two shapes are accepted: a flat list ``acls: [ {...}, {...} ]`` and
    the preferred nested dict ``acls: { lint_enabled: true, expectations: [...] }``.
    The rest of the loader (env-var expansion, Pydantic validation) then sees
    one shape.
    """
    if "acls" in data and isinstance(data["acls"], dict):
        acl_block = data["acls"]
        unknown = set(acl_block) - {"lint_enabled", "expectations"}
        if unknown:
            raise ConfigurationError(
                f"Unknown key(s) in acls block: {sorted(unknown)}. "
                f"Allowed: 'lint_enabled', 'expectations'."
            )
        data["acls_lint_enabled"] = bool(acl_block.get("lint_enabled", False))
        data["acls"] = acl_block.get("expectations", [])


#: The ``db/project.yaml`` blocks an environment file refuses: facts about the schema.
_PROJECT_FACTS = ("tenancy", "soft_delete", "translations")


class SeedDriftTable(BaseModel):
    """How ``confiture seed drift`` compares one seeded table (``seed_drift.tables.<schema.table>``).

    Attributes:
        key: The columns a row is matched by across the two databases, when the
            table has no key every seed statement writes (a pure join table whose
            surrogate keys differ per environment).
        mode: ``full`` (default) reports rows only the live database holds; ``subset``
            does not, for a table the live database legitimately holds more of (the
            seed samples it). Seed-only and changed rows are reported either way.
        skip: Leave the table out of the comparison, for ids generated per environment.
        reason: Why the table is ``subset`` or skipped; required for either.
    """

    model_config = ConfigDict(extra="forbid")

    key: list[str] | None = Field(default=None, min_length=1)
    mode: Literal["full", "subset"] = "full"
    skip: bool = False
    reason: str | None = None

    @model_validator(mode="after")
    def _an_opt_out_says_why(self) -> SeedDriftTable:
        if (self.skip or self.mode == "subset") and not (self.reason or "").strip():
            raise ValueError("a seed_drift table that is skipped or subset needs a reason")
        return self


class SeedDriftAccepted(BaseModel):
    """One accepted difference between the seed and one live database.

    Attributes:
        table: The table compared, ``schema.table`` (a staging table's final table).
        key: The row's key values, in key order, as the report prints them; ``null`` for a NULL part.
        reason: Why this difference is accepted.
    """

    model_config = ConfigDict(extra="forbid")

    table: str
    key: list[str | None] = Field(min_length=1)
    reason: str = Field(min_length=1)


#: A PostgreSQL duration ``seed_drift`` accepts: a number, then a unit PostgreSQL reads.
_DURATION = re.compile(r"\s*([0-9]+)\s*(ms|s|min|h)?\s*")


class SeedDriftSettings(BaseModel):
    """The ``seed_drift:`` block: how ``confiture seed drift`` compares seeded rows (#743).

    Every table the seed tree writes is compared unless a ``tables`` entry says
    otherwise, and every opt-out says why. An entry that matches nothing in a run
    is itself reported, so an exception cannot outlive the table it was for.

    Attributes:
        tables: Per-table settings, keyed ``schema.table`` (``key``, ``mode``, ``skip``, ``reason``).
        accepted: Accepted row differences, keyed by the ``--against`` environment
            they are accepted for: a difference accepted in production is not one in staging.
        max_rows: A live table with more rows than this (``pg_class.reltuples``) is not read
            whole; it is reported not compared, and ``mode: subset`` reads only the seed's keys.
        statement_timeout: The longest one statement may run on either side (a positive duration: ``30s``, ``500ms``, ``2min``).
        lock_timeout: The longest a read may wait for a lock on either side, kept short so a migration's lock is not queued behind.
        prep_seed_schema: The schema staging tables are seeded into before a resolver moves their rows.
        catalog_schema: Where a staging table's rows land when no resolver or schema says otherwise.
    """

    model_config = ConfigDict(extra="forbid")

    tables: dict[str, SeedDriftTable] = Field(default_factory=dict)
    accepted: dict[str, list[SeedDriftAccepted]] = Field(default_factory=dict)
    max_rows: int = Field(default=100_000, gt=0)
    statement_timeout: str = "30s"
    lock_timeout: str = "5s"
    prep_seed_schema: str = "prep_seed"
    catalog_schema: str = "catalog"

    @field_validator("statement_timeout", "lock_timeout")
    @classmethod
    def _a_positive_duration(cls, value: str) -> str:
        """``0`` turns a PostgreSQL timeout off, which a read of production must not do."""
        match = _DURATION.fullmatch(value)
        if match is None or int(match.group(1)) == 0:
            raise ValueError(f"must be a positive duration such as 30s or 500ms, not {value!r}")
        return value


class Environment(BaseModel):
    """Environment configuration

    Loaded from db/environments/{env_name}.yaml files.

    Attributes:
        superuser_dirs: Directories whose files run in the superuser phase of ``build_split()`` (extensions, roles); excluded from the schema hash.
        infrastructure: Deployment topology — the read replicas the replica-safety policy takes into account (``infrastructure.replicas``).
        drift: How ``confiture drift`` and ``migrate validate --check-live-drift`` judge column order (``drift.ignore_column_order``, ``drift.column_order_severity``).
        diff: What every schema comparison leaves out: ``diff.exclude``, the relations another tool owns (``migrate diff``, ``confiture drift``, ``migrate validate --check-live-drift``, ``seed drift``).
        ssh_tunnel: SSH tunnel to reach a database that is not directly routable; ``null`` means connect directly.
        acls: Expected table grants per schema for ``drift --check-acls`` and the ``acl_001`` lint (list of ``AclTableExpectation``).
        acls_lint_enabled: Run the static ``acl_001`` grant-coverage lint over migrations; ``acls:`` alone only feeds ``drift --check-acls``.
        ownership: Expected relation ownership per schema for ``drift --check-ownership`` and the ``own_001`` lint; ``null`` disables both.
        function_coverage: Which schemas' functions the function-uniqueness check covers (``migrate validate --check-function-uniqueness``).
        security_lint: The ``sec_002`` SECURITY DEFINER lint: enabled flag, schema scope, ignore globs and severity.
        lint: What the lint rules resolve against — ``lint.ignore_objects`` excuses a name ``build_003`` cannot find in the build.
        name: Environment name (e.g., "local", "production")
        written_database_url: PostgreSQL connection URL. ``${VAR}`` references (whole or in part) are expanded when the URL is used, so a command that never connects needs none of them set; ``${TUNNEL_LOCAL_PORT}`` is left for ``ssh_tunnel``.
        written_scratch_url: A writable PostgreSQL server ``confiture drift`` and ``migrate diff --from db`` build the tree on to read it back, so its expressions compare as PostgreSQL stores them; ``null`` compares them structurally. ``confiture lint``'s ``build_003`` builds the tree's extensions there to learn what they provide (``null`` reports their references as unchecked), and ``confiture seed drift --build`` builds the seed side there.
        include_dirs: Directories to include when building schema (supports both string and dict formats)
        superuser_post_dirs: Directories routed to the post-schema superuser phase in build_split()
        exclude_dirs: Directories to exclude from schema build
        build: Build configuration options
        migration: Migration configuration options (includes tracking_table)
        seed: Seed data application configuration
        seed_drift: How ``confiture seed drift`` compares the seeded rows of a seed-built database with a live one (keys, ``subset``/``skip`` tables, accepted differences).
    """

    # `database_url` may embed a password: pydantic must not echo rejected input
    # back in error text; the validators quote a redacted form instead.
    model_config = ConfigDict(hide_input_in_errors=True, populate_by_name=True)

    # ``name`` and ``include_dirs`` are build-only fields and are never read on
    # the migrate path (``MigratorSession`` uses only ``database_url`` and
    # ``migration.tracking_table``).  They default here so a migrate-only
    # Python-API consumer can ``Environment.model_validate({"database_url": …})``
    # without supplying build metadata — matching the CLI's lenient config
    # loader (issue #168).  Build safety is unaffected: ``Environment.load``
    # injects ``name`` and guards a missing ``include_dirs``, and
    # ``SchemaBuilder`` independently rejects an empty ``include_dirs``.
    name: str = ""
    # The connection URLs as the file writes them, ``${VAR}`` references and all;
    # read through ``database_url`` / ``scratch_url``, which expand them (#813).
    written_database_url: str = Field(alias="database_url")
    written_scratch_url: str | None = Field(default=None, alias="scratch_url")
    include_dirs: list[str | DirectoryConfig] = Field(default_factory=list)
    superuser_dirs: list[str | DirectoryConfig] = Field(default_factory=list)
    superuser_post_dirs: list[str | DirectoryConfig] = Field(default_factory=list)
    exclude_dirs: list[str] = Field(default_factory=list)
    build: BuildConfig = Field(default_factory=BuildConfig)
    migration: MigrationConfig = Field(default_factory=MigrationConfig)
    infrastructure: InfrastructureConfig = Field(default_factory=InfrastructureConfig)
    seed: SeedConfig = Field(default_factory=SeedConfig)
    drift: DriftConfig = Field(default_factory=DriftConfig)
    diff: DiffConfig = Field(default_factory=DiffConfig)
    ssh_tunnel: SshTunnelConfig | None = None
    acls: list[AclExpectation] = Field(default_factory=list)
    # Opt-in switch for the ACL coverage lint rule.  Defaults to False so a
    # project that merely defines ``acls:`` for the drift command doesn't
    # have lint failures injected without explicitly asking for them.  Set
    # via the nested YAML shape ``acls: { lint_enabled: true, expectations:
    # [...] }``; the flat-list form (``acls: [...]``) keeps this False.
    acls_lint_enabled: bool = False
    # Issue #124 — ownership coverage.  Single declaration (one canonical
    # owner per env), unlike ``acls:`` which is a list.  ``None`` means
    # the project hasn't opted into ownership coverage at all.
    ownership: OwnershipExpectation | None = None
    # Issue #136 — function-uniqueness lint (``func_001``).  ``None``
    # leaves the rule disabled; set ``function_coverage.enabled: true``
    # in the env YAML to opt in.
    function_coverage: FunctionCoverage | None = None
    # Issue #161 — SECURITY DEFINER / search_path lint (``sec_002``).  ``None``
    # leaves the rule disabled; set ``security_lint.enabled: true`` in the env
    # YAML to opt in.
    security_lint: SecurityLinting | None = None
    # Issue #246 — what ``build_003`` resolves references against when the
    # build inventory and a live database cannot answer.
    lint: LintSettings = Field(default_factory=LintSettings)
    # Issue #743 — what ``confiture seed drift`` compares, and what it accepts.
    seed_drift: SeedDriftSettings = Field(default_factory=SeedDriftSettings)

    @property
    def database_url(self) -> str:
        """The URL to connect to: the written one with its ``${VAR}`` references expanded.

        Expanded on each read, not at load: ``build`` and ``lint`` load an
        environment without connecting, and need none of its variables set.

        Raises:
            ConfigurationError: A referenced variable is unset (named, never
                emptied), or the expansion is not a PostgreSQL URL (``CONFIG_003``).
        """
        return expand_connection_url(self.written_database_url, field="database_url")

    @property
    def scratch_url(self) -> str | None:
        """The scratch server's URL, expanded as :attr:`database_url` is; ``None`` when unset."""
        if self.written_scratch_url is None:
            return None
        return expand_connection_url(self.written_scratch_url, field="scratch_url")

    @property
    def database(self) -> DatabaseConfig:
        """Get database configuration from database_url.

        Returns:
            DatabaseConfig instance
        """
        return DatabaseConfig.from_url(self.database_url)

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_migration_table(cls, data: Any) -> Any:
        """Reject a top-level ``migration_table`` key with an actionable error.

        ``migration_table:`` at the top level of the environment YAML is a
        misplaced ``migration.tracking_table``.  Pydantic would silently ignore
        it as an unknown field, so this validator raises a ``ConfigurationError``
        that names the correct form (#60).

        Correct form::

            migration:
              tracking_table: public.tb_confiture
        """
        if isinstance(data, dict) and "migration_table" in data:
            raise ConfigurationError(
                "Unknown config key 'migration_table' at top level.\n"
                "Move it under 'migration:' and rename to 'tracking_table':\n\n"
                "  migration:\n"
                "    tracking_table: " + str(data["migration_table"])
            )
        return data

    @model_validator(mode="before")
    @classmethod
    def _reject_project_facts(cls, data: Any) -> Any:
        """Refuse ``tenancy:`` and ``soft_delete:`` here: they describe the schema.

        Pydantic would ignore either as an unknown key, and an environment that
        carried one would look tenant-scoped, or soft-deleting, while no rule of
        the family ran. They live once, in ``db/project.yaml``.
        """
        for key in _PROJECT_FACTS:
            if isinstance(data, dict) and key in data:
                raise ConfigurationError(
                    f"'{key}' is a fact about the schema, not about one environment: "
                    "move it to db/project.yaml, where every environment reads it.",
                    error_code="CONFIG_010",
                )
        return data

    @field_validator("written_database_url", "written_scratch_url")
    @classmethod
    def validate_database_url(cls, v: str | None, info: ValidationInfo) -> str | None:
        """A PostgreSQL URL, or one whose ``${VAR}`` references are well formed.

        A value that starts with a reference is a URL only once expanded, so its
        scheme is checked then (:meth:`database_url`); its syntax is checked here.
        """
        field = info.field_name.removeprefix("written_") if info.field_name else "url"
        if v is None:
            return v
        if references(v, context=field) and v.startswith("${"):
            return v
        if not v.startswith(("postgresql://", "postgres://")):
            raise ValueError(
                f"Invalid {field}: must start with postgresql:// or postgres://, "
                f"got: {redact_url(v)}"
            )
        return v

    @classmethod
    def from_file(cls, config: Path | str) -> Environment:
        """The environment a YAML config file at any path declares.

        Issue #168: a migrate-only config need only carry ``database_url`` — the
        build-only fields ``name``/``include_dirs`` default on the model itself, so
        this accepts the same minimal config the CLI's ``migrate up`` does. A truly
        invalid config (e.g. missing ``database_url``) still fails validation.

        Raises:
            ConfigurationError: The file is missing (``CONFIG_004``) or does not
                validate (``CONFIG_002``).
        """
        config_path = Path(config)
        if not config_path.exists():
            raise ConfigurationError(
                f"Configuration file not found: {config_path}",
                error_code="CONFIG_004",
                context={"file_path": str(config_path)},
                resolution_hint=f"Create a config file at {config_path} or use an existing one",
            )
        with config_path.open() as f:
            raw: dict[str, Any] = yaml.safe_load(f)
        try:
            return cls.model_validate(raw)
        except (TypeError, ValueError) as e:
            if "ValidationError" in type(e).__name__:
                raise ConfigurationError(
                    f"Invalid configuration in {config_path}: {e}",
                    error_code="CONFIG_002",
                    context={"file_path": str(config_path)},
                    resolution_hint=f"Fix validation errors in {config_path}",
                ) from e
            raise

    @classmethod
    def load(cls, env_name: str, project_dir: Path | None = None) -> Environment:
        """Load environment configuration from YAML file

        Args:
            env_name: Environment name (e.g., "local", "production")
            project_dir: Project root directory. If None, uses current directory.

        Returns:
            Environment configuration object

        Raises:
            ConfigurationError: If config file not found, invalid, or missing required fields

        Example:
            >>> env = Environment.load("local")
            >>> print(env.database_url)
            postgresql://localhost/myapp_local
        """
        if project_dir is None:
            project_dir = Path.cwd()

        # Find config file
        config_path = project_dir / "db" / "environments" / f"{env_name}.yaml"

        if not config_path.exists():
            raise ConfigurationError(
                f"Environment config not found: {config_path}\n"
                f"Expected: db/environments/{env_name}.yaml"
            )

        data = _read_config_yaml(config_path)

        # Validate required fields
        if "database_url" not in data:
            raise ConfigurationError(f"Missing required field 'database_url' in {config_path}")

        if "include_dirs" not in data:
            raise ConfigurationError(f"Missing required field 'include_dirs' in {config_path}")

        # Resolve include_dirs paths to absolute (a missing directory is an error
        # unless the item opts into auto-discovery)
        data["include_dirs"] = _resolve_dir_items(
            data["include_dirs"], project_dir, config_path, "include_dirs", check_exists=True
        )

        # Resolve exclude_dirs if present
        if "exclude_dirs" in data:
            data["exclude_dirs"] = [
                str((project_dir / dir_path).resolve()) for dir_path in data["exclude_dirs"]
            ]

        for field_name in ("superuser_dirs", "superuser_post_dirs"):
            if field_name in data:
                data[field_name] = _resolve_dir_items(
                    data[field_name], project_dir, config_path, field_name, check_exists=False
                )

        # Set environment name
        data["name"] = env_name

        _normalize_acls(data)

        # Expand ${VAR} placeholders inside the acls: subtree at load time —
        # role names commonly parameterize across envs.  Missing variables
        # raise ConfigurationError; we never substitute empty strings.
        if "acls" in data:
            data["acls"] = expand_env_vars(data["acls"], context="acls")

        # Same treatment for the ``ownership:`` subtree (issue #124) — the
        # ``expected_owner`` field commonly parameterizes across envs.
        if "ownership" in data and data["ownership"] is not None:
            data["ownership"] = expand_env_vars(data["ownership"], context="ownership")

        # Same treatment for the ``function_coverage:`` subtree (issue #136).
        if "function_coverage" in data and data["function_coverage"] is not None:
            data["function_coverage"] = expand_env_vars(
                data["function_coverage"], context="function_coverage"
            )

        # Create Environment instance
        try:
            return cls(**data)
        except (TypeError, ValueError) as e:
            raise ConfigurationError(f"Invalid configuration in {config_path}: {e}") from e
