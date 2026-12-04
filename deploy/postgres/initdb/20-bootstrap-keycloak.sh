#!/usr/bin/env bash
# Creates Keycloak's role and database on a new data volume
# (docs/operations.md#identity-provider). The postgres image runs this once, as
# the superuser, after 10-bootstrap-roles.sh and before the server accepts
# connections from the other services. deploy/docker/compose.yaml mounts the
# bootstrap and passes the password in the environment.
#
# On a volume made before Keycloak, an administrator runs it by hand with
# docker compose exec (docs/operations.md#upgrading-to-keycloak). The image sets
# POSTGRES_USER only while initdb runs, so its default stands in.
set -euo pipefail

psql --no-psqlrc --username "${POSTGRES_USER:-postgres}" --dbname postgres \
    --set keycloak_password="$KEYCLOAK_DB_PASSWORD" \
    --file /opt/portled/bootstrap-keycloak.sql
