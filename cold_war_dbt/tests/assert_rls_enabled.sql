-- Singular test: every table this project owns must have Row Level Security enabled.
--
-- Why: Supabase's anon/authenticated roles reach the tables through PostgREST, and RLS
-- is the only thing standing between a leaked anon key and full table contents. A mart
-- rebuilt by `create table as` silently reverts to relrowsecurity = false, so the setting
-- must be asserted in CI rather than applied once by hand.
--
-- Naming note: models are materialised as schema-qualified names (marts.mart_forensic_matrix),
-- not prefixed stg_/mart_, so the schema is the reliable signal here.
-- Returns one row per offending table; dbt fails the test when count > 0.

select
    n.nspname  as schema_name,
    c.relname  as table_name
from pg_class c
join pg_namespace n on n.oid = c.relnamespace
where n.nspname in ('raw', 'marts')
  and c.relkind = 'r'                 -- ordinary tables only; ignore views/partitions
  and c.relrowsecurity = false
order by 1, 2
