-- Roles and database for Portfolio Ledger (docs/data-model.md#roles-bootstrap-and-grants).
--
-- Run it as a superuser, without --single-transaction, because CREATE DATABASE
-- cannot run inside a transaction block. Each role's password comes in as a psql
-- variable:
--
--   psql "$ADMIN_URL" -v migrator_password=... -v api_password=... \
--        -v worker_password=... -f deploy/postgres/bootstrap-roles.sql
--
-- It is safe to run again. It creates only what is missing, then sets the
-- passwords. Attributes are given once, when a role is created; the baseline
-- migration refuses to run if a runtime role has SUPERUSER or BYPASSRLS.

\set ON_ERROR_STOP on
-- Print no statements, so psql -a or -e cannot copy a password into a log.
\set ECHO none

-- Stop before changing anything if a password is missing or empty. A missing
-- variable leaves :'name' in the query, which fails to parse. One variable per
-- line, so that error quotes no other password.
SELECT :'migrator_password' <> ''
   AND :'api_password' <> ''
   AND :'worker_password' <> '' AS passwords_given
\gset
\if :passwords_given
\else
  DO $$ BEGIN
    RAISE EXCEPTION 'migrator_password, api_password and worker_password must not be empty';
  END $$;
\endif

SELECT format(
         'CREATE ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
         role_name, can_login)
  FROM (VALUES ('portled_migrator', 'LOGIN'),
               ('portled_api', 'LOGIN'),
               ('portled_worker', 'LOGIN'),
               ('portled_auth_lookup', 'NOLOGIN'),
               ('portled_job_dispatch', 'NOLOGIN')) AS roles (role_name, can_login)
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role_name)
\gexec

ALTER ROLE portled_migrator PASSWORD :'migrator_password';
ALTER ROLE portled_api PASSWORD :'api_password';
ALTER ROLE portled_worker PASSWORD :'worker_password';

-- The migrator can hand a definer function to its owner role (ALTER FUNCTION ...
-- OWNER TO) without inheriting that role's privileges.
GRANT portled_auth_lookup, portled_job_dispatch TO portled_migrator
  WITH INHERIT FALSE, SET TRUE;

SELECT 'CREATE DATABASE portled OWNER portled_migrator'
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'portled')
\gexec
-- Compose creates the database as the superuser, so set the owner either way.
ALTER DATABASE portled OWNER TO portled_migrator;
REVOKE ALL ON DATABASE portled FROM PUBLIC;
GRANT CONNECT ON DATABASE portled TO portled_api, portled_worker;
