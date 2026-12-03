-- Synthetic PostgreSQL ledger runtime grants.
-- Run as the schema owner with psql; create the NOLOGIN/LOGIN role separately.
-- Example: psql -v runtime_role=fuelops_runtime -v schema_name=fuelops_test -f this_file.sql
-- The role must not own the schema, tables, sequences, or trigger functions.
\set ON_ERROR_STOP on
\if :{?runtime_role}
\else
  \echo 'runtime_role is required'
  \quit 3
\endif
\if :{?schema_name}
\else
  \echo 'schema_name is required'
  \quit 3
\endif

BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA :"schema_name" FROM :"runtime_role";
REVOKE ALL ON ALL SEQUENCES IN SCHEMA :"schema_name" FROM :"runtime_role";
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA :"schema_name" FROM :"runtime_role";
GRANT USAGE ON SCHEMA :"schema_name" TO :"runtime_role";

-- Read and append business facts. No UPDATE, DELETE, TRUNCATE, REFERENCES,
-- TRIGGER, or ownership rights are granted on immutable ledger facts.
GRANT SELECT, INSERT ON
  :"schema_name".fuelops_shift_open,
  :"schema_name".fuelops_stock_movement,
  :"schema_name".fuelops_shift_close,
  :"schema_name".fuelops_shift_approval
TO :"runtime_role";

-- The station scope row is an internal serialization primitive used by
-- BEFORE INSERT triggers. UPDATE is required for row-lock/upsert behavior;
-- it does not grant mutation rights over business facts.
GRANT SELECT, INSERT, UPDATE ON :"schema_name".fuelops_station_scope
TO :"runtime_role";

-- Trigger functions execute as part of table writes. Do not grant direct
-- EXECUTE on internal guard/lock functions to the application role.
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA :"schema_name" FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA :"schema_name" FROM PUBLIC;
COMMIT;

-- Verification (run as the owner after applying):
-- SELECT has_table_privilege(:'runtime_role', :'schema_name'||'.fuelops_stock_movement', 'INSERT');
-- SELECT has_table_privilege(:'runtime_role', :'schema_name'||'.fuelops_stock_movement', 'DELETE');
-- The first must be true and the second false.
