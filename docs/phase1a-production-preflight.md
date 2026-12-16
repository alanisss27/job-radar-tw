# Phase 1A production preflight

This document prepares a read-only readiness check. It does not authorize a
production migration, grant, policy change, or scan.

## Existing GitHub Actions preflight

- Display name: **Temporary PostgreSQL read-only preflight**
- File: `.github/workflows/db-readonly-preflight.yml`
- Manual dispatch: supported (`workflow_dispatch`)
- Branch: select `main`; the job condition also requires `github.ref_protected`
- Inputs: required `diagnostic_mode` (`catalog` or `ca_compare`) and optional
  `expected_scheduler_role` (the verified PostgreSQL `current_user` used by the
  production scheduler)
- Environment: `db-readonly-preflight`
- Existing secrets: `DATABASE_URL`, `SUPABASE_PROJECT_FINGERPRINT`, and
  `SUPABASE_PROJECT_CA_PEM_B64` in both diagnostic modes

The workflow uses only `contents: read`. Catalog inspection starts a
`BEGIN READ ONLY` transaction, applies short statement and lock timeouts, queries
PostgreSQL catalogs/privileges, and rolls back. Both modes write the validated
CA to a temporary file in the hosted runner directory; CA comparison only
attempts connections. The workflow does not read job/application rows or modify
PostgreSQL records, grants, or RLS.

The output is one sanitized JSON object. Both modes validate the existing
project CA secret and preserve strict hostname verification (`verify-full`).
They resolve one address, retain the original hostname, and pass the resolved
address separately. Catalog mode uses the project CA file. `ca_compare` tests
system and project CA trust roots against that same address.

In `catalog` mode, review `database_name`, `project_match`,
`effective_database_role`, `login_role`, `scheduler_role_match`,
`table_exists`, `schema_matches`, `table_owner`, `rls_enabled`,
`rls_active_for_effective_role`, `rls_policy_assessment`, `select_granted`,
`insert_granted`, `update_granted`, `rls_policies`, and
`policy_review_status`. `policy_review_status` reports whether the diagnostic
completed; `rls_policy_assessment` reports disabled, inactive, default-deny,
review-required, or not-applicable RLS state. Supply
`expected_scheduler_role` only when that role name has been verified from
authorized production configuration; if omitted, `scheduler_role_match` is
`unknown` and catalog mode exits as `scheduler_role_unverified`; a mismatch
exits as `scheduler_role_mismatch`. Both cases retain the catalog results for
inspection but fail the workflow step. It compares the expected value with the
connection's effective `current_user`; the login role is reported separately.
This does not infer that the environment-scoped `DATABASE_URL` secret is
identical to the scheduler's secret. If connection fails, database/schema/
permission values remain `unknown`; they are not evidence of readiness.
`ca_compare` still does not inspect schema.

### Historical connection limitation

The reported November 23–24 attempts did not reach catalog inspection. The
retained local November 25 evidence for run `45711774924` on the same
`38f9370` commit shows the shared transaction pooler and `project_match=true`;
the project CA connected while system CA trust returned
`unknown_connection_error`. Its `libpq_version` was `180000` (version
18.0.0), not a PostgreSQL error code. This supports a CA trust-source
difference for that run, but does not identify the specific system-trust error
or establish the cause of the earlier failures.

The comparison supported a CA trust-source difference for that run; it did not
establish the cause of every earlier failure. This local remediation lets
catalog mode use the same verified project CA, address-pinning, and hostname
verification path. No new hosted catalog run has validated it. The existing
job condition still permits execution only on protected `main`; it does not
permit dispatch from the local integration branch. Do not weaken that
restriction. To validate, review and approve the change, merge it through the
normal protected-main process, then dispatch the existing workflow from main.
Do not interpret a successful connection as scheduler-role or schema
readiness unless the catalog results establish those facts.

## Safe read-only schema and privilege SQL

Run this using the scheduler database role where the authorized interface
allows it. It avoids privilege checks that resolve the table when that table is
absent. It reads catalogs only.

```sql
BEGIN READ ONLY;

SELECT current_database() AS database_name,
       current_user AS effective_role,
       session_user AS login_role,
       current_setting('transaction_read_only') AS transaction_read_only,
       to_regclass('public.workday_host_cooldowns') IS NOT NULL AS table_exists;

SELECT c.oid::regclass AS table_name,
       c.relkind,
       pg_get_userbyid(c.relowner) AS owner,
       c.relrowsecurity AS rls_enabled,
       c.relforcerowsecurity AS rls_forced,
       row_security_active(c.oid) AS rls_active_for_current_role
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relname = 'workday_host_cooldowns';

SELECT a.attname AS column_name,
       format_type(a.atttypid, a.atttypmod) AS data_type,
       a.attnotnull AS not_null,
       a.attgenerated AS generated
FROM pg_attribute AS a
JOIN pg_class AS c ON c.oid = a.attrelid
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relname = 'workday_host_cooldowns'
  AND a.attnum > 0
  AND NOT a.attisdropped
ORDER BY a.attnum;

SELECT con.conname,
       pg_get_constraintdef(con.oid) AS definition,
       con.convalidated,
       con.condeferrable,
       idx.indisvalid,
       idx.indisready
FROM pg_constraint AS con
LEFT JOIN pg_index AS idx ON idx.indexrelid = con.conindid
JOIN pg_class AS c ON c.oid = con.conrelid
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relname = 'workday_host_cooldowns';

SELECT CASE WHEN to_regclass('public.workday_host_cooldowns') IS NOT NULL
            THEN has_schema_privilege(current_user, 'public', 'USAGE')
            ELSE false END AS schema_usage,
       CASE WHEN to_regclass('public.workday_host_cooldowns') IS NOT NULL
            THEN has_table_privilege(current_user, 'public.workday_host_cooldowns', 'SELECT')
            ELSE false END AS can_select,
       CASE WHEN to_regclass('public.workday_host_cooldowns') IS NOT NULL
            THEN has_table_privilege(current_user, 'public.workday_host_cooldowns', 'INSERT')
            ELSE false END AS can_insert,
       CASE WHEN to_regclass('public.workday_host_cooldowns') IS NOT NULL
            THEN has_table_privilege(current_user, 'public.workday_host_cooldowns', 'UPDATE')
            ELSE false END AS can_update,
       COALESCE((SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user), false)
         AS role_bypasses_rls;

SELECT policyname, permissive, roles, cmd, qual, with_check
FROM pg_policies
WHERE schemaname = 'public'
  AND tablename = 'workday_host_cooldowns';

-- Applicability to the connected effective role (includes PUBLIC and inherited roles).
SELECT policyname,
       EXISTS (
         SELECT 1
         FROM unnest(roles) AS policy_role(role_name)
         WHERE lower(role_name) = 'public'
            OR pg_has_role(current_user, role_name, 'member')
       ) AS applies_to_effective_role
FROM pg_policies
WHERE schemaname = 'public'
  AND tablename = 'workday_host_cooldowns';

ROLLBACK;
```

Expected shape is exactly two non-null columns: `host character varying(253)`
and `cooldown_until_epoch double precision`; a validated, non-deferrable
primary key on `host`; a regular table; and RLS enabled. The scheduler role
needs SELECT, INSERT, and UPDATE. The current proposed migration creates no
policy and grants no role-specific privileges. Whether the scheduler can use
the table therefore depends on verified ownership/default grants and whether
its role bypasses RLS. In the workflow, enter `expected_scheduler_role` only
after verifying the production scheduler's effective `current_user` from an
authorized configuration source. An omitted value leaves
`scheduler_role_match` unknown; a mismatch is not scheduler-role evidence. Do
not add grants or policies until the actual role and current grants are
established.

## Cooldown snapshot (only after schema and SELECT access are confirmed)

The exact configured Workday hosts are shown below. Run this only if the
preceding catalog check confirms that the table exists and the effective role
can SELECT it. Otherwise stop validation and report the missing evidence; do
not assume that no host is cooling down.

```sql
BEGIN READ ONLY;

SELECT host,
       cooldown_until_epoch,
       to_timestamp(cooldown_until_epoch) AS cooldown_until
FROM public.workday_host_cooldowns
WHERE host IN ('adventhealth.wd12.myworkdayjobs.com',
               'premierresearch.wd12.myworkdayjobs.com',
               'vrtx.wd501.myworkdayjobs.com')
ORDER BY host;

ROLLBACK;
```

Pass a timestamped, sanitized snapshot to the isolated validation harness. It
must include all three configured hosts, including explicit zero/no-cooldown
values. The harness rejects missing or stale snapshots and seeds only its
temporary cooldown store.
