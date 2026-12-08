-- Keycloak's role and database. Run as a superuser, outside a transaction; safe to rerun:
--   psql "$ADMIN_URL" -v keycloak_password=... -f deploy/postgres/bootstrap-keycloak.sql

\set ON_ERROR_STOP on
-- Echo nothing, so psql -a or -e can't log the password.
\set ECHO none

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
REVOKE ALL ON DATABASE keycloak FROM PUBLIC;
