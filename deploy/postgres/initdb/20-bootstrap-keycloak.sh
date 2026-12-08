#!/usr/bin/env bash
# Run once by the postgres image on a new volume, after 10-bootstrap-roles.sh. On an
# older volume, run it with docker compose exec, where POSTGRES_USER is unset.
set -euo pipefail

psql --no-psqlrc --username "${POSTGRES_USER:-postgres}" --dbname postgres \
    --set keycloak_password="$KEYCLOAK_DB_PASSWORD" \
    --file /opt/portled/bootstrap-keycloak.sql
