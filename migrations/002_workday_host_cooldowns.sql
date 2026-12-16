-- Phase 1 Workday cooldown state. Run as the authorized schema owner.
-- This migration changes no job, company, match, or notification records.
BEGIN;

DO $$
DECLARE
  cooldown_table oid;
  actual_kind "char";
  column_count integer;
  host_attnum smallint;
BEGIN
  cooldown_table := to_regclass('public.workday_host_cooldowns');

  IF cooldown_table IS NOT NULL THEN
    SELECT relkind INTO actual_kind
    FROM pg_class
    WHERE oid = cooldown_table;

    IF actual_kind <> 'r' THEN
      RAISE EXCEPTION 'public.workday_host_cooldowns exists but is not a regular table';
    END IF;

    SELECT count(*) INTO column_count
    FROM pg_attribute
    WHERE attrelid = cooldown_table
      AND attnum > 0
      AND NOT attisdropped;

    IF column_count <> 2
       OR NOT EXISTS (
         SELECT 1 FROM pg_attribute
         WHERE attrelid = cooldown_table AND attname = 'host'
           AND atttypid = 'varchar'::regtype AND atttypmod = 257
           AND attnotnull AND attgenerated = '' AND attnum > 0 AND NOT attisdropped
       )
       OR NOT EXISTS (
         SELECT 1 FROM pg_attribute
         WHERE attrelid = cooldown_table AND attname = 'cooldown_until_epoch'
           AND atttypid = 'double precision'::regtype AND attnotnull
           AND attgenerated = '' AND attnum > 0 AND NOT attisdropped
       ) THEN
      RAISE EXCEPTION 'public.workday_host_cooldowns has an incompatible column schema';
    END IF;

    SELECT attnum INTO host_attnum
    FROM pg_attribute
    WHERE attrelid = cooldown_table AND attname = 'host'
      AND attnum > 0 AND NOT attisdropped;

    IF NOT EXISTS (
      SELECT 1
      FROM pg_constraint AS constraint_row
      JOIN pg_index AS index_row ON index_row.indexrelid = constraint_row.conindid
      WHERE constraint_row.conrelid = cooldown_table
        AND constraint_row.contype = 'p'
        AND constraint_row.conkey = ARRAY[host_attnum]::smallint[]
        AND constraint_row.convalidated
        AND NOT constraint_row.condeferrable
        AND index_row.indisvalid
        AND index_row.indisready
    ) THEN
      RAISE EXCEPTION 'public.workday_host_cooldowns lacks the required host primary key';
    END IF;
  ELSE
    CREATE TABLE public.workday_host_cooldowns (
      host varchar(253) PRIMARY KEY,
      cooldown_until_epoch double precision NOT NULL
    );
  END IF;

  ALTER TABLE public.workday_host_cooldowns ENABLE ROW LEVEL SECURITY;
END
$$;

COMMIT;
