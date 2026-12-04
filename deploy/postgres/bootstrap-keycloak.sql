-- Keycloak's role and database (docs/operations.md#identity-provider).
--
-- Keycloak keeps its own data in its own database, and signs in as its own role.
-- Neither the portled roles nor Keycloak can connect to the other's database.
-- Run it as a superuser, without --single-transaction, because CREATE DATABASE
-- cannot run inside a transaction block. The password comes in as a psql
-- variable:
--
--   psql "$ADMIN_URL" -v keycloak_password=... -f deploy/postgres/bootstrap-keycloak.sql
--
-- It is safe to run again. It creates only what is missing, then sets the
-- password.

\set ON_ERROR_STOP on
-- Print no statements, so psql -a or -e cannot copy the password into a log.
\set ECHO none

-- Stop before changing anything if the password is missing or empty. A missing
-- variable leaves :'name' in the query, which fails to parse.
SELECT :'keycloak_password' <> '' AS password_given
\gset
\if :password_given
\else
  DO $$ BEGIN
    RAISE EXCEPTION 'keycloak_password must not be empty';
  END $$;
\endif

SELECT 'CREATE ROLE keycloak LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'keycloak')
\gexec

ALTER ROLE keycloak PASSWORD :'keycloak_password';

SELECT 'CREATE DATABASE keycloak OWNER keycloak'
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'keycloak')
\gexec
ALTER DATABASE keycloak OWNER TO keycloak;
-- Only its owner connects. The portled roles never do, and Keycloak can't reach
-- database portled, whose CONNECT the portled bootstrap gives only its own roles.
REVOKE ALL ON DATABASE keycloak FROM PUBLIC;
