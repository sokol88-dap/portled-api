-- Portled's roles and database. Run as a superuser, outside a transaction; safe to rerun:
--   psql "$ADMIN_URL" -v migrator_password=... -v api_password=... \
--        -f deploy/postgres/bootstrap-roles.sql

\set ON_ERROR_STOP on
-- Echo nothing, so psql -a or -e can't log a password.
\set ECHO none

-- One variable per line, so a missing one's error quotes no other password.
SELECT :'migrator_password' <> ''
   AND :'api_password' <> '' AS passwords_given
\gset
\if :passwords_given
\else
  DO $$ BEGIN
    RAISE EXCEPTION 'migrator_password and api_password must not be empty';
  END $$;
\endif

SELECT format(
         'CREATE ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
         role_name, can_login)
  FROM (VALUES ('portled_migrator', 'LOGIN'),
               ('portled_api', 'LOGIN'),
               ('portled_worker', 'NOLOGIN'),
               ('portled_auth_lookup', 'NOLOGIN'),
               ('portled_job_dispatch', 'NOLOGIN')) AS roles (role_name, can_login)
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role_name)
\gexec

ALTER ROLE portled_migrator PASSWORD :'migrator_password';
ALTER ROLE portled_api PASSWORD :'api_password';
-- Retired with the bundled worker (ADR-0019). It stays because revisions 0001 to
-- 0015 grant to it, and an existing cluster loses its login here.
ALTER ROLE portled_worker NOLOGIN PASSWORD NULL;

-- Lets the migrator hand definer functions to these roles without their privileges.
GRANT portled_auth_lookup, portled_job_dispatch TO portled_migrator
  WITH INHERIT FALSE, SET TRUE;

SELECT 'CREATE DATABASE portled OWNER portled_migrator'
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'portled')
\gexec
-- Compose creates the database as the superuser, so set the owner either way.
ALTER DATABASE portled OWNER TO portled_migrator;
REVOKE ALL ON DATABASE portled FROM PUBLIC;
REVOKE CONNECT ON DATABASE portled FROM portled_worker;
GRANT CONNECT ON DATABASE portled TO portled_api;
