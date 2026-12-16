"""Isolated PostgreSQL checks for the standalone cooldown-table migration."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest

DSN = os.environ.get("PHASE1A_TEST_DATABASE_URL")
MIGRATION = Path(__file__).parents[1] / "migrations" / "002_workday_host_cooldowns.sql"


def _safe_test_dsn() -> str:
    if not DSN:
        pytest.skip("Set PHASE1A_TEST_DATABASE_URL to an isolated loopback test database")
    parsed = urlsplit(DSN)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("migration test refuses non-loopback PostgreSQL hosts")
    if parsed.path.lstrip("/") != "phase1a_test":
        pytest.fail("migration test requires the database name phase1a_test")
    return DSN


def _run_migration(conn: psycopg.Connection) -> None:
    conn.execute(MIGRATION.read_text(encoding="utf-8"), prepare=False)


def test_migration_is_idempotent_preserves_rows_and_creates_only_rls_protection():
    with psycopg.connect(_safe_test_dsn(), autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.workday_host_cooldowns")
        try:
            _run_migration(conn)
            _run_migration(conn)

            columns = conn.execute(
                """SELECT attname, format_type(atttypid, atttypmod), attnotnull
                   FROM pg_attribute
                   WHERE attrelid = 'public.workday_host_cooldowns'::regclass
                     AND attnum > 0 AND NOT attisdropped ORDER BY attnum"""
            ).fetchall()
            assert columns == [
                ("host", "character varying(253)", True),
                ("cooldown_until_epoch", "double precision", True),
            ]
            assert conn.execute(
                """SELECT constraint_row.contype, constraint_row.conkey,
                          constraint_row.convalidated, constraint_row.condeferrable,
                          index_row.indisvalid, index_row.indisready
                   FROM pg_constraint AS constraint_row
                   JOIN pg_index AS index_row
                     ON index_row.indexrelid = constraint_row.conindid
                   WHERE constraint_row.conrelid =
                         'public.workday_host_cooldowns'::regclass
                     AND constraint_row.contype = 'p'"""
            ).fetchone() == ("p", [1], True, False, True, True)

            assert conn.execute(
                """SELECT relrowsecurity, relforcerowsecurity, relacl
                   FROM pg_class
                   WHERE oid = 'public.workday_host_cooldowns'::regclass"""
            ).fetchone() == (True, False, None)
            assert conn.execute(
                """SELECT count(*) FROM pg_policies
                   WHERE schemaname = 'public'
                     AND tablename = 'workday_host_cooldowns'"""
            ).fetchone() == (0,)

            conn.execute(
                "INSERT INTO public.workday_host_cooldowns VALUES (%s, %s)",
                ("example.wd1.myworkdayjobs.com", 1_800_000_000.0),
            )
            _run_migration(conn)
            assert conn.execute(
                "SELECT host, cooldown_until_epoch FROM public.workday_host_cooldowns"
            ).fetchone() == ("example.wd1.myworkdayjobs.com", 1_800_000_000.0)
        finally:
            conn.execute("DROP TABLE IF EXISTS public.workday_host_cooldowns")


def test_migration_rejects_incompatible_schema_and_rolls_back_transaction():
    with psycopg.connect(_safe_test_dsn(), autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.workday_host_cooldowns")
        conn.execute(
            """CREATE TABLE public.workday_host_cooldowns (
                 host text PRIMARY KEY,
                 cooldown_until_epoch double precision NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO public.workday_host_cooldowns VALUES (%s, %s)",
            ("preserve.example", 1_800_000_000.0),
        )
        try:
            with pytest.raises(psycopg.Error, match="incompatible column schema"):
                _run_migration(conn)
            conn.rollback()
            assert conn.execute(
                "SELECT host, cooldown_until_epoch FROM public.workday_host_cooldowns"
            ).fetchone() == ("preserve.example", 1_800_000_000.0)
            assert conn.execute(
                """SELECT relrowsecurity
                   FROM pg_class
                   WHERE oid = 'public.workday_host_cooldowns'::regclass"""
            ).fetchone() == (False,)
        finally:
            conn.execute("DROP TABLE IF EXISTS public.workday_host_cooldowns")
