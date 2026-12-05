# Production Data Sync

[← Back to Guides](../index.md) · [Incremental Migrations](02-incremental-migrations.md) · [Schema-to-Schema →](04-schema-to-schema.md)

**Copy production data to local/staging with PII anonymization**

---

## Overview

Production Data Sync copies data from production to development environments with built-in PII anonymization. Get realistic test data without privacy risks.

> **"Test with real data, protect real users"**

### When to Use

| Use Case | Production Sync |
|----------|----------------|
| Local debugging | Perfect |
| Staging environments | Perfect |
| Performance testing | Perfect |
| Schema changes | Use Medium 2 or 4 |
| Fresh database setup | Use Medium 1 |

---

## Quick Start

```bash
# Basic sync
confiture sync --from production --to local

# With anonymization
confiture sync --from production --to local --anonymize

# Specific tables
confiture sync --from production --to staging --tables users,posts

# Exclude tables
confiture sync --from production --to local --exclude logs,analytics
```

`--anonymize` needs `ANONYMIZATION_SECRET` in the environment (any long random
string, kept out of version control — `openssl rand -hex 32` is fine). Without
it the command exits 5 with `CONFIG_009` before reading a row; there is no
default secret.

---

## Anonymization Strategies

| Strategy | Input | Output |
|----------|-------|--------|
| `email` | alice@example.com | user_a1b2c3d4@example.com |
| `phone` | +1-555-1234 | +1-555-4567 |
| `name` | Alice Johnson | User A1B2 |
| `redact` | 123-45-6789 | [REDACTED] |
| `hash` | secret_value | a1b2c3d4e5f6a7b8 |

`email`, `phone`, `name` and `hash` are **keyed pseudonyms**: HMAC-SHA256 of the
value under `ANONYMIZATION_SECRET`. The same value maps to the same replacement
everywhere in one sync, so foreign keys and joins survive, and nobody holding the
anonymised copy can recover a value by hashing candidates — a different secret
gives unrelated pseudonyms. A rule's optional `seed` is a domain separator: two
columns with different seeds get unrelated pseudonyms for the same value.
`redact` is not keyed and works without the secret.

### Configuration

```yaml
# db/sync/anonymization.yaml
users:
  - column: email
    strategy: email
    seed: 12345

  - column: phone
    strategy: phone
    seed: 12345

  - column: ssn
    strategy: redact

orders:
  - column: credit_card_last4
    strategy: redact
```

---

## Performance

| Mode | Speed |
|------|-------|
| COPY (no anonymization) | 70,000 rows/sec |
| With anonymization | 6,500 rows/sec |

**Optimal batch size**: 5,000 rows (~1MB memory)

---

## Resume Support

```bash
# Save checkpoint for long syncs
confiture sync --from production --to staging --checkpoint sync.json

# Resume if interrupted
confiture sync --from production --to staging --resume --checkpoint sync.json
```

---

## Best Practices

1. **Use read-only credentials** - Prevent accidental writes to production
2. **Always anonymize PII** - Never sync real user data unmasked
3. **Test anonymization first** - Sync small sample, verify masking
4. **Exclude large tables** - Skip logs, analytics, metrics
5. **Use checkpoints** - For multi-hour syncs
6. **Verify results** - Check that emails/phones are masked

### Verify Anonymization

```sql
-- Check for real emails (should return 0)
SELECT COUNT(*) FROM users WHERE email NOT LIKE '%@example.com';

-- Check redacted values
SELECT COUNT(*) FROM users WHERE ssn = '[REDACTED]';
```

---

## Security

```yaml
# Use environment variables for credentials
database:
  password: ${PROD_DB_PASSWORD}
```

`--from` and `--to` each take an environment name, a `.yaml` config file or a PostgreSQL URL.
An environment that reaches its database through a bastion declares an `ssh_tunnel`, and
`sync --from production` opens it:

```yaml
# db/environments/production.yaml
database_url: postgresql://app:${PROD_DB_PASSWORD}@localhost:${TUNNEL_LOCAL_PORT}/proddb
ssh_tunnel:
  host: bastion.example.com
  user: deploy
  remote_host: prod-db.internal
```

```bash
confiture sync --from production --to local
```

Before 1.41.0 `sync` ignored `ssh_tunnel` and connected straight to `database_url`.

The bastion's host key is checked strictly: ssh refuses a host it does not already know,
so a first connection cannot be intercepted. Record the key once, after checking its
fingerprint against the one the bastion's administrator gives you:

```bash
ssh-keyscan bastion.example.com >> ~/.ssh/known_hosts
ssh-keygen -lf ~/.ssh/known_hosts   # compare the fingerprint out of band
```

`known_hosts_file` points ssh at another file (a CI runner's, say); `accept_new_host_keys:
true` trusts a key ssh has never seen and records it, the behaviour before this check was
strict. Use it only where the first connection's network is trusted.

```yaml
ssh_tunnel:
  host: bastion.example.com
  known_hosts_file: ~/deploy/known_hosts
  accept_new_host_keys: false   # the default
```

---

## Realistic data for a pg_tviews TVIEW

A TVIEW's refresh cost depends on the distribution of your data (rows per parent,
fan-out, `data` size), and `sync --anonymize` is the easiest way to get a realistic
1M–10M-row copy of it, for benchmarks such as
[fraiseql/pg_tviews#69](https://github.com/fraiseql/pg_tviews/issues/69).

Sync the **base tables only**, and create the TVIEW **after** the load:

```bash
# 1. The target has the extension and the base tables, and no tv_* table yet
confiture sync --from production --to bench --anonymize \
    --tables tb_user,tb_post          # never a tv_* table

# 2. Create the TVIEW on the loaded data (one statement builds and registers it)
psql "$BENCH_URL" -c "CREATE TABLE tv_post AS SELECT p.pk_post, p.id, p.fk_user, \
    jsonb_build_object('title', p.title) AS data FROM tb_post p"
```

Measured on pg_tviews 0.1.0-beta.17 with 50,000 rows: creating the TVIEW after the
load populated all 50,000 rows and registered it in 0.17 s. With the TVIEW created
*before* the sync, `tb_post` held 50,000 rows and `tv_post` held none. Nothing
refreshed it, so a benchmark run that way measures an empty table.

## Common Issues

### "Connection refused"
Verify database is running: `psql -h localhost -U postgres -d myapp_local -c "SELECT 1"`

### "Row count mismatch"
Data changed during sync. Re-run the sync.

### Sync slow (<1000 rows/sec)
Check network latency. Use same region/VPC for source and target.

---

## See Also

- [Anonymization Guide](./anonymization.md) - Custom strategies
- [Compliance Guide](./compliance.md) - GDPR, HIPAA requirements
- [CLI Reference](../reference/cli.md) - All sync commands
