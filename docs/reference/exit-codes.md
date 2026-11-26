# Exit-code convention

> **Stable since 1.0.0, by intent.** The exit integers, their semantic classes and the per-code mapping below are meant to stay stable across 1.x. A change here is a break: it's flagged ⚠️ in the CHANGELOG and announced to the known consumers. It needs a major only once confiture has external users. See [What 1.x promises](../operations/release-trains.md#what-1x-promises).

Confiture's process exit codes are a **stability contract**. Tooling that wraps
Confiture — CI gates, deploy adapters, monitoring — branches on them, so they
are documented here and frozen going forward (see [Stability
contract](#stability-contract)).

Every `confiture` command exits with one of the integer codes below. The
authoritative source is the hand-authored `CANONICAL_EXIT_CODES` table in
[`python/confiture/error_codes.py`](https://github.com/fraiseql/confiture/blob/main/python/confiture/error_codes.py);
the runtime reads it through `ConfiturError.exit_code`. You can print this
reference from the CLI with `confiture --exit-codes`.

> Symbolic error codes (`CONFIG_006`, `PRECON_1001`, …) are documented in
> [error-reference.md](../error-reference.md) and surfaced in `--format json`
> output. This document maps each symbolic code to its **integer exit code**.

## Canonical table

<!-- BEGIN GENERATED: confiture --exit-codes -->
| Exit | Meaning |
|------|---------|
| 0 | Success (including success-with-signal: already applied, nothing pending, advisories) |
| 1 | Generic failure (SQL/hook execution, status: pending) |
| 2 | Tracking table absent — confiture not initialized on this database yet |
| 3 | Database connection failed — host/auth/network unreachable |
| 4 | Schema / DDL / build error |
| 5 | Configuration invalid, or validation / sync / lint / precondition failure |
| 6 | Lock contention — another writer holds the lock |
| 7 | Git / pgGit / grant-accompaniment error |
| 8 | Irreversible rollback, or inconsistent state after rollback |

### Symbolic codes per exit code

- **0** — Success (including success-with-signal: already applied, nothing pending, advisories)
  - DIFFER_402, DIFFER_404, DIFFER_405, DIFFER_408, DIFFER_411, MIGR_101, SCHEMA_206, SEED_002, SEED_003
- **1** — Generic failure (SQL/hook execution, status: pending)
  - GEN_001, MIGR_001, MIGR_004, MIGR_100, MIGR_102, MIGR_106, MIGR_107, MIGR_108, SQL_001
- **2** — Tracking table absent — confiture not initialized on this database yet
  - PRECON_1001
- **3** — Database connection failed — host/auth/network unreachable
  - CONFIG_006
- **4** — Schema / DDL / build error
  - DDL_001, REBUILD_001, SCHEMA_001, SCHEMA_201, SCHEMA_202, SCHEMA_205, SCHEMA_207
- **5** — Configuration invalid, or validation / sync / lint / precondition failure
  - ANON_1400, CONFIG_001, CONFIG_002, CONFIG_003, CONFIG_004, CONFIG_007, CONFIG_008, CONFIG_009, CONFIG_010, CONFIG_011, CONFIG_012, CONFIG_013, CONFIG_014, CONFIG_015, CONFIG_016, CONFIG_017, DIFFER_400, DIFFER_401, DIFFER_403, DIFFER_406, DIFFER_409, DIFFER_410, DIFF_001, PRECON_1000, RESTORE_001, SEED_001, SYNC_001, VALID_001, VALID_002, VALID_003, VALID_004, VALID_005, VALID_006, VALID_007, VALID_008, VALID_009, VALID_010, VERIFY_001
- **6** — Lock contention — another writer holds the lock
  - LOCK_1300
- **7** — Git / pgGit / grant-accompaniment error
  - GIT_001, GIT_002, GIT_003, GRANT_001, PGGIT_900
- **8** — Irreversible rollback, or inconsistent state after rollback
  - ROLLBACK_001, ROLLBACK_600
<!-- END GENERATED -->

> The block above is generated from `CANONICAL_EXIT_CODES` /
> `EXIT_CODE_MEANINGS`. Regenerate with `confiture --exit-codes` after adding a
> code; the convention test (`tests/unit/test_exit_code_convention.py`) fails if
> the registry and the hand-authored table disagree.

## Every exit is named (1.16.0)

A command exits with one of five named outcomes from `confiture.error_codes`, or
with the registered code of the error it hit — never with an integer written at
the call site. `tests/unit/test_exit_codes_are_named.py` fails on `typer.Exit(2)`,
`typer.Exit(code=2)`, `SystemExit(2)` or `sys.exit(2)` anywhere under `cli/`.

| Name | Exit | Meaning |
|------|------|---------|
| `SUCCESS` | 0 | Did what was asked; nothing to report. |
| `FINDINGS` | 1 | Ran to the end, and its report says something needs attention: drift, lint violations, a checksum or row-count mismatch, a pending or skipped migration, a hook that failed. A gate's answer — no error envelope. |
| `USAGE` | 2 | The flags make no sense together. Click exits 2 for its own usage errors. |
| `NOT_RUN` | 2 | A check the command was asked to run could not run (`lint-unified` with squawk or sqlfluff missing). The report is incomplete, not clean — this exit wins over `FINDINGS`. |
| `FAILURE` | 1 | An error with no registered code — what `ConfiturError` exits with when it carries none. |

An error is named by its symbolic code: `fail(error)` exits with
`error.exit_code`, and a site that has printed its own rendering writes
`typer.Exit(exit_code_of("PRECON_1001"))`, which reads the same table. None of
these names adds an integer or a symbolic code, so `confiture --exit-codes-json`
is unchanged.

## Per-code carve-outs

A few codes deliberately differ from their family's default number. During any
call-site audit these are **intentional** — do not "align" them to the family
number:

| Code | Exit | Family default | Why it differs |
|------|------|----------------|----------------|
| `MIGR_101` (already applied) | 0 | 1 | success-with-signal, not an error |
| `PRECON_1001` (tracking table absent) | 2 | 5 | the fresh-DB "not initialized yet" signal |
| `CONFIG_006` (connection failed) | 3 | 5 | host/auth/network, distinct from config-invalid |

`migrate status` additionally uses **1** for the established "pending migrations
exist" signal and **2** for "tracking table absent" — both are
success-with-signal exit codes specific to that command, not errors.

### `GIT_003` — base ref unreachable in this checkout

New in 0.37.0, exits **7** like the rest of the git family. Raised when
`--base-ref`/`--since` names a ref that does not resolve in the current
checkout, or when the histories are too shallow to compare.

This is the one git failure a CI author can act on, so it is a distinct,
greppable code rather than a reuse of `GIT_001`, and the message states the
remedy verbatim:

```
Base ref 'origin/main' is not available in this checkout.
In CI, set fetch-depth: 0 (actions/checkout) or run 'git fetch --unshallow origin main'.
```

`actions/checkout`'s default `fetch-depth: 1` triggers it. Confiture fails loud
here rather than silently scanning nothing, because a scoping gate that selects
zero files reports success while checking nothing at all.

### Commands that emit exit 2 for an absent migration ledger

Since 0.37.0, `verify-checksums` (and its deprecated `verify` alias) and
`migrate verify` also exit **2** (`PRECON_1001`) when the database has no
migration ledger — typically a database built from schema files rather than
migrated. Previously both surfaced a raw psycopg `relation "tb_confiture" does
not exist` and exited **1**.

Exit 2 rather than 0 is deliberate. `verify-checksums` already uses exit 1 for
"checksum mismatches found" — the CI gate the command exists to trip — so
before 0.37.0 "no ledger" and "checksums are wrong" were *the same integer*.
Returning 0 would merely have merged it with the other neighbour. Exit 2 is the
only choice that adds information, and `PRECON_1001` → 2 is an already-frozen
contract (see the carve-out table above and the reconciliation appendix below).

Pass `--allow-uninitialized` to treat "no ledger" as success (exit 0). That is
the sanctioned downgrade for gates that legitimately run against schema-built
databases — a post-restore check, for instance. It is opt-in rather than the
default because the failure mode of forgetting it is a green ship gate against
an unmigrated production database.

Note that "no ledger" and "ledger present but empty" stay distinct: a database
with an empty `tb_confiture` is initialized, so it succeeds normally and
reports `ledger_present: true` with `total_applied: 0`.

### `migrate validate` with several checks — the exit code aggregates (0.40.0)

Since 0.40.0 (#187) `migrate validate` runs **every** check the invocation asks
for. Its exit code is the worst outcome across the checks that ran:

- **0** — every check passed.
- **1** — at least one check reported a finding. Every validation check signals
  1 for findings, so this is the only non-zero *finding* code today. A check
  introducing a second distinct code must revisit
  `confiture.core.validation.registry.aggregate_exit_code`, which resolves ties
  by execution order rather than by an invented severity ladder — 3
  (`db_unreachable`) and 7 (`git_error`) are siblings, not degrees.
- **anything else** — a genuine failure (bad config → 5, unreachable database →
  3, missing git ref → 7). These are *not* aggregated: they propagate
  immediately through the `fail()` boundary and produce the error envelope
  alone, exactly as before composition existed. An infrastructure failure is
  not a finding, and emitting an error envelope beside unrelated check output
  would give consumers two documents on one stdout.

This is the behaviour change to check wrapper scripts against. A script that
ran two invocations because composition did not work will now get both checks
in one — generally what it wanted, but its exit-code handling may have assumed
single-check semantics.

## How the convention was decided (issue #146)

Confiture 0.18.0 shipped **three incompatible** exit-code conventions: the CLI's
de-facto literals, the `ErrorCodeRegistry`'s family mapping, and the convention
proposed by issue #146. The decision (owner-accepted, 2026-05-31):

> Keep the **`ErrorCodeRegistry` as the canonical home** for exit codes — it is
> the one wired to the structured exception hierarchy and to
> `ConfiturError.exit_code` — but **renumber three families** so the registry
> *emits* the wrapper-facing convention: no-table = 2, connection failed = 3,
> config invalid = 5. The lock family stays 6.

Rationale: low numbers go to the most common operational failures (a fresh DB
with no tracking table; an unreachable database), and the structured exception
hierarchy stays the single source of truth. This was a **deliberate,
documented breaking change** to `.exit_code` output, made before the downstream
adapter shipped (so the breaking-change window was open).

## Reconciliation appendix — what changed vs 0.18.0

Only these codes' integer values changed. Wrappers that branched on the old
numbers must update:

| Symbolic code | Meaning | Old exit (≤0.18.0) | New exit |
|---------------|---------|:------------------:|:--------:|
| `PRECON_1001` | Database not initialized (tracking table absent) | 5 | **2** |
| `CONFIG_001` | Missing required config field | 2 | **5** |
| `CONFIG_002` | Invalid YAML syntax | 2 | **5** |
| `CONFIG_003` | Invalid database URL format | 2 | **5** |
| `CONFIG_004` | Environment config not found | 2 | **5** |
| `CONFIG_006` | Database connection failed | 2 | **3** |
| `CONFIG_010` | Database URL not set in environment | 2 | **5** |

Migration guidance for wrapper authors:

- If you branched on **exit 2 = config error**, it is now **5**.
- **Exit 2** now means **tracking table absent** (fresh DB, no current revision).
- **Exit 3** now distinguishes a **connection failure** from a config error.

Codes that already matched the convention and did **not** change: `MIGR_106`
(duplicate version) = 3, `ROLLBACK_600` (irreversible) = 8, the lock family = 6.

### 1.36.0 — exit 3 is a connection failure only (#727)

#146 left the migrate family at exit 3 when it moved `CONFIG_006` there, so a failed
migration, a duplicate version or an embedded `COMMIT` exited with the class
`db_unreachable`. 1.36.0 moves the family to exit 1 (`internal_error`, "SQL/hook
execution"); exit 3 holds `CONFIG_006` alone.

| Symbolic code | Meaning | Old exit (≤1.35.0) | New exit |
|---------------|---------|:------------------:|:--------:|
| `MIGR_001` | Migration error | 3 | **1** |
| `MIGR_004` | Migration file already exists | 3 | **1** |
| `MIGR_100` | Migration failed | 3 | **1** |
| `MIGR_102` | Migration file corrupted | 3 | **1** |
| `MIGR_106` | Duplicate migration version | 3 | **1** |
| `MIGR_107` | Explicit `COMMIT`/`ROLLBACK` in a migration body | 3 | **1** |
| `MIGR_108` | Non-transactional migration under `commit=False` | 3 | **1** |
| `GEN_001` | Migration generator failed | 3 | **1** |

No integer gained or lost a meaning, and no class was renamed. `migrate rebuild`, which
reported every failure as `MIGR_001`, now lets a confiture error keep its own code and
reports a refused connection as `CONFIG_006` (exit 3).

## Stability contract

Going forward, the exit-code convention is **frozen**:

- **Additive only** — new symbolic codes may map to an existing integer; new
  integers may be introduced for genuinely new failure classes.
- **Meaning never changes** — the integer→meaning mapping above is stable. A
  code never silently changes which integer it exits with.
- **A breaking change is flagged**, with a prominent CHANGELOG old→new table
  (see [What 1.x promises](../operations/release-trains.md#what-1x-promises)).

The one sanctioned break before this contract took effect was the #146
renumbering documented in the reconciliation appendix above; 1.36.0 moved the
migrate family off exit 3 (#727), flagged ⚠️ in the CHANGELOG. 0.51.0 removed 36
symbolic codes that no command had ever emitted (listed in the CHANGELOG); no
integer changed, and every code left in the canonical table is one the package
can produce.

## Semantic classes (machine-readable)

Each exit integer also carries a stable **semantic class** — a short token wrapper
authors branch on instead of the bare number. The classes are a frozen contract
alongside the meanings above (renaming one is a breaking change): exactly one class
per exit code, from this fixed set.

| Exit | Class |
|------|-------|
| 0 | `ok` |
| 1 | `internal_error` |
| 2 | `precondition_failed` |
| 3 | `db_unreachable` |
| 4 | `schema_error` |
| 5 | `invalid_config` |
| 6 | `lock_contention` |
| 7 | `git_error` |
| 8 | `irreversible_rollback` |

The authoritative source is `EXIT_CODE_SEMANTIC_CLASS` in
[`error_codes.py`](https://github.com/fraiseql/confiture/blob/main/python/confiture/error_codes.py). Emit the whole
contract as JSON with **`confiture --exit-codes-json`**:

```json
{
  "no_ledger_error_code": "PRECON_1001",
  "classes": ["ok", "internal_error", "precondition_failed", "…"],
  "exit_codes": {
    "2": {
      "class": "precondition_failed",
      "meaning": "Tracking table absent …",
      "symbolic_codes": ["PRECON_1001"]
    }
  }
}
```

This is the seam the FraiseQL `fraisier` migration adapters consume to keep their
own exit-code classifiers in lockstep with this contract (the Rust adapter vendors
the JSON and diffs it against the live command; the Python adapter reads it when
the installed confiture is new enough). See the [fraisier adapter
contract](fraisier-adapter-contract.md).

## See also

- [Symbolic error-code reference](../error-reference.md)
- [JSON output schemas](json-schemas.md)
